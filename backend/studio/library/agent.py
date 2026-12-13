"""What agents (MCP clients, Alfred) may do with the Library: agent retrieval over the knowledge base, collection by collection. All read only.

    library_context        START HERE. Search -> rerank -> each topic's summary, outline and matched passage -> graph of related topics (+ answerable)
    library_search         lightweight topic discovery: slugs, titles, summaries, the best matching chunk
    library_topic          one topic page, whole or one section: Markdown, outline, aliases, typed links both ways, its sources, the model entities it is about
    library_topic_claims   the atomic claims of a topic, each with its exact quote, source and source wiki version
    library_topic_sources  the source documents behind a topic, with the wiki version used
    library_traverse       BFS over typed topic links from one or more topics
    library_source_search  search the approved source wikis (the verified page written from each document)
    library_source         read a source's approved wiki (whole, around a passage, or searched inside), or its original text
    library_vocabulary     the topic types and relation types of a collection
    library_collections    which collections can I read?

Chunks are how the system FINDS, topic pages are what it RETURNS: topic pages, source wikis, original text, claims and typed
links are all chunked or embedded and searched by meaning and by words.

Rules that hold for every answer:
  * An agent sees only collections its principal holds a grant on AND that allow agents to read them (Alfred also needs the collection to allow AI).
  * Results are grouped by collection and never merged or ranked across collections.
  * Every collection block carries its usage tag and the one-line note that goes with it (public: may be shared with customers; internal: for your own
    understanding, not to be quoted to customers).
  * A collection that does not exist and one the agent may not read answer exactly the same.
"""
import functools
import re
from contextvars import ContextVar
from typing import Annotated, Literal
from pydantic import Field
from .. import access, config, embeddings, settings, skills, vectors
from ..db import J, conn
from . import bridge, index, rerank, retrieval, scope as S, topics, vocab, words

CURRENT: ContextVar = ContextVar('library_principal', default=None)       # (Scope, 'agent' | 'alfred')
NOTE = ('Every result names its collection and says whether it is `public` (may be shared with customers) or `internal` (for your own understanding: do not quote it '
        'or refer to it when you talk with customers).')


def _safe(fn):
    """An expected problem (no such collection, nothing readable) is an answer the agent can read, not a crashed call."""
    @functools.wraps(fn)
    def run(*a, **k):
        try:
            out = fn(*a, **k)
        except RuntimeError as e:
            return {'error': str(e)}
        return out if access.shows_sources() else _no_nulls(out)
    return run


def set_principal(scope, who='agent'):
    return CURRENT.set((scope, who))


def _principal():
    p = CURRENT.get()
    if not p or not settings.get('LIBRARY_ENABLED'):
        raise RuntimeError('the document library is not available to you')
    return p


def readable(principal=None):
    """The collections this principal's agent may read, as handles."""
    sc, who = principal or _principal()
    out = []
    with conn() as c:
        rows = c.execute('SELECT id FROM library.collection WHERE id::text = ANY(%s) ORDER BY lower(name)', (list(sc.grants),)).fetchall()
    for r in rows:
        try:
            col = S.open_collection(sc, r['id'])
        except Exception:
            continue
        if col.agents_may_read and (who != 'alfred' or col.allow_ai):
            out.append(col)
    return out


def available(principal=None):
    """Is there anything for this principal? (The tools are only offered when there is.)"""
    try:
        return bool(readable(principal))
    except RuntimeError:
        return False


def _pick(ref):
    cols = readable()
    ref = (ref or '').strip().lower()
    for col in cols:
        if ref in (col.id.lower(), col.slug.lower(), col.name.lower()):
            return col
    raise RuntimeError(f"no such collection: {ref or '(none given)'}. library_collections lists the ones you can read.")


def _head(col):
    return {'collection': col.name, **({'collection_id': col.id} if access.shows_sources() else {}), 'usage': col.usage, 'usage_note': S.USAGE_NOTE[col.usage]}


def _model_of(col, tid):
    """The model entities and fields a topic is about, as this caller may see them (a withheld field is left out)."""
    try:
        return [{'kind': m['kind'], 'ref': m['ref'], 'name': m['name'], 'relation': m['label']} for m in bridge.resolve(bridge.refs_of(tid, col.id)) if m['status'] == 'confirmed' and m['in_model'] is not False]
    except Exception:
        return []


def _link(col, slug):
    """A path inside the Curltale web app. Only for a credential that shows sources: an agent outside the app cannot open it."""
    return f'/library/topics/{slug}?c={col.id}' if access.shows_sources() else None


def _source_link(col, sid):
    return f'/library/sources/{sid}?c={col.id}' if access.shows_sources() else None


def _no_nulls(obj):
    """Drops every `link` (a path into the app, or None) anywhere in a result: a credential without sources gets no paths into the app."""
    if isinstance(obj, dict):
        return {k: _no_nulls(v) for k, v in obj.items() if not (k == 'link' and (v is None or str(v).startswith('/library/')))}
    if isinstance(obj, list):
        return [_no_nulls(x) for x in obj]
    return obj


def _drop_ids(blocks):
    """Collection ids are handles into the app: a credential without sources does not get them."""
    return [{k: v for k, v in b.items() if k != 'collection_id'} for b in blocks]


def _clean_markers(md):
    """A page without its `[source: ...]` citations: no marker, and no gap left where it stood."""
    return SOURCE_GAP.sub('', md or '')


# ---------------------------------------------------------------- tools
def _tokens(text):
    return max(1, len(text or '') // 4)


# The reranker reads each passage whole: every passage is cut by one rule (chunking.py, from EMBEDDING_MAX_TOKENS), so it reads exactly what was
# embedded (a shorter cut once hid facts at the end of passages). How many it reads and how many of the best reach the agent are settings,
# 0 meaning automatic: the built-in reranker is slower and less sure, an external one reads more for the same price.
AUTO_POOL = {'local': 30, 'remote': 100}
AUTO_TOP = {'local': 10, 'remote': 10}
MATCH_SHARE = 0.25                                   # a passage scoring under this share of the best one is noise, not evidence


def _pool():
    return settings.get('LIBRARY_RERANK_POOL') or AUTO_POOL.get(rerank.mode(), 10)


def _top():
    return settings.get('LIBRARY_RERANK_TOP') or AUTO_TOP.get(rerank.mode(), 5)


def _passage(h):
    head = h['title'] + (' > ' + ' > '.join(h['heading_path']) if h.get('heading_path') else '')
    return f"{head}\n{h.get('text') or ''}"


HEADING = re.compile(r'^(#{1,6})\s+(.+?)\s*#*\s*$')


def _outline(md):
    """A page's headings, indented by level: what else the page covers, so an agent knows which section to ask for."""
    out = []
    for line in (md or '').split('\n'):
        m = HEADING.match(line)
        if m:
            out.append('  ' * (len(m.group(1)) - 1) + m.group(2))
    return out


def _section(md, heading):
    """One section of a page (with its subsections) by its heading: exact, else the first heading that contains the words. -> (heading, text) or (None, None)."""
    lines = (md or '').split('\n')
    heads = [(n, len(m.group(1)), m.group(2)) for n, line in enumerate(lines) if (m := HEADING.match(line))]
    want = ' '.join((heading or '').split(' > ')[-1].lower().split())                   # a passage's section is a heading path: its last heading
    pick = next((h for h in heads if h[2].lower() == want), None) or next((h for h in heads if want and want in h[2].lower()), None)
    if not pick:
        return None, None
    n, level, title = pick
    end = next((m for m, lv, _ in heads if m > n and lv <= level), len(lines))
    return title, '\n'.join(lines[n:end]).strip()


def _topic_hits(col, query, k, passages=None, limit=None):
    """The topics of a collection that answer a question, best first: the topic page chunks found by meaning and words (the matching unit), plus topics
    whose identity (title, aliases, summary) matches. A reranker then scores the best passages (not one per topic: the passage that answers
    may not be a topic's first match) and each topic takes its best passage's score as `relevance` (0-1), which decides `answerable`.
    `passages`, when given, receives every passage the reranker scored with its score; without a reranker (or when it fails), the passages in
    search order. -> [{topic_id, slug, title, topic_type, summary, score, idx, text, section, sim, relevance}]"""
    pool = _pool()
    chunks = index.search_topic_chunks(col.id, query, pool=max(k * 10, 50, pool))
    best = {}
    for h in chunks:
        b = best.get(h['topic_id'])
        if not b:
            best[h['topic_id']] = {'topic_id': h['topic_id'], 'slug': h['slug'], 'title': h['title'], 'topic_type': h['topic_type'], 'summary': h['summary'], 'score': h['score'], 'idx': h['idx'], 'text': h['text'],
                                   'section': ' > '.join(h.get('heading_path') or []) or None, 'sim': h.get('sim'), 'relevance': None}
        else:
            b['score'] += h['score'] * 0.1                                                    # more matching chunks: a little more relevant
            if h.get('sim') is not None and (b['sim'] is None or h['sim'] > b['sim']):
                b['sim'] = h['sim']
    for rank, t in enumerate(topics.search(col.id, query, k)):                                 # identity search: catches a topic named like the question
        row = topics.find(col.id, t['slug'])
        if not row:
            continue
        if row['id'] in best:
            best[row['id']]['score'] += 1 / (60 + rank)
        else:
            best[row['id']] = {'topic_id': row['id'], 'slug': row['slug'], 'title': row['title'], 'topic_type': row['topic_type'], 'summary': row['summary'], 'score': 1 / (60 + rank), 'idx': None,
                               'text': row['summary'], 'section': None, 'sim': t.get('similarity'), 'relevance': None}
    ranked = sorted(best.values(), key=lambda x: -x['score'])
    scored = False
    if ranked and rerank.available():
        cand = [{**h, 'title': h['title']} for h in chunks[:pool]]
        seen = {h['topic_id'] for h in cand}
        cand += [{'topic_id': r['topic_id'], 'title': r['title'], 'text': r['summary'] or '', 'heading_path': [], 'idx': None} for r in ranked[:k] if r['topic_id'] not in seen]
        s = rerank.scores(query, [_passage(h) for h in cand])
        if s:
            scored = True
            for h, score in zip(cand, s):
                if h.get('idx') is not None and passages is not None:
                    passages.append({'topic_id': h['topic_id'], 'idx': h['idx'], 'text': h['text'], 'section': ' > '.join(h.get('heading_path') or []) or None, 'relevance': score})
                b = best[h['topic_id']]
                if b['relevance'] is None or score > b['relevance']:
                    b['relevance'] = score
                    if h.get('idx') is not None:                                               # the passage that answers best is the matched section
                        b['idx'], b['text'], b['section'] = h['idx'], h['text'], ' > '.join(h.get('heading_path') or []) or None
            ranked = sorted(ranked, key=lambda x: (x['relevance'] is None, -(x['relevance'] or 0), -x['score']))
    if not scored and passages is not None:
        passages.extend({'topic_id': h['topic_id'], 'idx': h['idx'], 'text': h['text'], 'section': ' > '.join(h.get('heading_path') or []) or None, 'relevance': None}
                        for h in chunks[:pool])
    return ranked[:limit or k]


def _best_passages(scored, floor):
    """The passages that best answer the question, from any topic, best first: at most LIBRARY_RERANK_TOP, each scoring at least MATCH_SHARE of the
    best one and the floor. A passage next to one already taken adds nothing (each comes with its neighbours)."""
    if any(p['relevance'] is not None for p in scored):
        scored = sorted(scored, key=lambda p: -(p['relevance'] or 0))
    out = []
    for p in scored:
        if len(out) >= _top():
            break
        if out and p['relevance'] is not None and p['relevance'] < max(floor or 0, out[0]['relevance'] * MATCH_SHARE):
            break
        if any(q['topic_id'] == p['topic_id'] and abs(q['idx'] - p['idx']) <= 1 for q in out):
            continue
        out.append(p)
    return out


def _evidence_of(md, ver, tid, ps):
    """A topic's matched passages as stretches of its page, in page order: each passage with the text just before and after, cut from the page by
    its recorded place; stretches that touch or overlap are joined, so nothing is repeated. -> [{section, text, relevance}]"""
    spans = []
    for p in sorted(ps, key=lambda p: p['idx']):
        sp = index.passage_span(tid, ver, p['idx'])
        if spans and sp and spans[-1]['span'] and sp[0] <= spans[-1]['span'][1]:
            last = spans[-1]
            last['span'] = (last['span'][0], max(last['span'][1], sp[1]))
            last['relevance'] = max(last['relevance'] or 0, p['relevance'] or 0) if p['relevance'] is not None else last['relevance']
            continue
        spans.append({'span': sp, 'text': p['text'], 'section': p['section'], 'relevance': p['relevance']})
    return [{**({'section': x['section']} if x['section'] else {}), 'text': (md[x['span'][0]:x['span'][1]].strip() if x['span'] else x['text']),
             **({'relevance': round(x['relevance'], 3)} if x['relevance'] is not None else {})} for x in spans]


SOURCE_REF = re.compile(r'`?\[source:\s*([0-9a-fA-F-]{36})\]`?')
SOURCE_GAP = re.compile(r'[ \t]*`?\[source:\s*[0-9a-fA-F-]{36}\]`?')


def _short_citations(col, markdown, legend):
    """`[source: <uuid>]` (about 15 tokens each, on every line of a page) becomes [s1], [s2]...; legend maps each short reference to the source once.
    For a credential without sources the markers are removed and the legend stays empty."""
    if not access.shows_sources():
        return _clean_markers(markdown)
    def one(m):
        sid = m.group(1).lower()
        if sid not in legend['by_id']:
            ref = f"s{len(legend['by_id']) + 1}"
            legend['by_id'][sid] = ref
            legend['list'].append({'ref': ref, 'source_id': sid})
        return f"[{legend['by_id'][sid]}]"
    return SOURCE_REF.sub(one, markdown or '')


def _legend(col, legend):
    """The sources a set of pages cites: ref, source_id, name, link (names looked up once)."""
    if not legend['list']:
        return []
    with conn() as c:
        names = {str(r['id']): r['name'] for r in c.execute('SELECT id, coalesce(title, name) AS name FROM library.source WHERE collection_id=%s AND id::text = ANY(%s)',
                                                             (col.id, [x['source_id'] for x in legend['list']])).fetchall()}
    return [{**x, 'name': names.get(x['source_id'], '(removed source)'), 'link': _source_link(col, x['source_id'])} for x in legend['list']]


def _graph(col, seeds, depth=1, max_topics=20, relations=None):
    """Multi-seed BFS over typed links, inside the collection. -> {'nodes', 'edges', 'truncated'}"""
    rel = [r.strip() for r in (relations or []) if r and r.strip()]
    inverse = {r['name']: r['inverse_name'] for r in vocab.get(col.id)['relation_types'] if r.get('inverse_name')}
    with conn() as c:
        rows = c.execute("SELECT id, slug, title, topic_type, summary FROM library.topic WHERE collection_id=%s AND status='active' AND id = ANY(%s)", (col.id, list(seeds))).fetchall()
        nodes = {r['id']: {'topic': r['slug'], 'title': r['title'], 'type': r['topic_type'], 'summary': r['summary'], 'link': _link(col, r['slug']), 'is_seed': True} for r in rows}
        edges, seen, frontier, truncated = [], set(), set(nodes), False
        for _ in range(max(1, min(int(depth), 3))):
            if not frontier or len(nodes) >= max_topics:
                break
            links = c.execute("SELECT l.from_topic, l.to_topic, l.relation, l.context FROM library.topic_link l JOIN library.topic a ON a.id=l.from_topic AND a.status='active' "
                              "JOIN library.topic b ON b.id=l.to_topic AND b.status='active' WHERE l.collection_id=%s AND (l.from_topic = ANY(%s) OR l.to_topic = ANY(%s)) "
                              "AND (cardinality(%s::text[]) = 0 OR l.relation = ANY(%s))", (col.id, list(frontier), list(frontier), rel, rel)).fetchall()
            nxt = set()
            for l in links:
                for x in (l['from_topic'], l['to_topic']):
                    if x not in nodes:
                        if len(nodes) >= max_topics:
                            truncated = True
                            continue
                        r = c.execute('SELECT slug, title, topic_type, summary FROM library.topic WHERE id=%s', (x,)).fetchone()
                        nodes[x] = {'topic': r['slug'], 'title': r['title'], 'type': r['topic_type'], 'summary': r['summary'], 'link': _link(col, r['slug']), 'is_seed': False}
                        nxt.add(x)
                key = (l['from_topic'], l['to_topic'], l['relation'])
                back = (l['to_topic'], l['from_topic'], inverse.get(l['relation']))                  # A depends_on B and B used_by A: one link, shown once
                if key not in seen and back not in seen and l['from_topic'] in nodes and l['to_topic'] in nodes:
                    seen.add(key)
                    edges.append({'from': nodes[l['from_topic']]['topic'], 'relation': l['relation'], 'to': nodes[l['to_topic']]['topic'], 'context': l['context']})
            frontier = nxt
    return {'nodes': list(nodes.values()), 'edges': edges, 'truncated': truncated}


# ---------------------------------------------------------------- tools
# ---------------------------------------------------------------- history: facts that are no longer current, on request
HISTORY = Annotated[bool, Field(description='Also return earlier facts: what the documents once stated and a newer document (or a new version of the same '
                                            'document) no longer states, each marked as no longer current. Only for questions about the past or about what changed')]
HISTORY_PER_TOPIC = 20


def _set(d):
    return {k: v for k, v in d.items() if v is not None}


def _history(col, tids, full):
    """The earlier facts of these topics: superseded claims whose document still exists (a fact of a deleted document is never shown again).
    -> {topic id: count} or, when `full`, {topic id: [{fact, quote, source, no_longer_current_since, replaced_by}]}, newest first."""
    tids = [t for t in tids if t]
    if not tids:
        return {}
    with conn() as c:
        rows = c.execute("SELECT cl.topic_id, cl.id, cl.text, cl.superseded_at, min(cs.quote) AS quote, min(coalesce(s.title, s.name)) AS source, "
                         "(SELECT r.text FROM library.claim r WHERE r.replaces=cl.id AND r.status='active' ORDER BY r.id DESC LIMIT 1) AS replaced_by "
                         "FROM library.claim cl JOIN library.claim_source cs ON cs.claim_id=cl.id AND cs.source_id IS NOT NULL "
                         "JOIN library.source s ON s.id=cs.source_id AND s.collection_id=cs.collection_id "
                         "WHERE cl.collection_id=%s AND cl.topic_id = ANY(%s) AND cl.status='superseded' "
                         "GROUP BY cl.topic_id, cl.id, cl.text, cl.superseded_at ORDER BY cl.superseded_at DESC NULLS LAST, cl.id DESC", (col.id, list(tids))).fetchall()
    out = {}
    for r in rows:
        if not full:
            out[r['topic_id']] = out.get(r['topic_id'], 0) + 1
            continue
        items = out.setdefault(r['topic_id'], [])
        if len(items) < HISTORY_PER_TOPIC:
            items.append(_set({'fact': r['text'], 'quote': r['quote'], 'source': r['source'] if access.shows_sources() else None,
                               'no_longer_current_since': r['superseded_at'].date().isoformat() if r['superseded_at'] else None, 'replaced_by': r['replaced_by']}))
    return out


def _history_fields(hist, tid, full):
    """What a topic carries about its earlier facts: the facts themselves with the flag, their number without it."""
    if not hist.get(tid):
        return {}
    return {'history': hist[tid]} if full else {'earlier_facts': hist[tid]}


def _ids_of(col, slugs):
    with conn() as c:
        return {r['slug']: r['id'] for r in c.execute('SELECT id, slug FROM library.topic WHERE collection_id=%s AND slug = ANY(%s)', (col.id, list(slugs))).fetchall()}


WORD = re.compile(r'\w{3,}', re.U)


def _words(text):
    return {w.lower() for w in WORD.findall(text or '')}


def _history_hits(col, query, floor, k=5):
    """Earlier facts that answer a question the current pages do not: the superseded facts sharing words with it, reranked. -> [{topic, title,
    fact, relevance}] at or above the relevance floor (no reranker: half the question's words in the fact)."""
    q = _words(query)
    if not q:
        return []
    with conn() as c:
        rows = c.execute("SELECT DISTINCT ON (cl.id) cl.id, cl.text, t.id AS topic_id, t.slug, t.title FROM library.claim cl JOIN library.topic t ON t.id=cl.topic_id AND t.status='active' "
                         "JOIN library.claim_source cs ON cs.claim_id=cl.id AND cs.source_id IS NOT NULL WHERE cl.collection_id=%s AND cl.status='superseded' "
                         "ORDER BY cl.id DESC LIMIT 2000", (col.id,)).fetchall()
    cand = sorted(((len(q & _words(r['text'])), r) for r in rows), key=lambda x: -x[0])
    cand = [r for n, r in cand[:30] if n]
    if not cand:
        return []
    s = rerank.scores(query, [r['text'] for r in cand]) if rerank.available() else None
    if s:
        hits = [(score, r) for score, r in zip(s, cand) if score >= (floor or 0)]
    else:
        hits = [(None, r) for r in cand if len(q & _words(r['text'])) >= len(q) / 2]
    hits.sort(key=lambda x: -(x[0] or 0))
    return [_set({'topic': r['slug'], 'title': r['title'], 'fact': r['text'], 'relevance': round(score, 3) if score is not None else None}) for score, r in hits[:k]]


@_safe
def library_collections() -> dict:
    """The document collections you may read, each with its usage tag, what it holds and how many topics it has. Call it when you need the list.
    Each result carries its collection's usage tag: `public` may be shared with customers; `internal` is for your understanding only, do not quote it to customers."""
    cols = readable()
    out = []
    with conn() as c:
        for col in cols:
            n = c.execute("SELECT (SELECT count(*) FROM library.topic WHERE collection_id=%s AND status='active') AS topics, (SELECT count(*) FROM library.source WHERE collection_id=%s AND status='ready') AS sources", (col.id, col.id)).fetchone()
            out.append({**_head(col), 'slug': col.slug, 'description': col.description, 'topics': n['topics'], 'documents': n['sources']})
    return {'collections': out, 'note': NOTE if out else 'You have no readable collections.'}


@_safe
def library_context(query: Annotated[str, Field(description="The user's question, as asked")],
                    collection: Annotated[str | None, Field(description='Limit to one collection (name, slug or id); omit to search all you may read')] = None,
                    top_n: Annotated[int, Field(description='How many topics per collection', ge=1, le=10)] = 5,
                    depth: Annotated[int, Field(description='Hops of graph traversal from the found topics', ge=1, le=3)] = 1,
                    full_pages: Annotated[bool, Field(description='Return each topic page whole instead of the matched passages (much longer)')] = False,
                    include_history: HISTORY = False) -> dict:
    """START HERE for any question the knowledge base (the company documents) may answer: what the organisation says about a policy, procedure, product, plan, price,
    offer, eligibility rule or how-to. Pass the question as asked. Searches the topic pages by meaning and words, reranks, and returns for each collection
    a map of what the documents know and the evidence for the question: `topics` (the topic pages that hold the best passages for the question,
    best first, each with its summary, its `outline` of headings and `passages`: every part of the page among the best matches, with the text just
    before and after and its section; a topic named like the question may come with no passage; pages cite sources as [s1], [s2]..., listed once in
    `sources`), `related` (more topics linked to these, with the typed links and why they are linked), `relationships` (typed links whose meaning
    matches the question), `answerable` and `confidence`. A question in several parts may be answered in several passages: read them all. When
    they do not settle the question, read more of a page with library_topic: one section by its heading from `outline` (section=...), or the whole page. If `answerable` is false, the knowledge base does not cover the question (only the `closest` topic titles come
    back): say so, do not answer from your own knowledge. `not_in_documents` lists names and codes of the question the documents never mention: say the
    documents do not mention them rather than assume an answer. `confidence` is high, low or none. `answerable` true is a hint, not a verdict: the pages
    are about the question, but may not state its answer (a list of supported systems is about "do you support X?" without naming X); check that a
    page states the fact before giving it, and if none does, say the documents do not state it.
    Pages state what is current. A topic with `earlier_facts` has facts the documents no longer state (replaced by a newer document); they come back
    only with include_history=true, each marked as no longer current: use it for questions about the past or about what changed. When only earlier
    facts match a question, `answerable` is false and `earlier_facts_match` says so: the documents no longer state it (say that, not that they
    never covered it); ask again with include_history=true to see what they used to say.
    Cite topics by title; the claims behind a page are in library_topic_claims, the documents in library_topic_sources. A topic's `model` list names the
    data entities it concerns: to apply a rule to the data, pass them to plan_query with the rule's conditions.
    Each result carries its collection's usage tag: `public` may be shared with customers; `internal` is for your understanding only, do not quote it to customers."""
    cols = [_pick(collection)] if collection else readable()
    k = max(1, min(int(top_n), 10))
    floor = settings.get('LIBRARY_MIN_RELEVANCE') if rerank.available() else 0
    need = settings.get('LIBRARY_MIN_WORDS')
    blocks, total, best_overall, absent_everywhere, most_found = [], 0, None, None, None
    for col in cols:
        scored = []
        hits = _topic_hits(col, query, k, scored, limit=100)
        if not hits:
            continue
        rel = max((h['relevance'] for h in hits if h.get('relevance') is not None), default=None)
        absent = index.absent_terms(col.id, query)
        absent_everywhere = absent if absent_everywhere is None else [t for t in absent_everywhere if t in absent]
        if rel is not None:
            best_overall = rel if best_overall is None else max(best_overall, rel)
        found = words.found_words(col.id, query)                                         # a question about something else shares few words with the collection
        if found is not None:
            most_found = found if most_found is None else max(most_found, found)
        covered = not (floor and rel is not None and rel < floor) and words.about_collection(found, need)     # no relevance score: as before
        if not covered:
            past = _history_hits(col, query, floor)                                    # what the documents no longer state may still answer it
            if past and include_history:
                full = _history(col, list(_ids_of(col, [p['topic'] for p in past]).values()), True)
                byfact = {x['fact']: x for items in full.values() for x in items}
                blocks.append({**_head(col), 'answerable': True, 'only_earlier_facts': True, **({'best_relevance': round(rel, 3)} if rel is not None else {}),
                               'earlier_facts': [{**p, **byfact.get(p['fact'], {})} for p in past]})
                continue
            _log_miss(col, query, rel, absent, hits[:3])
            blocks.append({**_head(col), 'answerable': False, **({'earlier_facts_match': len(past)} if past else {}), **({'best_relevance': round(rel, 3)} if rel is not None else {}), **({'not_in_documents': absent} if absent else {}),
                           **({'words_found': f'{found[0]} of {found[1]}'} if found is not None else {}),
                           'closest': [{'topic': h['slug'], 'title': h['title'], 'relevance': round(h['relevance'], 3) if h.get('relevance') is not None else None} for h in hits[:3]]})
            continue
        if absent:
            _log_miss(col, query, rel, absent, hits[:3])
        chosen = _best_passages(scored, floor)
        mine = {}
        for p in chosen:
            mine.setdefault(p['topic_id'], []).append(p)
        by_id = {h['topic_id']: h for h in hits}
        shown = [by_id[t] for t in mine if t in by_id]                                       # topics in the order of their best passage
        shown += [h for h in hits[:k] if h['topic_id'] not in mine][:max(0, k - len(shown))]  # then the other best topics as cards, up to top_n: the
                                                                                              # agent sees which pages exist (a cut here hid the right page)
        out, legend = [], {'by_id': {}, 'list': []}
        hist = _history(col, [h['topic_id'] for h in shown], include_history)
        for h in shown:
            ver, md = index.published(col.id, h['topic_id'])
            if not md:
                continue
            if full_pages:
                body = {'markdown': _short_citations(col, md, legend)}
            else:
                ev = [{**e, 'text': _short_citations(col, e['text'], legend)} for e in _evidence_of(md, ver, h['topic_id'], mine.get(h['topic_id'], []))]
                body = {'outline': _outline(md), **({'passages': ev} if ev else {})}
            total += sum(_tokens(x) for x in ([body['markdown']] if 'markdown' in body else [e['text'] for e in body.get('passages', [])]))
            out.append({'topic': h['slug'], 'title': h['title'], 'type': h['topic_type'], 'kind_of': bridge.kinds_of(col.id, [h['topic_id']]).get(h['topic_id'], []), 'summary': h['summary'], 'score': round(h['score'], 4),
                        **({'relevance': round(h['relevance'], 3)} if h.get('relevance') is not None else {}), 'link': _link(col, h['slug']),
                        'model': _model_of(col, h['topic_id']), **body, **_history_fields(hist, h['topic_id'], include_history)})
        if not out:
            continue
        ids = [topics.find(col.id, t['topic'])['id'] for t in out]
        graph = _graph(col, ids, depth, max_topics=len(ids) + 10)
        graph['nodes'] = [n for n in graph['nodes'] if not n['is_seed']]                    # the found topics are already above, in full
        for n in graph['nodes']:
            n.pop('is_seed', None)
        rels = []
        for l in index.search_links(col.id, query, 8)[:5]:
            with conn() as c:
                names = {r['id']: r['slug'] for r in c.execute('SELECT id, slug FROM library.topic WHERE id = ANY(%s)', ([l['from_topic'], l['to_topic']],)).fetchall()}
            rels.append({'from': names.get(l['from_topic']), 'relation': l['relation'], 'to': names.get(l['to_topic']), 'context': l['context']})
        blocks.append({**_head(col), 'answerable': True, **({'best_relevance': round(rel, 3)} if rel is not None else {}), **({'not_in_documents': absent} if absent else {}),
                       'topics': out, **({'sources': _legend(col, legend)} if access.shows_sources() else {}), 'related': graph, 'relationships': rels})
    answerable = any(b['answerable'] for b in blocks)
    only_past = answerable and all(b.get('only_earlier_facts') for b in blocks if b['answerable'])
    past_match = not answerable and any(b.get('earlier_facts_match') for b in blocks)
    absent = absent_everywhere or []
    confidence = 'none' if not answerable else 'low' if only_past or absent or (best_overall is not None and best_overall < max(floor, CONFIDENT)) else 'high'
    note = NOTE if answerable else 'The knowledge base does not cover this question. Say so; do not answer from your own knowledge.'
    if only_past:
        note += ' Only earlier facts match this question: the documents no longer state them. Answer with what they used to say, and say it is no longer current.'
    if past_match:
        note = ('The current documents do not answer this, but earlier facts (no longer stated by the documents) match it. Say the documents no longer '
                'state it; to see what they used to say, ask again with include_history=true.')
    if answerable and absent:
        note += f" The documents never mention: {', '.join(absent)}. Say so rather than assume an answer about {'it' if len(absent) == 1 else 'them'}."
    res = {'query': query, 'answerable': answerable, 'confidence': confidence, **({'not_in_documents': absent} if absent else {}), 'results': blocks,
            'meta': {'topics_found': sum(len(b.get('topics', [])) for b in blocks), 'total_tokens': total, 'best_relevance': round(best_overall, 3) if best_overall is not None else None,
                     'words_found': list(most_found) if most_found is not None else None,
                     'reranker': rerank.model_name()},
            'note': note,
            'next': ('These pages are about the question; check that one states the answer before giving it, and if none does, say the documents do not '
                     'state it. More of a page: library_topic with one heading of its `outline` as section, or the whole page. Exact quote of a fact: library_topic_claims. A detail no page carries: library_source_search, then library_source. '
                     'Applying a rule to the data: plan_query with the entities in a topic\'s `model` list. What the documents used to say: include_history=true.') if answerable else
                    ('Before saying the documents do not cover it: if the question uses a company-specific word, describe(word) gives its meaning and other '
                     'names, then try library_context with those words once.')}
    hint = _skill_hint(answerable, confidence)
    if hint:
        res['next'] += ' ' + hint
    return res


def _skill_hint(answerable, confidence):
    """A weak result names dig-deeper. A good result names nothing: the catalog in the instructions says when the other skills fit,
    and a hint on every result made obedient models load a skill for every question."""
    if not answerable or confidence == 'low':
        return skills.nudge('dig-deeper', 'If no passage states the answer, before saying so').strip()
    return ''


CONFIDENT = 0.5                                       # a best relevance at or above it, with every name of the question in the documents: confidence high


def _log_miss(col, query, rel, absent, closest):
    """A question the documents did not cover, or that names something they never mention (the miss log, for administrators). Kept LIBRARY_MISS_DAYS."""
    try:
        sc, who = _principal()
        with conn() as c:
            c.execute('INSERT INTO library.question_miss (collection_id, query, best_relevance, absent_terms, closest, caller) VALUES (%s,%s,%s,%s,%s,%s)',
                      (col.id, query[:2000], rel, absent, J([{'topic': h['slug'], 'title': h['title'], 'relevance': h.get('relevance')} for h in closest]), f'{who}:{sc.name}'))
    except Exception:                                                                       # the log never breaks an answer
        pass


@_safe
def library_search(query: Annotated[str, Field(description='What you want to find, as a question or keywords')],
                   collection: Annotated[str | None, Field(description='Limit to one collection (name, slug or id); omit to search all you may read')] = None,
                   limit: Annotated[int, Field(description='Most topics per collection', ge=1, le=20)] = 10,
                   include_history: HISTORY = False) -> dict:
    """Lightweight topic discovery in the knowledge base: slugs, titles, summaries, scores and the single best matching chunk, no page body. Use it
    to see which topics exist before reading some with library_topic, or traversing from them. Cheaper than library_context but not enough to answer from:
    to answer a question, call library_context.
    Each result carries its collection's usage tag: `public` may be shared with customers; `internal` is for your understanding only, do not quote it to customers."""
    cols = [_pick(collection)] if collection else readable()
    blocks = []
    for col in cols:
        hits = _topic_hits(col, query, max(1, min(int(limit), 20)))
        if hits:
            kinds = bridge.kinds_of(col.id, [h['topic_id'] for h in hits])
            hist = _history(col, [h['topic_id'] for h in hits], include_history)
            blocks.append({**_head(col), 'topics': [{'topic': h['slug'], 'title': h['title'], 'type': h['topic_type'], 'kind_of': kinds.get(h['topic_id'], []), 'summary': h['summary'],
                                                     'score': round(h['score'], 4), 'link': _link(col, h['slug']), 'model': _model_of(col, h['topic_id']),
                                                     'top_chunk': {'chunk_index': h['idx'], 'text': h['text']}, **_history_fields(hist, h['topic_id'], include_history)} for h in hits]})
    return {'query': query, 'results': blocks, 'note': NOTE if blocks else 'Nothing in the collections you may read matches. Say so; do not guess.',
            'next': 'Read a topic with library_topic, or ask library_context with the question to get the matched passages at once.' if blocks else 'Try library_context with the question as asked, or other words.'}


def _topic_or_error(col, topic):
    t = topics.find(col.id, topic)
    if not t:
        return None, {**_head(col), 'error': f'no topic {topic!r} in this collection (library_search finds topics)'}
    return t, None


@_safe
def library_topic(collection: Annotated[str, Field(description='Collection name, slug or id')],
                  topic: Annotated[str, Field(description='Topic slug, title or alias')],
                  section: Annotated[str | None, Field(description="Only this section of the page: a heading from the topic's `outline`. Omit for the whole page")] = None,
                  include_history: HISTORY = False) -> dict:
    """One topic page by slug, whole or one section of it: its Markdown (sources cited as [s1], [s2]..., listed in `sources`), outline, type, summary, aliases,
    typed links in both directions, the source documents behind it and the data-model entities it is about. The atomic claims with their quotes are in library_topic_claims.
    Each result carries its collection's usage tag: `public` may be shared with customers; `internal` is for your understanding only, do not quote it to customers."""
    col = _pick(collection)
    t, err = _topic_or_error(col, topic)
    if err:
        return err
    with conn() as c:
        out = c.execute("SELECT l.relation, o.slug, o.title, l.context FROM library.topic_link l JOIN library.topic o ON o.id=l.to_topic AND o.collection_id=l.collection_id WHERE l.from_topic=%s AND l.collection_id=%s AND o.status='active' ORDER BY o.title", (t['id'], col.id)).fetchall()
        inc = c.execute("SELECT l.relation, o.slug, o.title, l.context FROM library.topic_link l JOIN library.topic o ON o.id=l.from_topic AND o.collection_id=l.collection_id WHERE l.to_topic=%s AND l.collection_id=%s AND o.status='active' ORDER BY o.title", (t['id'], col.id)).fetchall()
        aliases = [r['alias'] for r in c.execute('SELECT alias FROM library.topic_alias WHERE topic_id=%s AND collection_id=%s ORDER BY alias', (t['id'], col.id)).fetchall()]
        srcs = c.execute('SELECT s.id, s.name, s.title, ts.wiki_version FROM library.topic_source ts JOIN library.source s ON s.id=ts.source_id AND s.collection_id=ts.collection_id WHERE ts.topic_id=%s ORDER BY s.name', (t['id'],)).fetchall()
    ver, md = index.published(col.id, t['id'])
    outline = _outline(md)
    part = None
    if section:
        part, md = _section(md, section)
        if part is None:
            return {**_head(col), 'topic': t['slug'], 'error': f'no section {section!r} on this page', 'outline': outline}
    legend = {'by_id': {}, 'list': []}
    md = _short_citations(col, md, legend)
    refs = legend['by_id']
    for r in srcs:                                                                      # sources behind the topic that the page does not cite get a reference too
        refs.setdefault(str(r['id']), f's{len(refs) + 1}')
    return {**_head(col), 'topic': t['slug'], 'title': t['title'], 'type': t['topic_type'], 'kind_of': bridge.kinds_of(col.id, [t['id']]).get(t['id'], []), 'summary': t['summary'],
            'link': _link(col, t['slug']), 'aliases': aliases, 'version': ver, 'outline': outline, **({'section': part} if part else {}), 'markdown': md, 'needs_revision': t['needs_revision'], 'model': _model_of(col, t['id']),
            **({'sources': [{'ref': refs[str(r['id'])], 'source_id': str(r['id']), 'name': r['title'] or r['name'], 'wiki_version': r['wiki_version'], 'link': _source_link(col, r['id'])} for r in srcs]}
               if access.shows_sources() else {}),
            'related': [{'relation': r['relation'], 'topic': r['slug'], 'title': r['title'], 'why': r['context']} for r in out],
            'related_from': [{'relation': r['relation'], 'topic': r['slug'], 'title': r['title'], 'why': r['context']} for r in inc],
            **_history_fields(_history(col, [t['id']], include_history), t['id'], include_history),
            'next': ('Exact quotes: library_topic_claims. Related topics: library_traverse. The documents behind it: library_topic_sources, then library_source.' if access.shows_sources()
                     else 'Exact quotes: library_topic_claims. Related topics: library_traverse. A detail the page lacks: library_source_search.')}


@_safe
def library_topic_claims(collection: Annotated[str, Field(description='Collection name, slug or id')],
                         topic: Annotated[str, Field(description='Topic slug, title or alias')],
                         include_history: HISTORY = False) -> dict:
    """All active claims of a topic, each with its exact quote copied from the verified document page, the document, the page version the quote comes from and
    the passage it sits in. Use it when you need provenance: "where does this fact come from?". Read the quoted page with library_source.
    Each result carries its collection's usage tag: `public` may be shared with customers; `internal` is for your understanding only, do not quote it to customers."""
    col = _pick(collection)
    t, err = _topic_or_error(col, topic)
    if err:
        return err
    with conn() as c:
        claims = c.execute("SELECT id, n, text, kind FROM library.claim WHERE topic_id=%s AND collection_id=%s AND status='active' ORDER BY n", (t['id'], col.id)).fetchall()
        ev = c.execute("SELECT cs.claim_id, cs.source_id, s.name, s.title, cs.quote, cs.wiki_version, cs.wiki_chunk FROM library.claim_source cs LEFT JOIN library.source s ON s.id=cs.source_id AND s.collection_id=cs.collection_id "
                       "WHERE cs.collection_id=%s AND cs.claim_id = ANY(%s) ORDER BY cs.id", (col.id, [x['id'] for x in claims])).fetchall()
    extra = _history_fields(_history(col, [t['id']], include_history), t['id'], include_history)
    if not access.shows_sources():                                                      # the facts and their exact words, without where they come from
        return {**_head(col), 'topic': t['slug'], 'title': t['title'],
                'claims': [{'n': x['n'], 'claim': x['text'], 'type': x['kind'], 'quotes': list(dict.fromkeys(e['quote'] for e in ev if e['claim_id'] == x['id']))} for x in claims], **extra}
    return {**_head(col), 'topic': t['slug'], 'title': t['title'], 'link': _link(col, t['slug']),
            'claims': [{'n': x['n'], 'claim': x['text'], 'type': x['kind'],
                        'sources': [{'source_id': str(e['source_id']) if e['source_id'] else None, 'name': (e['title'] or e['name']) if e['source_id'] else '(deleted source)',
                                     'wiki_version': e['wiki_version'], 'wiki_passage': e['wiki_chunk'], 'quote': e['quote'],
                                     **({'link': _source_link(col, e['source_id'])} if e['source_id'] else {})} for e in ev if e['claim_id'] == x['id']]} for x in claims], **extra,
            'next': 'To read a quote in context: library_source with its source_id and around = its wiki_passage.'}




@_safe
def library_topic_sources(collection: Annotated[str, Field(description='Collection name, slug or id')],
                          topic: Annotated[str, Field(description='Topic slug, title or alias')]) -> dict:
    """The source documents that contributed to a topic: name, kind, address, the version of each verified document page the topic was built from, and
    whether that page is still the approved one. Read a document's page with library_source.
    Each result carries its collection's usage tag: `public` may be shared with customers; `internal` is for your understanding only, do not quote it to customers."""
    if not access.shows_sources():
        return {'error': 'your credential does not show sources'}
    col = _pick(collection)
    t, err = _topic_or_error(col, topic)
    if err:
        return err
    with conn() as c:
        rows = c.execute("SELECT s.id, s.name, s.title, s.kind, s.url, s.wiki_status, ts.wiki_version, (SELECT max(version) FROM library.wiki_version w WHERE w.source_id=s.id) AS latest "
                         "FROM library.topic_source ts JOIN library.source s ON s.id=ts.source_id AND s.collection_id=ts.collection_id WHERE ts.topic_id=%s ORDER BY s.name", (t['id'],)).fetchall()
    return {**_head(col), 'topic': t['slug'], 'title': t['title'],
            'sources': [{'source_id': str(r['id']), 'name': r['title'] or r['name'], 'kind': r['kind'], **({'url': r['url']} if r['url'] else {}), 'wiki_version': r['wiki_version'],
                         'wiki_is_current': r['wiki_status'] == 'approved' and r['wiki_version'] == r['latest'], 'link': _source_link(col, r['id'])} for r in rows]}


@_safe
def library_traverse(collection: Annotated[str, Field(description='Collection name, slug or id')],
                     topic: Annotated[str | list[str], Field(description='Topic slug, title or alias to start from, or a list of them')],
                     depth: Annotated[int, Field(description='How many links to follow (1 to 3)', ge=1, le=3)] = 1,
                     relations: Annotated[list[str] | None, Field(description='Only follow these relation types, e.g. ["depends_on", "part_of"]')] = None,
                     max_topics: Annotated[int, Field(description='Ceiling on discovered topics', ge=1, le=100)] = 20,
                     include_history: HISTORY = False) -> dict:
    """BFS graph traversal from one or more topics over typed links, both directions: `topics` (with summaries) and `links` (typed edges with why they
    relate). Use it to see what a topic depends on, what it is part of, what replaces it. Links never leave the collection; no page text.
    Each result carries its collection's usage tag: `public` may be shared with customers; `internal` is for your understanding only, do not quote it to customers."""
    col = _pick(collection)
    refs = topic if isinstance(topic, list) else [topic]
    seeds = [x['id'] for x in (topics.find(col.id, r) for r in refs) if x]
    if not seeds:
        return {**_head(col), 'error': f'no topic {refs!r} in this collection'}
    g = _graph(col, seeds, depth, max_topics, relations)
    ids = _ids_of(col, [n['topic'] for n in g['nodes']])
    hist = _history(col, list(ids.values()), include_history)
    for n in g['nodes']:
        n.update(_history_fields(hist, ids.get(n['topic']), include_history))
    return {**_head(col), 'start': [n['topic'] for n in g['nodes'] if n['is_seed']], 'topics': g['nodes'], 'links': g['edges'], 'truncated': g['truncated']}


@_safe
def library_source_search(query: Annotated[str, Field(description='Concept or keywords')],
                          collection: Annotated[str | None, Field(description='Limit to one collection (name, slug or id); omit to search all you may read')] = None,
                          limit: Annotated[int, Field(description='Most documents per collection', ge=1, le=10)] = 5) -> dict:
    """Search the verified document pages (the page written from each document and checked against it) by meaning and words. Returns documents with the passage that
    matched. Use it after library_context, for a detail the topic pages do not carry, or to find which documents discuss something; then read one with
    library_source.
    Each result carries its collection's usage tag: `public` may be shared with customers; `internal` is for your understanding only, do not quote it to customers."""
    cols = [_pick(collection)] if collection else readable()
    k = max(1, min(int(limit), 10))
    blocks = []
    for col in cols:
        seen, out = set(), []
        for h in index.search_wiki_chunks(col.id, query, pool=k * 8):
            sid = str(h['source_id'])
            if sid in seen:
                continue
            seen.add(sid)
            out.append({'source_id': sid, 'name': h['title'] or h['name'], 'wiki_version': h['version'], 'passage': h['idx'], 'section': ' > '.join(h['heading_path'] or []) or None,
                        'matched': h['text'][:600], 'link': _source_link(col, sid)})
            if len(out) >= k:
                break
        if out:
            blocks.append({**_head(col), 'sources': out})
    return {'query': query, 'results': blocks, 'note': NOTE if blocks else 'No verified document page matches. Say so; do not guess.',
            'next': 'Read a match with library_source (source_id, query or around = its passage). Topic pages may already cover it: library_context.' if blocks else ''}


READ_CHARS = 12000                                                            # most text one library_source call returns
FIGURES_LISTED = 40
FIGURE_SIDE = 1024                                                            # longest side of a figure handed to an agent


def _figures_of(col, sid):
    """A document's figures, each with the passage of its original text it sits in (read it with original=true and around=passage)."""
    with conn() as c:
        rows = c.execute('SELECT label, kind, location, caption, described_by, storage_key IS NOT NULL AS has_image, same_as, char_start FROM library.source_figure '
                         'WHERE collection_id=%s AND source_id=%s ORDER BY char_start, id', (col.id, sid)).fetchall()
        if not rows:
            return []
        spans = c.execute('SELECT idx, char_start, char_end FROM library.source_chunk WHERE collection_id=%s AND source_id=%s ORDER BY idx', (col.id, sid)).fetchall()
    out = []
    for r in rows:
        at = next((p['idx'] for p in spans if p['char_start'] <= r['char_start'] < p['char_end']), None)
        out.append({'figure': r['label'], **({'location': r['location']} if r['location'] else {}), **({'caption': r['caption']} if r['caption'] else {}),
                    'described': {'ai': 'by AI', 'caption': 'caption only', 'alt': 'alt text only', 'data': 'values read from the file'}.get(r['described_by'], 'no'),
                    'image': r['has_image'], **({'same_as': r['same_as']} if r['same_as'] else {}), **({'original_passage': at} if at is not None else {})})
    return out


def _window(rows, hits, window, budget):
    """Passages for a read from rows {idx: row}: the hits whole first (best first), then their neighbours nearest first, while they fit the budget.
    -> (passages in order, neighbours left out). Only the first hit may be cut."""
    chosen, left = {}, budget

    def add(i, cut_ok=False):
        nonlocal left
        r = rows.get(i)
        if r is None or i in chosen or left <= 0:
            return
        text = r['text']
        if len(text) > left:
            if not cut_ok:
                return
            text = text[:left] + ' ...'
        left -= len(text)
        chosen[i] = {'passage': i, 'match': i in hits, 'section': ' > '.join(r.get('heading_path') or []) or None, **({'location': r['location']} if r.get('location') else {}),
                     'text': text, **({'cut': True} if text != r['text'] else {})}

    for n, h in enumerate(hits):
        add(h, cut_ok=n == 0)
    for d in range(1, window + 1):
        for h in hits:
            add(h - d)
            add(h + d)
    return [chosen[i] for i in sorted(chosen)], sorted(i for i in rows if i not in chosen)


@_safe
def library_source(collection: Annotated[str, Field(description='Collection name, slug or id')],
                   source: Annotated[str, Field(description='The document: its `source_id` (from library_topic_sources, library_topic_claims or library_source_search) or its exact file name')],
                   query: Annotated[str | None, Field(description='Search inside this document for a question or keywords')] = None,
                   around: Annotated[int | None, Field(description='Read the passages around this passage number (a `wiki_passage` of a claim, or a `passage` of a search hit)', ge=0)] = None,
                   window: Annotated[int, Field(description='With `query` or `around`: passages to add on each side of each match (nearest first, as many as fit). Keep 1: tables and lists often continue in the next passage', ge=0, le=3)] = 1,
                   original: Annotated[bool, Field(description='Read the original extracted text of the document instead of its verified page (rarely needed)')] = False) -> dict:
    """Read a source document. By default its verified page: the standalone page written from the document and checked against it, which topics and claims quote.
    With neither `query` nor `around` you get the whole verified page; `query` searches inside it (by meaning and words) and returns the best passages with
    their neighbours; `around` reads a passage and its neighbours. `original=true` reads the document's original extracted text instead (unreviewed).
    Each result carries its collection's usage tag: `public` may be shared with customers; `internal` is for your understanding only, do not quote it to customers."""
    col = _pick(collection)
    ref = (source or '').strip()
    with conn() as c:
        src = c.execute('SELECT id, name, title, kind, url, wiki_status FROM library.source WHERE collection_id=%s AND (id::text=%s OR lower(name)=lower(%s)) ORDER BY created_at DESC LIMIT 1', (col.id, ref, ref)).fetchone()
    if not src:
        return {**_head(col), 'error': f'no document {ref!r} in this collection (library_topic_sources names the documents behind a topic)'}
    sid = str(src['id'])
    head = {**_head(col), 'source_id': sid, 'name': src['title'] or src['name'], 'link': _source_link(col, sid), **({'url': src['url']} if src['url'] and access.shows_sources() else {})}
    figs = _figures_of(col, sid) if access.shows_sources() else []
    if figs:
        head['figures'] = figs[:FIGURES_LISTED]
        head['figures_note'] = ('Figures of this document (screenshots, diagrams, charts). Their descriptions are in the text, marked "described by AI" (the model\'s '
                                'words, not the document\'s). library_figure returns a figure with its image, if you can read images.' +
                                (f' {len(figs) - FIGURES_LISTED} more are not listed.' if len(figs) > FIGURES_LISTED else ''))
    if original:
        with conn() as c:
            total = c.execute('SELECT count(*) AS n FROM library.source_chunk WHERE collection_id=%s AND source_id=%s', (col.id, sid)).fetchone()['n']
            hits = [h['chunk_index'] for h in retrieval.search(col, query, 3, source_id=sid)] if query and query.strip() else ([around] if around is not None else [])
            if not hits:
                rows = c.execute('SELECT idx, location, heading_path, left(text, 120) AS start FROM library.source_chunk WHERE collection_id=%s AND source_id=%s ORDER BY idx LIMIT 150', (col.id, sid)).fetchall()
                return {**head, 'view': 'original', 'passages_in_document': total, 'note': 'Original extracted text, not reviewed.',
                        'outline': [{'passage': r['idx'], 'section': ' > '.join(r['heading_path'] or []) or None, 'starts': r['start']} for r in rows]}
            want = sorted({i for h in hits for i in range(max(0, h - window), h + window + 1)})
            rows = {r['idx']: r for r in c.execute('SELECT idx, location, heading_path, text FROM library.source_chunk WHERE collection_id=%s AND source_id=%s AND idx = ANY(%s)', (col.id, sid, want)).fetchall()}
        passages, left = _window(rows, hits, window, READ_CHARS)
        return {**head, 'view': 'original', 'passages_in_document': total, 'passages': passages, 'not_included': left, 'note': 'Original extracted text, not reviewed.'}
    ver, md = index.approved_wiki(col.id, sid)
    if md is None:
        return {**head, 'error': 'this document has no verified page yet; read its original text with original=true'}
    head = {**head, 'view': 'wiki', 'wiki_version': ver}
    if not (query and query.strip()) and around is None:
        cut = len(md) > READ_CHARS * 2
        return {**head, 'markdown': md[:READ_CHARS * 2] + ('\n\n[... the page continues: search inside it with `query`, or read on with `around`]' if cut else ''), 'truncated': cut}
    with conn() as c:
        total = c.execute('SELECT count(*) AS n FROM library.wiki_chunk WHERE collection_id=%s AND source_id=%s AND version=%s', (col.id, sid, ver)).fetchone()['n']
    if query and query.strip():
        hits = [h['idx'] for h in index.search_wiki_chunks(col.id, query, pool=30) if str(h['source_id']) == sid][:3]
    else:
        hits = [around]
    if not hits:
        return {**head, 'passages_in_page': total, 'passages': [], 'note': 'Nothing in this page matches; try other words, or read the whole page without `query`.'}
    want = sorted({i for h in hits for i in range(max(0, h - window), h + window + 1)})
    with conn() as c:
        rows = {r['idx']: r for r in c.execute('SELECT idx, heading_path, text FROM library.wiki_chunk WHERE collection_id=%s AND source_id=%s AND version=%s AND idx = ANY(%s)', (col.id, sid, ver, want)).fetchall()}
    if not rows:
        return {**head, 'error': f'the page has passages 0 to {max(total - 1, 0)}'}
    passages, left = _window(rows, hits, window, READ_CHARS)
    return {**head, 'passages_in_page': total, 'passages': passages, 'not_included': left}


@_safe
def library_figure(collection: Annotated[str, Field(description='Collection name, slug or id')],
                   source: Annotated[str, Field(description='The document: its `source_id` or its exact file name (library_source lists its figures)')],
                   figure: Annotated[str, Field(description='The figure as library_source lists it, e.g. "Figure 3" or "Chart 1" (a number alone means a Figure)')]) -> dict:
    """One figure of a source document (a screenshot, diagram, chart, picture): where it sits, its caption, what the text says about it, and the
    image itself for an agent that can read images. Use it when a step, a screen or a diagram matters to the answer and the description is not
    enough. A description marked "described by AI" is the image model's words, not the document's: the image is the evidence.
    Each result carries its collection's usage tag: `public` may be shared with customers; `internal` is for your understanding only, do not quote it to customers."""
    if not access.shows_sources():
        raise RuntimeError('figures are shown only to a credential that may see sources')
    col = _pick(collection)
    ref = (source or '').strip()
    want = (figure or '').strip()
    want = f'Figure {want}' if want.isdigit() else want
    with conn() as c:
        src = c.execute('SELECT id, name, title FROM library.source WHERE collection_id=%s AND (id::text=%s OR lower(name)=lower(%s)) ORDER BY created_at DESC LIMIT 1', (col.id, ref, ref)).fetchone()
        if not src:
            return {**_head(col), 'error': f'no document {ref!r} in this collection'}
        f = c.execute('SELECT label, kind, location, storage_key, mime, width, height, caption, alt, description, described_by, same_as FROM library.source_figure '
                      'WHERE collection_id=%s AND source_id=%s AND lower(label)=lower(%s)', (col.id, src['id'], want)).fetchone()
    head = {**_head(col), 'source_id': str(src['id']), 'name': src['title'] or src['name'], 'link': _source_link(col, str(src['id']))}
    if not f:
        return {**head, 'error': f'no {want!r} in this document: library_source lists its figures'}
    out = {**head, 'figure': f['label'], 'kind': f['kind'], **({'location': f['location']} if f['location'] else {}), **({'caption': f['caption']} if f['caption'] else {}),
           **({'alt_text': f['alt']} if f['alt'] else {}), **({'same_as': f['same_as']} if f['same_as'] else {})}
    if f['described_by'] == 'ai':
        out['description'] = f['description']
        out['description_note'] = 'Written by the AI model that read the figure, not by the document: check it against the image.'
    elif f['described_by'] == 'data' and f['description']:
        out['values'] = f['description']
    if not f['storage_key']:
        out['image'] = None
        out['note'] = 'No image is kept for this figure (a chart is read from its values; a scanned page is only described).'
        return out
    from . import figures, storage
    try:
        with storage.store().open(f['storage_key']) as fh:
            data = fh.read()
    except Exception:
        return {**out, 'image': None, 'note': 'The image could not be read from storage.'}
    im = figures._open(data)
    if im is None:
        return {**out, 'image': None, 'note': 'The image could not be read.'}
    data, mime = figures._encode(im, FIGURE_SIDE)
    out['image'] = {'mime': mime, 'attached': True}
    out['_image'] = (data, 'jpeg' if mime == 'image/jpeg' else 'png')
    return out


@_safe
def library_vocabulary(collection: Annotated[str | None, Field(description='Collection name, slug or id; omit for all you may read')] = None) -> dict:
    """The topic types and relation types (with their meaning and inverse) of a collection: the vocabulary its topics and links use.
    Each result carries its collection's usage tag: `public` may be shared with customers; `internal` is for your understanding only, do not quote it to customers."""
    cols = [_pick(collection)] if collection else readable()
    out = []
    for col in cols:
        v = vocab.get(col.id)
        out.append({**_head(col), 'topic_types': [{'name': r['name'], 'description': r['description'], 'status': r['status']} for r in v['topic_types']],
                    'relation_types': [{'name': r['name'], 'inverse': r['inverse_name'], 'description': r['description'], 'status': r['status']} for r in v['relation_types']]})
    return {'results': out}


LIBRARY = {'library_context': library_context, 'library_search': library_search, 'library_topic': library_topic, 'library_topic_claims': library_topic_claims,
           'library_topic_sources': library_topic_sources, 'library_traverse': library_traverse, 'library_source_search': library_source_search,
           'library_source': library_source, 'library_figure': library_figure, 'library_vocabulary': library_vocabulary, 'library_collections': library_collections}


def related_documents(entity_key, limit=5):
    """For the model tools: the topics, in collections this agent may read, that are about an entity. Empty when the agent has no document access."""
    try:
        p = _principal()
        cols = {c.id for c in readable(p)}
    except RuntimeError:
        return []
    blocks = [b for b in bridge.documents_for(p[0], 'entity', entity_key, limit) if b['collection_id'] in cols]
    for b in blocks:
        b['collection'] = b['collection']
    return blocks if access.shows_sources() else _no_nulls(_drop_ids(blocks))


def _brief(col, t, why):
    return {'topic': t['slug'], 'title': t['title'], 'type': t['topic_type'] if 'topic_type' in t else t.get('type'), 'summary': (t.get('summary') or '')[:200], 'why': why, 'link': _link(col, t['slug'])}


def documents_for_question(question, entity_keys, cap=25):
    """For plan_query: the topics, in collections this agent may read, that are about the entities of the question or that match its words. Brief entries (title, a line of
    summary, why it matched, where to open it): the agent opens what it needs with library_topic. Not cut to a handful: relevance decides, with a high cap that says how many more there are."""
    try:
        p = _principal()
        cols = readable(p)
    except RuntimeError:
        return []
    names = {}
    try:
        onto = bridge._onto() or {}
        names = {k: e['name'] for k, e in onto.get('entities', {}).items()}
    except Exception:
        pass
    blocks, shown, more = [], 0, 0
    for col in cols:
        found = {}
        with conn() as c:
            linked = c.execute("SELECT t.slug, t.title, t.topic_type, t.summary, r.ref FROM library.topic_model_ref r JOIN library.topic t ON t.id=r.topic_id AND t.collection_id=r.collection_id "
                               "WHERE r.collection_id=%s AND r.status='confirmed' AND r.kind='entity' AND r.ref = ANY(%s) AND t.status='active' ORDER BY t.title", (col.id, list(entity_keys))).fetchall()
        for t in linked:
            found.setdefault(t['slug'], _brief(col, t, []))['why'].append(f"is about {names.get(t['ref'], t['ref'])}")
        for t in _topic_hits(col, question, 10):
            e = found.setdefault(t['slug'], {'topic': t['slug'], 'title': t['title'], 'type': t['topic_type'], 'summary': (t['summary'] or '')[:200], 'why': [], 'link': _link(col, t['slug'])})
            e['why'].append('matches the question')
        items = list(found.values())
        room = max(0, cap - shown)
        more += max(0, len(items) - room)
        items = items[:room]
        shown += len(items)
        if items:
            blocks.append({**_head(col), 'topics': [{**i, 'why': '; '.join(i['why'])} for i in items]})
    if more and blocks:
        blocks[-1]['more_topics'] = f'{more} more matched; use library_search to see them'
    return blocks if access.shows_sources() else _no_nulls(blocks)


def lookup_name(name, limit=5):
    """For describe: a word the model does not know (an abbreviation, a product name) found in the documents this agent may read, with the model entities each topic is about."""
    try:
        p = _principal()
        cols = readable(p)
    except RuntimeError:
        return []
    blocks = []
    for col in cols:
        t = topics.find(col.id, name)
        rows = [t] if t else topics.search(col.id, name, limit)
        out = []
        for r in rows:
            slug = r['slug']
            tt = topics.find(col.id, slug)
            if not tt:
                continue
            out.append({'topic': tt['slug'], 'title': tt['title'], 'type': tt['topic_type'], 'summary': (tt['summary'] or '')[:300], 'exact': bool(t), 'model': _model_of(col, tt['id']), 'link': _link(col, tt['slug'])})
        if out:
            blocks.append({**_head(col), 'topics': out})
    return blocks if access.shows_sources() else _no_nulls(blocks)
