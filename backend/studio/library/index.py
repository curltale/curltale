"""The searchable layers of a collection (kept collection by collection):

    library.source_chunk   the original text of a source            (written by pipeline.ingest)
    library.wiki_chunk     every version of every source wiki        index_wiki
    library.topic_chunk    every version of every topic page         index_topic
    library.topic.embedding   a topic's identity: title, aliases and summary (identity_text)       embed_topic
    library.claim.embedding   each claim                              (topics.embed_missing)
    library.topic_link.embedding   each typed relationship with its context   embed_link

Every search here is hybrid: meaning (vectors) and words (BM25 in the collection's language, words.py) combined by reciprocal rank, so an exact code
or number is found even when its vector is not close, and a paraphrase is found even when no word matches. A passage is embedded with its place in
front (the page title and the section path: place_text), so a passage that only says "within 30 days" is still about refunds. Every function takes a collection id and filters on it: nothing searches
across collections. Only what is served is searched: the approved version of a source wiki and the published version of an active topic."""
import re
from .. import config, embeddings, settings, vectors
from ..db import conn
from . import chunking, words

BATCH = 16
EMBEDDED_AS = 2                               # passages embedded with their place in front (1 or empty: the passage text alone)
LAYER = {'library.wiki_chunk': 'wiki', 'library.topic_chunk': 'topic', 'library.source_chunk': 'source'}


def place_text(title, heading_path, text):
    """What a passage's vector is made from: the page title and the section path in front of the passage text (not stored with the text)."""
    path = [h for h in [title or '', *(heading_path or [])] if h and h.strip()]
    path = [h for i, h in enumerate(path) if i == 0 or h.strip().lower() != path[0].strip().lower()]      # a page's top heading is often its title
    return (' > '.join(path) + '\n\n' + (text or '')) if path else (text or '')


# the title each layer's passages are embedded with (the chunk table aliased x)
TITLE_SQL = {'library.wiki_chunk': "(SELECT coalesce(nullif(s.title, ''), s.name) FROM library.source s WHERE s.id=x.source_id)",
             'library.topic_chunk': '(SELECT t.title FROM library.topic t WHERE t.id=x.topic_id)',
             'library.source_chunk': "(SELECT coalesce(nullif(s.title, ''), s.name) FROM library.source s WHERE s.id=x.source_id)"}


def norm(text):
    return re.sub(r'\s+', ' ', (text or '').strip().lower())


def embed_passages(table, rows, ctx=None, lo=50, hi=95):
    """The one way passages get their vector, in every layer. rows: [(id, text to embed)] -> how many were embedded; a missing or failing
    embedding model leaves the rest for the back-fill. ctx: a job's progress, from lo to hi percent."""
    if not rows or not embeddings.available():
        return 0
    cast = vectors.spec(config.EMBEDDING_DIM)['cast']
    done = 0
    for i in range(0, len(rows), BATCH):
        batch = rows[i:i + BATCH]
        try:
            vecs = embeddings.embed([t for _, t in batch])
        except RuntimeError:
            return done
        with conn() as c:
            for (rid, _), v in zip(batch, vecs):
                c.execute(f'UPDATE {table} SET embedding=%s::{cast}, embedded_as={EMBEDDED_AS} WHERE id=%s', (embeddings.vec_literal(v), rid))
        done += len(batch)
        if ctx:
            ctx.progress('embedding passages', lo + int((hi - lo) * done / len(rows)))
    return done


def insert_values(c, cid, text):
    """The word columns of a new passage: (tsv, tsv_lang, nwords) SQL and its parameters, in the collection's language."""
    return words.columns(words.language(c, cid), text)


def _lock(c, owner_id, version=None):
    """One writer at a time for the passages of a page version or a source (a re-cut and a page write never interleave)."""
    c.execute('SELECT pg_advisory_xact_lock(hashtext(%s))', (f'passages:{owner_id}:{version}',))


def _store_chunks(table, owner, cid, owner_id, version, markdown, embed=True):
    parts = chunking.chunk(markdown or '')
    ids = []
    with conn() as c:
        _lock(c, owner_id, version)
        title = c.execute(f'SELECT {TITLE_SQL[table]} AS t FROM (SELECT %s::uuid AS {owner}) x', (owner_id,)).fetchone()['t']
        c.execute(f'DELETE FROM {table} WHERE {owner}=%s AND version=%s', (owner_id, version))
        for p in parts:
            wsql, wpar = insert_values(c, cid, p['text'])
            ids.append((c.execute(f'INSERT INTO {table} (collection_id,{owner},version,idx,text,tokens,char_start,char_end,heading_path,tsv,tsv_lang,nwords) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,{wsql}) RETURNING id',
                                  (cid, owner_id, version, p['idx'], p['text'], p['tokens'], p['char_start'], p['char_end'], p['heading_path'], *wpar)).fetchone()['id'],
                         place_text(title, p['heading_path'], p['text'])))
    words.touch(cid, LAYER[table])
    if embed:
        embed_passages(table, ids)
    return len(parts)


def store_source_chunks(c, cid, sid, parts):
    """Replace the passages of a source's text (in the caller's transaction): -> their ids, in order. Not embedded here."""
    _lock(c, sid)
    c.execute('DELETE FROM library.source_chunk WHERE source_id=%s AND collection_id=%s', (sid, cid))
    ids = []
    for p in parts:
        wsql, wpar = insert_values(c, cid, p['text'])
        ids.append(c.execute(f'INSERT INTO library.source_chunk (collection_id,source_id,idx,text,tokens,char_start,char_end,heading_path,location,tsv,tsv_lang,nwords) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,{wsql}) RETURNING id',
                             (cid, sid, p['idx'], p['text'], p['tokens'], p['char_start'], p['char_end'], p['heading_path'], p['location'], *wpar)).fetchone()['id'])
    return ids


def index_wiki(cid, sid, version, markdown):
    """Chunk and embed one version of a source wiki (every version is kept and indexed)."""
    return _store_chunks('library.wiki_chunk', 'source_id', cid, sid, version, markdown)


def index_topic(cid, tid, version, markdown):
    """Chunk and embed one version of a topic page (held drafts too: they are only searched once published)."""
    return _store_chunks('library.topic_chunk', 'topic_id', cid, tid, version, markdown)


IDENTITY = 2                                  # how identity_text is made: raise it when it changes, and every topic's identity vector is made again


def identity_text(title, aliases, summary):
    """What a topic is about, for its identity vector: its title, other names and summary. What it says is searched in its passages; the identity
    answers "is this the same subject?" (the topics a new document updates, the duplicate check) and "is a topic named like the question?"."""
    return f"{title}\n\n{', '.join(a for a in aliases if a != title)}\n\n{summary or ''}".strip()


def embed_topic(cid, tid):
    """A topic's identity vector (identity_text), rebuilt after every write."""
    with conn() as c:
        t = c.execute('SELECT title, summary FROM library.topic WHERE id=%s AND collection_id=%s', (tid, cid)).fetchone()
        if not t:
            return
        aliases = [r['alias'] for r in c.execute('SELECT alias FROM library.topic_alias WHERE topic_id=%s ORDER BY alias', (tid,)).fetchall()]
    text = identity_text(t['title'], aliases, t['summary'])
    if not embeddings.available():
        return
    try:
        v = embeddings.embed([text])[0]
    except RuntimeError:
        return
    cast = vectors.spec(config.EMBEDDING_DIM)['cast']
    with conn() as c:
        c.execute(f'UPDATE library.topic SET embedding=%s::{cast} WHERE id=%s', (embeddings.vec_literal(v), tid))


def _link_text(c, from_topic, to_topic, relation, context):
    names = {r['id']: r['title'] for r in c.execute('SELECT id, title FROM library.topic WHERE id = ANY(%s)', ([from_topic, to_topic],)).fetchall()}
    return f"{names.get(from_topic, '')} {relation.replace('_', ' ')} {names.get(to_topic, '')}. {context or ''}".strip()


def embed_link(from_topic, to_topic, relation):
    with conn() as c:
        r = c.execute('SELECT context FROM library.topic_link WHERE from_topic=%s AND to_topic=%s AND relation=%s', (from_topic, to_topic, relation)).fetchone()
        if not r or not embeddings.available():
            return
        text = _link_text(c, from_topic, to_topic, relation, r['context'])
    try:
        v = embeddings.embed([text])[0]
    except RuntimeError:
        return
    cast = vectors.spec(config.EMBEDDING_DIM)['cast']
    with conn() as c:
        c.execute(f'UPDATE library.topic_link SET embedding=%s::{cast} WHERE from_topic=%s AND to_topic=%s AND relation=%s', (embeddings.vec_literal(v), from_topic, to_topic, relation))


# the passages search reads (the current version of a page); older versions are kept for history
CURRENT_SQL = {'library.topic_chunk': "EXISTS (SELECT 1 FROM library.topic t WHERE t.id=x.topic_id AND t.status='active') AND x.version = (SELECT max(v.version) FROM library.topic_version v WHERE v.topic_id=x.topic_id AND v.status='published')",
               'library.wiki_chunk': 'x.version = (SELECT max(w.version) FROM library.wiki_version w WHERE w.source_id=x.source_id)',
               'library.source_chunk': 'true'}


def stale_rows(table, limit, current_only=False):
    """Passages of a layer whose vector is missing or was made the old way (without its place), missing ones first: [(id, text to embed)].
    current_only: only those search reads, so that after an upgrade search is right long before the history is done."""
    with conn() as c:
        rows = c.execute(f'SELECT x.id, x.text, x.heading_path, {TITLE_SQL[table]} AS title FROM {table} x WHERE (x.embedding IS NULL OR x.embedded_as IS DISTINCT FROM {EMBEDDED_AS}) '
                         f"{('AND ' + CURRENT_SQL[table]) if current_only else ''} ORDER BY (x.embedding IS NULL) DESC, x.id LIMIT %s", (limit,)).fetchall()
    return [(r['id'], place_text(r['title'], r['heading_path'], r['text'])) for r in rows]


def backfill(limit=2000):
    """Vectors still missing (no embedding model at the time, or a changed vector size): wiki chunks, topic chunks, then links. -> how many."""
    if not embeddings.available():
        return 0
    n = 0
    with conn() as c:
        links = c.execute('SELECT from_topic, to_topic, relation FROM library.topic_link WHERE embedding IS NULL LIMIT %s', (limit,)).fetchall()
    for l in links:
        embed_link(l['from_topic'], l['to_topic'], l['relation'])
        n += 1
    for current_only in (True, False):                                   # what search reads first, then the older versions
        for table in ('library.topic_chunk', 'library.wiki_chunk'):
            n += embed_passages(table, stale_rows(table, limit, current_only))
        if n:
            return n
    return n


# ---------------------------------------------------------------- passage size
def recut(cid):
    """Cut every passage of a collection again by the current rule (EMBEDDING_MAX_TOKENS or the rule changed, or once after the upgrade that records it): every
    version of its topic pages and source wikis from their markdown, every source from its stored text. The claims' wiki passage is found again.
    New passages have no vector yet: the back-fill embeds them, what search reads first. -> passages written."""
    n = 0
    with conn() as c:
        tv = c.execute('SELECT topic_id, version, markdown FROM library.topic_version WHERE collection_id=%s ORDER BY topic_id, version', (cid,)).fetchall()
        wv = c.execute('SELECT source_id, version, markdown FROM library.wiki_version WHERE collection_id=%s ORDER BY source_id, version', (cid,)).fetchall()
        st = [r['source_id'] for r in c.execute('SELECT source_id FROM library.source_text WHERE collection_id=%s ORDER BY source_id', (cid,)).fetchall()]
    for r in tv:
        n += _store_chunks('library.topic_chunk', 'topic_id', cid, r['topic_id'], r['version'], r['markdown'], embed=False)
    for r in wv:
        n += _store_chunks('library.wiki_chunk', 'source_id', cid, r['source_id'], r['version'], r['markdown'], embed=False)
        with conn() as c:
            ev = c.execute('SELECT id, quote FROM library.claim_source WHERE collection_id=%s AND source_id=%s AND wiki_version=%s', (cid, r['source_id'], r['version'])).fetchall()
        for e in ev:
            place = quote_place(cid, r['source_id'], r['version'], e['quote'])
            with conn() as c:
                c.execute('UPDATE library.claim_source SET wiki_chunk=%s WHERE id=%s', (place, e['id']))
    for sid in st:
        with conn() as c:
            t = c.execute('SELECT text FROM library.source_text WHERE source_id=%s AND collection_id=%s', (sid, cid)).fetchone()
            if t:
                n += len(store_source_chunks(c, cid, sid, chunking.chunk(t['text'])))
    words.touch(cid, 'source')
    with conn() as c:
        c.execute('UPDATE library.collection SET chunked_as=%s WHERE id=%s', (chunking.rule(), cid))
    return n


PAGES = {'library.topic_chunk': ('topic_id', 'library.topic_version'), 'library.wiki_chunk': ('source_id', 'library.wiki_version')}


def fill_positions():
    """Passages stored before their place in the page was recorded get it once: each version's page is cut again by the same rule and a passage takes the
    place of the part with its number and its text (one cut by an older rule keeps none until its collection is cut again). No passage is replaced, so
    nothing is embedded again. -> how many passages got their place."""
    n = 0
    for table, (owner, versions) in PAGES.items():
        with conn() as c:
            todo = c.execute(f'SELECT DISTINCT {owner} AS owner, version FROM {table} WHERE char_start IS NULL').fetchall()
        for t in todo:
            with conn() as c:
                page = c.execute(f'SELECT markdown FROM {versions} WHERE {owner}=%s AND version=%s', (t['owner'], t['version'])).fetchone()
                if not page:
                    continue
                parts = {p['idx']: p for p in chunking.chunk(page['markdown'] or '')}
                for r in c.execute(f'SELECT id, idx, text FROM {table} WHERE {owner}=%s AND version=%s AND char_start IS NULL', (t['owner'], t['version'])).fetchall():
                    p = parts.get(r['idx'])
                    if p and p['text'].strip() == (r['text'] or '').strip():
                        c.execute(f'UPDATE {table} SET char_start=%s, char_end=%s WHERE id=%s', (p['char_start'], p['char_end'], r['id']))
                        n += 1
    return n


def passage_span(tid, version, idx, around=1):
    """(start, end) in the topic page of a passage and its neighbours, or None when a position is not recorded (passages cut before it was)."""
    with conn() as c:
        rows = c.execute('SELECT idx, char_start, char_end FROM library.topic_chunk WHERE topic_id=%s AND version=%s AND idx BETWEEN %s AND %s ORDER BY idx',
                         (tid, version, idx - around, idx + around)).fetchall()
    mine = [r for r in rows if r['idx'] == idx]
    if not mine or any(r['char_start'] is None for r in rows):
        return None
    return rows[0]['char_start'], rows[-1]['char_end']


def recut_all():
    """Collections whose passages were cut by another rule: cut again, one by one. -> passages written."""
    with conn() as c:
        todo = [r['id'] for r in c.execute('SELECT id FROM library.collection WHERE chunked_as IS DISTINCT FROM %s', (chunking.rule(),)).fetchall()]
    return sum(recut(cid) for cid in todo)


def quote_place(cid, sid, version, quote):
    """The chunk of a wiki version that holds a quote word for word (whitespace and case aside), or None."""
    q = norm(quote)
    if not q:
        return None
    with conn() as c:
        for r in c.execute('SELECT idx, text FROM library.wiki_chunk WHERE collection_id=%s AND source_id=%s AND version=%s ORDER BY idx', (cid, sid, version)).fetchall():
            if q in norm(r['text']):
                return r['idx']
    return None


# ---------------------------------------------------------------- names the documents never mention
_TERM = re.compile(r"[A-Za-z0-9][A-Za-z0-9.\-_/+]*[A-Za-z0-9+]|[A-Za-z]")


def name_like_terms(query):
    """The words of a question that name something: codes (letters with digits: RC-09, ISO27001, v0.4), acronyms (HIPAA, USD) and capitalised
    words after the first word (Oracle, Singapore). Plain words and bare numbers are left out: their absence says little."""
    out = []
    for i, m in enumerate(_TERM.finditer(query or '')):
        t = m.group(0).strip('.-_/')
        if len(t) < 2 or t.replace('.', '').replace(',', '').isdigit():
            continue
        code = any(ch.isdigit() for ch in t) and any(ch.isalpha() for ch in t)
        acronym = sum(ch.isupper() for ch in t) >= 2 and t.upper() == t
        named = i > 0 and t[0].isupper()
        if (code or acronym or named) and t not in out:
            out.append(t)
    return out


def absent_terms(cid, query):
    """Name-like words of a question that appear in no current topic page and no approved source page of the collection (each word as a
    phrase, so RC-09 must appear as RC-09). -> [term], in question order."""
    terms = name_like_terms(query)
    if not terms:
        return []
    out = []
    with conn() as c:
        cfg = words.language(c, cid)
        for t in terms:
            hit = c.execute("SELECT 1 FROM library.topic_chunk x JOIN library.topic tp ON tp.id=x.topic_id AND tp.collection_id=x.collection_id "
                            "WHERE x.collection_id=%s AND tp.status='active' AND x.tsv @@ phraseto_tsquery(%s::regconfig, %s) "
                            "AND x.version = (SELECT max(v.version) FROM library.topic_version v WHERE v.topic_id=x.topic_id AND v.status='published') "
                            "UNION ALL SELECT 1 FROM library.wiki_chunk w JOIN library.source s ON s.id=w.source_id AND s.collection_id=w.collection_id "
                            "WHERE w.collection_id=%s AND s.wiki_status='approved' AND w.tsv @@ phraseto_tsquery(%s::regconfig, %s) LIMIT 1", (cid, cfg, t, cid, cfg, t)).fetchone()
            if not hit:
                out.append(t)
    return out


# ---------------------------------------------------------------- hybrid search
def _hybrid(c, cols, from_sql, where_sql, params, query, pool, cid=None, layer=None):
    """Run the same selection by meaning and by words (BM25 over the layer's statistics); -> (rows by id, scores by id). The chunk table must be
    aliased `x` in from_sql."""
    score, rows = {}, {}
    lists = []
    if embeddings.available():
        try:
            q = embeddings.vec_literal(embeddings.embed_query(query))
            cast = vectors.spec(config.EMBEDDING_DIM)['cast']
            c.execute('SET LOCAL hnsw.iterative_scan = strict_order')
            floor = settings.get('LIBRARY_MIN_SIMILARITY')                                       # below it, a nearest neighbour is not an answer
            lists.append([r for r in c.execute(f'SELECT {cols}, 1 - (x.embedding <=> %s::{cast}) AS sim FROM {from_sql} {where_sql} AND x.embedding IS NOT NULL ORDER BY x.embedding <=> %s::{cast} LIMIT %s',
                                               (q, *params, q, pool)).fetchall() if r['sim'] >= floor])
        except RuntimeError:
            pass
    ranked = words.bm25(c, cid, layer, from_sql, where_sql, params, query, pool)
    if ranked:
        got = {r['id']: r for r in c.execute(f'SELECT {cols}, NULL::float AS sim FROM {from_sql} WHERE x.id = ANY(%s)', ([i for i, _ in ranked],)).fetchall()}
        lists.append([{**got[i], 'bm25': s} for i, s in ranked if i in got])
    for lst in lists:
        for rank, r in enumerate(lst):
            score[r['id']] = score.get(r['id'], 0) + 1 / (60 + rank)
            if r['id'] not in rows or (r.get('sim') is not None and rows[r['id']].get('sim') is None):
                rows[r['id']] = r
    return rows, score


def search_topic_chunks(cid, query, pool=50):
    """Chunks of the published version of active topics of one collection, best first: [{topic_id, slug, title, topic_type, summary, idx, text, tokens, score, sim}]."""
    query = (query or '').strip()
    if not query:
        return []
    cols = 'x.id, x.topic_id, x.idx, x.text, x.tokens, x.heading_path, t.slug, t.title, t.topic_type, t.summary'
    frm = 'library.topic_chunk x JOIN library.topic t ON t.id=x.topic_id AND t.collection_id=x.collection_id'
    where = ("WHERE x.collection_id=%s AND t.status='active' AND x.version = (SELECT max(v.version) FROM library.topic_version v WHERE v.topic_id=x.topic_id AND v.status='published')")
    with conn() as c:
        rows, score = _hybrid(c, cols, frm, where, (cid,), query, pool, cid, 'topic')
    return [{**rows[i], 'score': score[i]} for i in sorted(score, key=score.get, reverse=True)]


def search_wiki_chunks(cid, query, pool=40, exclude_source=None):
    """Chunks of the approved (current) wiki of each source of one collection, best first."""
    query = (query or '').strip()
    if not query:
        return []
    cols = 'x.id, x.source_id, x.version, x.idx, x.text, x.heading_path, s.name, s.title, s.url'
    frm = 'library.wiki_chunk x JOIN library.source s ON s.id=x.source_id AND s.collection_id=x.collection_id'
    where = ("WHERE x.collection_id=%s AND s.wiki_status='approved' AND x.version = (SELECT max(w.version) FROM library.wiki_version w WHERE w.source_id=x.source_id)"
             + (' AND x.source_id <> %s' if exclude_source else ''))
    with conn() as c:
        rows, score = _hybrid(c, cols, frm, where, (cid, *([exclude_source] if exclude_source else [])), query, pool, cid, 'wiki')
    return [{**rows[i], 'score': score[i]} for i in sorted(score, key=score.get, reverse=True)]


def search_links(cid, query, pool=20):
    """Typed relationships of one collection whose meaning or words match: [{from_topic, to_topic, relation, context, score}] (active topics only)."""
    query = (query or '').strip()
    if not query:
        return []
    out, score = {}, {}
    with conn() as c:
        lists = []
        if embeddings.available():
            try:
                q = embeddings.vec_literal(embeddings.embed_query(query))
                cast = vectors.spec(config.EMBEDDING_DIM)['cast']
                lists.append(c.execute(f"SELECT l.from_topic, l.to_topic, l.relation, l.context FROM library.topic_link l JOIN library.topic a ON a.id=l.from_topic AND a.status='active' "
                                       f"JOIN library.topic b ON b.id=l.to_topic AND b.status='active' WHERE l.collection_id=%s AND l.embedding IS NOT NULL ORDER BY l.embedding <=> %s::{cast} LIMIT %s",
                                       (cid, q, pool)).fetchall())
            except RuntimeError:
                pass
        words = ' or '.join(re.findall(r'\w{2,}', query.lower())[:16])
        if words:
            lists.append(c.execute("SELECT l.from_topic, l.to_topic, l.relation, l.context FROM library.topic_link l JOIN library.topic a ON a.id=l.from_topic AND a.status='active' "
                                   "JOIN library.topic b ON b.id=l.to_topic AND b.status='active' WHERE l.collection_id=%s AND to_tsvector('simple', l.context || ' ' || replace(l.relation,'_',' ')) @@ websearch_to_tsquery('simple', %s) LIMIT %s",
                                   (cid, words, pool)).fetchall())
    for lst in lists:
        for rank, r in enumerate(lst):
            k = (r['from_topic'], r['to_topic'], r['relation'])
            score[k] = score.get(k, 0) + 1 / (60 + rank)
            out[k] = r
    return [{**out[k], 'score': score[k]} for k in sorted(score, key=score.get, reverse=True)]


def published(cid, tid):
    """(version, markdown) of a topic's published page, or (None, '')."""
    with conn() as c:
        r = c.execute("SELECT version, markdown FROM library.topic_version WHERE topic_id=%s AND collection_id=%s AND status='published' ORDER BY version DESC LIMIT 1", (tid, cid)).fetchone()
    return (r['version'], r['markdown']) if r else (None, '')


def approved_wiki(cid, sid):
    """(version, markdown) of a source's approved wiki, or (None, None)."""
    with conn() as c:
        r = c.execute("SELECT w.version, w.markdown FROM library.wiki_version w JOIN library.source s ON s.id=w.source_id AND s.collection_id=w.collection_id "
                      "WHERE w.source_id=%s AND w.collection_id=%s AND s.wiki_status='approved' ORDER BY w.version DESC LIMIT 1", (sid, cid)).fetchone()
    return (r['version'], r['markdown']) if r else (None, None)
