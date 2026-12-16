"""Word search of the Library: BM25 computed in plain SQL, with no extension.

Each collection has a language (a PostgreSQL text search configuration: english, italian... or simple for several languages): its passages'
word index (`tsv`) and the question use it, so stopwords are dropped and words are stemmed (refunds ~ refund). PostgreSQL's parser splits codes
with a separator (RC-03 gives rc and -03, SERVICE_ROLE gives servic and role), so each such code is also stored whole, without its separators
(rc03, servicerole), in passages and questions alike: a whole code scores high because it is rare.

Statistics are kept per collection and layer (topic pages, source wikis, source passages), counting only what is searched (the current version
of each page): the number of passages, their average length, and per word how many passages contain it (`library.word_df`, from ts_stat). They
are rebuilt after writes (`touch`) at most every few seconds, and every few minutes anyway (a status change that writes no passage); a lag is
harmless. A passage's length (all its words) is stored when it is written (`nwords`).

score(passage) = sum over the question's words w of  idf(w) * tf * (k1 + 1) / (tf + k1 * (1 - b + b * len / avglen)),
idf(w) = ln(1 + (N - df + 0.5) / (df + 0.5))."""
import math
import re
import threading
import uuid

from .. import settings
from ..db import conn

K1, B = 1.2, 0.75
COMMON = 0.5                     # a word in more than half the passages does not select candidates (it still scores) when rarer words exist
REBUILD_AFTER_WRITE, REBUILD_ANYWAY = 5, 600          # seconds
SMALL = 500                                           # passages: so few are counted again at once after a write (the analyzer searches between two writes)
TABLES = {'topic': 'library.topic_chunk', 'wiki': 'library.wiki_chunk', 'source': 'library.source_chunk'}

# the passages that are searched, per layer: the chunk table is aliased x; one %s for the collection id
CURRENT = {
    'topic': ("library.topic_chunk x JOIN library.topic t ON t.id=x.topic_id AND t.collection_id=x.collection_id",
              "x.collection_id=%s AND t.status='active' AND x.version = (SELECT max(v.version) FROM library.topic_version v WHERE v.topic_id=x.topic_id AND v.status='published')"),
    'wiki': ("library.wiki_chunk x JOIN library.source s ON s.id=x.source_id AND s.collection_id=x.collection_id",
             "x.collection_id=%s AND s.wiki_status='approved' AND x.version = (SELECT max(w.version) FROM library.wiki_version w WHERE w.source_id=x.source_id)"),
    'source': ("library.source_chunk x", "x.collection_id=%s"),
}

_configs, _lock = None, threading.Lock()


def configs():
    """The text search configurations this database has (simple, english, italian...)."""
    global _configs
    if _configs is None:
        with conn() as c:
            _configs = sorted(r['cfgname'] for r in c.execute('SELECT cfgname FROM pg_ts_config').fetchall())
    return _configs


def default_language():
    v = settings.get('LIBRARY_LANGUAGE') or 'english'
    return v if v in configs() else 'simple'


def language(c, cid):
    """The text search configuration of a collection: its own language, else the installation's default."""
    r = c.execute('SELECT language FROM library.collection WHERE id=%s', (cid,)).fetchone()
    v = (r or {}).get('language') or default_language()
    return v if v in configs() else 'simple'


_CODE = re.compile(r'(?<![\w.-])[A-Za-z][A-Za-z0-9]*(?:[-_.][A-Za-z0-9]+)+(?![\w-])')


def codes(text):
    """The codes of a text that the parser would split, whole and without separators: RC-03 -> rc03, SERVICE_ROLE -> servicerole,
    gpt-4.1-mini -> gpt41mini. A hyphenated word without a digit (e-mail, follow-up) is not a code."""
    out = []
    for m in _CODE.finditer(text or ''):
        t = m.group(0).rstrip('.')
        if any(ch.isdigit() for ch in t) or '_' in t:
            out.append(re.sub(r'[-_.]', '', t).lower())
    return ' '.join(out)


# what a passage stores: its words in the collection's language plus its codes whole, and how many words it has (positions, not distinct words)
_VEC = "(to_tsvector(%s::regconfig, %s) || to_tsvector('simple', %s))"


def columns(cfg, text):
    """SQL for (tsv, tsv_lang, nwords) of a passage, and its parameters."""
    k = codes(text)
    return f"{_VEC}, %s, (SELECT coalesce(sum(cardinality(u.positions)), 0) FROM unnest{_VEC} u)", (cfg, text, k, cfg, cfg, text, k)


def touch(cid, layer):
    """Passages of a layer changed: its statistics are rebuilt at the next search (at most every few seconds)."""
    with conn() as c:
        c.execute('UPDATE library.word_stat SET dirty=true WHERE collection_id=%s AND layer=%s', (cid, layer))


def _rebuild(c, cid, layer):
    frm, where = CURRENT[layer]
    lit = str(uuid.UUID(str(cid)))                                           # ts_stat takes a query text: the id is checked, then inlined
    inner = f"SELECT x.tsv FROM {frm} WHERE {where.replace('%s', chr(39) + lit + chr(39))}"
    c.execute('DELETE FROM library.word_df WHERE collection_id=%s AND layer=%s', (cid, layer))
    c.execute('INSERT INTO library.word_df (collection_id, layer, lexeme, df) SELECT %s, %s, word, ndoc FROM ts_stat(%s)', (cid, layer, inner))
    r = c.execute(f'SELECT count(*) AS n, avg(x.nwords) AS avg FROM {frm} WHERE {where}', (cid,)).fetchone()
    c.execute('INSERT INTO library.word_stat (collection_id, layer, n, avg_len, built_at, dirty) VALUES (%s,%s,%s,%s,now(),false) '
              'ON CONFLICT (collection_id, layer) DO UPDATE SET n=EXCLUDED.n, avg_len=EXCLUDED.avg_len, built_at=now(), dirty=false',
              (cid, layer, r['n'], float(r['avg'] or 0)))


def stats(c, cid, layer):
    """(passages, average length) of a layer, rebuilding the statistics when they are due. Two searches never rebuild at once: the second uses
    the statistics as they are."""
    r = c.execute('SELECT n, avg_len, dirty, extract(epoch FROM now() - built_at) AS age FROM library.word_stat WHERE collection_id=%s AND layer=%s', (cid, layer)).fetchone()
    due = r is None or (r['dirty'] and (r['n'] < SMALL or r['age'] > REBUILD_AFTER_WRITE)) or r['age'] > REBUILD_ANYWAY
    if due and c.execute('SELECT pg_try_advisory_xact_lock(hashtext(%s))', (f'words:{cid}:{layer}',)).fetchone()['pg_try_advisory_xact_lock']:
        _rebuild(c, cid, layer)
        r = c.execute('SELECT n, avg_len FROM library.word_stat WHERE collection_id=%s AND layer=%s', (cid, layer)).fetchone()
    return (r['n'], r['avg_len']) if r else (0, 0.0)


def lexemes(c, cfg, text):
    """The question's words as the passages store them (stopwords dropped, stemmed, codes whole and in parts), in question order."""
    r = c.execute(f'SELECT array(SELECT lexeme FROM unnest{_VEC} ORDER BY positions[1]) AS l', (cfg, text or '', codes(text))).fetchone()
    return list(dict.fromkeys(r['l'] or []))


def _quote(lex):
    return "'" + lex.replace('\\', '\\\\').replace("'", "''") + "'"


def bm25(c, cid, layer, frm, where, params, query, pool):
    """The passages selected by from/where (chunk table aliased x), best first by BM25 over the question's words: [(id, score)].
    `frm`/`where` may narrow the layer's current passages (one source, not this source); the statistics are the layer's."""
    cfg = language(c, cid)
    words = lexemes(c, cfg, query)
    if not words:
        return []
    n, avg = stats(c, cid, layer)
    if not n:
        return []
    df = {r['lexeme']: r['df'] for r in c.execute('SELECT lexeme, df FROM library.word_df WHERE collection_id=%s AND layer=%s AND lexeme = ANY(%s)', (cid, layer, words)).fetchall()}
    words = [w for w in words if df.get(w)]                                  # a word no passage has selects nothing and scores nothing
    if not words:
        return []
    rare = [w for w in words if df[w] / n <= COMMON]
    select = rare or words
    idf = [math.log(1 + (n - df[w] + 0.5) / (df[w] + 0.5)) for w in words]
    avg = avg or 1.0
    sql = (f"SELECT x.id, sum(w.idf * cardinality(u.positions) * {K1 + 1} / (cardinality(u.positions) + {K1} * (1 - {B} + {B} * coalesce(x.nwords, %s) / %s))) AS score "
           f"FROM {frm} CROSS JOIN LATERAL unnest(x.tsv) AS u(lexeme, positions, weights) JOIN unnest(%s::text[], %s::float8[]) AS w(lex, idf) ON w.lex = u.lexeme "
           f"{where} AND x.tsv @@ %s::tsquery GROUP BY x.id ORDER BY score DESC LIMIT %s")
    rows = c.execute(sql, (avg, avg, words, idf, *params, ' | '.join(_quote(w) for w in select), pool)).fetchall()
    return [(r['id'], float(r['score'])) for r in rows]


def found_words(cid, query, layer='topic'):
    """(how many of the question's meaningful words occur in the collection's current passages, how many it has), or None for a question with no
    meaningful word. A count, not a share: a long question or one with two parts is not penalised for the words the documents do not use."""
    with conn() as c:
        words = lexemes(c, language(c, cid), query)
        if not words:
            return None
        stats(c, cid, layer)
        have = c.execute('SELECT count(*) AS n FROM library.word_df WHERE collection_id=%s AND layer=%s AND lexeme = ANY(%s)', (cid, layer, words)).fetchone()['n']
    return have, len(words)


def about_collection(found, need):
    """Does the question share enough words with the collection: at least `need` of them, or all of them when it has fewer. need 0: always."""
    return not need or found is None or found[0] >= min(need, found[1])


# ---------------------------------------------------------------- the word index in each collection's language
def reindex(cid, batch=500):
    """Write every passage's word index again in the collection's current language (after the language changed, or once after the upgrade that
    introduced languages). -> passages rewritten."""
    done = 0
    with conn() as c:
        cfg = language(c, cid)
    for layer, table in TABLES.items():
        while True:
            with conn() as c:
                rows = c.execute(f'SELECT id, text FROM {table} WHERE collection_id=%s AND (tsv_lang IS DISTINCT FROM %s OR nwords IS NULL) ORDER BY id LIMIT %s', (cid, cfg, batch)).fetchall()
                if not rows:
                    break
                for r in rows:
                    sql, par = columns(cfg, r['text'])
                    c.execute(f'UPDATE {table} SET (tsv, tsv_lang, nwords) = ({sql}) WHERE id=%s', (*par, r['id']))
            done += len(rows)
        touch(cid, layer)
    with conn() as c:
        c.execute('UPDATE library.collection SET indexed_language=%s WHERE id=%s', (cfg, cid))
    return done


def reindex_all():
    """Collections whose word index is not in their current language (the installation default changed, or the upgrade): rewritten, one by one."""
    with conn() as c:
        rows = c.execute('SELECT id FROM library.collection').fetchall()
        todo = [r['id'] for r in rows if c.execute('SELECT indexed_language FROM library.collection WHERE id=%s', (r['id'],)).fetchone()['indexed_language'] != language(c, r['id'])]
    return sum(reindex(cid) for cid in todo)
