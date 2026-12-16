"""The topic wiki of a collection.

When a source wiki is approved, the analyzer (with search_topics / get_topic) decides which topics it creates, updates or complements and extracts
atomic claims, each with a quote copied verbatim from the wiki. The topic writer then writes or amends each topic page from the FULL verified source
wiki (not only the claims), with tools to read related topics and other approved source wikis, citing sources as `[source: <id>]`. Claims are stored
with the wiki version (and the wiki chunk) their quote comes from; a source's old claims are superseded, never deleted. A topic this source no longer
covers gets a surgical rewrite that audits each withdrawn claim against the remaining sources. Every page version is chunked and embedded; the topic's
identity vector is rebuilt from its claims; typed links are embedded too (see index.py).

Stricter than the analyzer's own output: a claim whose quote is not in the wiki is dropped (it is never given the summary as a quote); an existing page is
extended even when the analyzer says "create"; everything happens inside one collection (tools, searches and writes all carry its id)."""
import datetime
import json
import re
from pathlib import Path
from .. import config, embeddings, llm, settings, vectors
from ..db import conn, J
from . import editing, index, numcheck, retrieval, scope as S, vocab, wiki, words

PROMPTS = Path(__file__).parent / 'prompts'
MAX_TOPICS, MAX_CLAIMS = 12, 80                    # at most 12 topics per source
KINDS = ('fact', 'definition', 'rule', 'step', 'limitation')


def slugify(text):
    return re.sub(r'[^a-z0-9]+', '-', (text or '').lower()).strip('-')[:80] or 'topic'


def norm(text):
    return re.sub(r'\s+', ' ', re.sub(r'[*_`#>\[\]]', '', text or '')).strip().casefold()


# ---------------------------------------------------------------- does a page still state its facts
_ACRONYM = re.compile(r'\b[A-Z]{2,}\b')
STATED = 0.6                                       # share of a fact's words a page must contain (measured: no false alarm on 775 published facts)


def _lexemes(cfg, texts):
    """The words of each text as the collection's language reduces them (PostgreSQL text search: common words dropped, words to their stem:
    suspended ~ suspension, rimborsi ~ rimborso), without numbers, which are compared as values."""
    with conn() as c:
        rows = c.execute("SELECT i, coalesce(tsvector_to_array(to_tsvector(%s::regconfig, t)), '{}') AS w FROM unnest(%s::text[]) WITH ORDINALITY AS u(t, i)",
                         (cfg, list(texts))).fetchall()
    return [{w for w in r['w'] if not any(ch.isdigit() for ch in w)} for r in sorted(rows, key=lambda r: r['i'])]


def unstated(page, claims, cid=None):
    """The claims ({'n', 'text', 'quote'}) the page no longer states. Deterministic, no model: a fact is stated when every number, date and code it
    has is on the page (compared as values, numcheck.py), its acronyms are, and at least STATED of its words (by stem, in the collection's
    language). Tried on the claim and on each line of its quotes; the best one counts."""
    if not claims:
        return []
    with conn() as c:
        cfg = words.language(c, cid) if cid else words.default_language()
    tries = [[t for t in [cl['text'], *(cl.get('quote') or '').split('\n')] if t and t.strip()] for cl in claims]
    lex = _lexemes(cfg, [page or ''] + [t for ts in tries for t in ts])
    on_page, low, i, out = lex[0], (page or '').lower(), 1, []
    for cl, ts in zip(claims, tries):
        best = 0.0 if ts else 1.0
        for t in ts:
            w = lex[i]
            i += 1
            if numcheck.unsupported(t, [page]) or any(a.lower() not in low for a in _ACRONYM.findall(t)):
                continue
            best = max(best, sum(x in on_page for x in w) / len(w) if w else 1.0)
        if best < STATED:
            out.append(cl)
    return out


def kept_claims(c, tid, sid=None):
    """The active claims of a topic that a new version must still state: those some other source supports (a source's own earlier claims may go
    when it changes), unless a newer document's claim replaces them."""
    return [dict(r) for r in c.execute(
        "SELECT cl.n, cl.text, string_agg(cs.quote, E'\n') AS quote FROM library.claim cl JOIN library.claim_source cs ON cs.claim_id=cl.id "
        "WHERE cl.topic_id=%s AND cl.status='active' AND EXISTS (SELECT 1 FROM library.claim_source o WHERE o.claim_id=cl.id AND o.source_id IS DISTINCT FROM %s) "
        "AND NOT EXISTS (SELECT 1 FROM library.claim r WHERE r.replaces=cl.id AND r.status IN ('active','pending')) "
        "GROUP BY cl.n, cl.text ORDER BY cl.n", (tid, sid)).fetchall()]


def weigh_replacements(c, tid, sid, claims, doc_date):
    """The facts of a topic the analyzer says these claims state differently (`replaces`, a fact number), weighed by the documents' dates
    A claim from a newer document replaces the fact (the claim gets `replaces_id`); a claim from an older one is outdated; the same
    date is unsettled. A fact only this source supported is left to the source's own new version. -> (replaced facts, [(outdated claim, the
    fact)], unsettled facts)."""
    replaced, outdated, unsettled = [], [], []
    for cl in claims:
        if cl.get('replaces') is None:
            continue
        old = c.execute("SELECT cl.id, cl.n, cl.text, max(coalesce(s.doc_date, s.version_at::date, s.created_at::date)) AS at FROM library.claim cl "
                        "JOIN library.claim_source cs ON cs.claim_id=cl.id JOIN library.source s ON s.id=cs.source_id "
                        "WHERE cl.topic_id=%s AND cl.n=%s AND cl.status='active' AND cs.source_id<>%s GROUP BY cl.id, cl.n, cl.text", (tid, cl['replaces'], sid)).fetchone()
        if not old or norm(old['text']) == norm(cl['text']):
            continue
        if doc_date > old['at']:
            cl['replaces_id'] = old['id']
            replaced.append(dict(old))
        elif doc_date < old['at']:
            outdated.append((cl, dict(old)))
        else:
            unsettled.append(dict(old))
    return replaced, outdated, unsettled


def apply_replacements(c, tid):
    """Supersede the facts of a topic that an active claim replaces."""
    c.execute("UPDATE library.claim o SET status='superseded', superseded_at=now() FROM library.claim n "
              "WHERE n.topic_id=%s AND n.status='active' AND n.replaces=o.id AND o.status='active'", (tid,))


def missing_text(claims):
    return 'This version no longer states these verified facts: ' + '; '.join(f"({c['n']}) {c['text']}" if c.get('n') else c['text'] for c in claims)


# ---------------------------------------------------------------- finding topics
def find(cid, ref, drafts=False, follow=True):
    """A topic of this collection by slug, title or alias (exact); an old address of a merged topic leads to the topic that took it over."""
    states = ('active', 'draft') if drafts else ('active',)
    with conn() as c:
        t = c.execute("SELECT t.* FROM library.topic t WHERE t.collection_id=%s AND t.status = ANY(%s) AND (t.slug=%s OR lower(t.title)=lower(%s) OR EXISTS "
                      "(SELECT 1 FROM library.topic_alias a WHERE a.topic_id=t.id AND lower(a.alias)=lower(%s))) LIMIT 1", (cid, list(states), slugify(ref), ref, ref)).fetchone()
        if not t and follow:
            t = c.execute("SELECT t.* FROM library.topic_redirect r JOIN library.topic t ON t.id=r.to_topic AND t.collection_id=r.collection_id WHERE r.collection_id=%s AND r.from_slug=%s AND t.status='active'", (cid, slugify(ref))).fetchone()
    return t


def search(cid, query, k=6):
    """Topics of this collection for a question: by meaning when vectors exist, and by words in title, aliases and summary."""
    query = (query or '').strip()
    if not query:
        return []
    cast = vectors.spec(config.EMBEDDING_DIM)['cast']
    cols = "t.slug, t.title, t.topic_type, t.summary"
    out = {}
    with conn() as c:
        if embeddings.available() and c.execute('SELECT 1 FROM library.topic WHERE collection_id=%s AND embedding IS NOT NULL LIMIT 1', (cid,)).fetchone():
            try:
                q = embeddings.vec_literal(embeddings.embed_query(query))
                c.execute('SET LOCAL hnsw.iterative_scan = strict_order')
                for r in c.execute(f"SELECT {cols}, 1 - (t.embedding <=> %s::{cast}) AS sim FROM library.topic t WHERE t.collection_id=%s AND t.status='active' AND t.embedding IS NOT NULL "
                                   f"ORDER BY t.embedding <=> %s::{cast} LIMIT %s", (q, cid, q, k)).fetchall():
                    if r['sim'] >= settings.get('LIBRARY_MIN_SIMILARITY'):
                        out[r['slug']] = {**r, 'similarity': round(r['sim'], 3)}
            except RuntimeError:
                pass
        words = [w for w in re.findall(r'\w{3,}', query.lower())][:6]
        if words:
            like = ' OR '.join(['(lower(t.title) LIKE %s OR lower(t.summary) LIKE %s OR EXISTS (SELECT 1 FROM library.topic_alias a WHERE a.topic_id=t.id AND lower(a.alias) LIKE %s))'] * len(words))
            args = [x for w in words for x in (f'%{w}%',) * 3]
            for r in c.execute(f"SELECT {cols} FROM library.topic t WHERE t.collection_id=%s AND t.status='active' AND ({like}) LIMIT %s", (cid, *args, k)).fetchall():
                out.setdefault(r['slug'], {**r, 'similarity': None})
    for r in out.values():
        r.pop('sim', None)
    return sorted(out.values(), key=lambda r: -(r['similarity'] or 0))[:k]


def search_content(cid, query, k=5):
    """Topics of this collection for a question, found as agents find them: by what their pages say (meaning, words, reranker) as well as by name,
    each with the section and passage that matches best."""
    from types import SimpleNamespace
    from . import agent                                                               # (agent imports this module)
    query = (query or '').strip()
    return agent._topic_hits(SimpleNamespace(id=cid), query, k) if query else []


CITATION = re.compile(r'\[source:\s*([0-9a-fA-F-]{36})\s*\]')


def current_markdown(topic_id):
    with conn() as c:
        r = c.execute("SELECT markdown FROM library.topic_version WHERE topic_id=%s AND status='published' ORDER BY version DESC LIMIT 1", (topic_id,)).fetchone()
    return r['markdown'] if r else ''


TOOLS = [
    {'type': 'function', 'function': {'name': 'search_topics', 'description': 'Search the existing topic pages by what they say and by name. Returns each topic with the section and passage that matches best. Call this for each candidate topic you identify to find any existing topics that may overlap, be the same as, or be closely related to your candidate.',
                                      'parameters': {'type': 'object', 'properties': {'query': {'type': 'string', 'description': 'Natural language query describing the topic to search for.'},
                                                                                      'limit': {'type': 'integer', 'description': 'Maximum results (1-8). Defaults to 5.', 'default': 5}}, 'required': ['query']}}},
    {'type': 'function', 'function': {'name': 'get_topic', 'description': 'Fetch the full current content of an existing topic page by slug. Use this after search_topics to read the full page and judge whether the new source evidence should update it, complement it, or create a separate topic.',
                                      'parameters': {'type': 'object', 'properties': {'slug': {'type': 'string', 'description': 'Topic slug as returned by search_topics.'}}, 'required': ['slug']}}},
]
WRITER_TOOLS = [
    {'type': 'function', 'function': {'name': 'search_topics', 'description': 'Search the existing topic pages by what they say and by name. Use this to find related topics you plan to link to, verify that link targets exist, or discover additional context before writing relationship sentences.',
                                      'parameters': {'type': 'object', 'properties': {'query': {'type': 'string', 'description': 'Natural language query.'},
                                                                                      'limit': {'type': 'integer', 'description': 'Maximum results (1-8). Defaults to 5.', 'default': 5}}, 'required': ['query']}}},
    {'type': 'function', 'function': {'name': 'get_topic', 'description': 'Fetch the full current content of an existing topic page by slug. Use this before writing a relationship sentence so you can describe the link accurately.',
                                      'parameters': {'type': 'object', 'properties': {'slug': {'type': 'string', 'description': 'Topic slug as returned by search_topics.'}}, 'required': ['slug']}}},
    {'type': 'function', 'function': {'name': 'search_source_wikis', 'description': 'Search for other approved source wiki pages in the knowledge base by concept or keyword. Use this to find additional evidence beyond the source provided in the task. Returns source_id, title, and URL for each match.',
                                      'parameters': {'type': 'object', 'properties': {'query': {'type': 'string', 'description': 'Natural language or keyword query.'},
                                                                                      'limit': {'type': 'integer', 'description': 'Maximum results (1-8). Defaults to 5.', 'default': 5}}, 'required': ['query']}}},
    {'type': 'function', 'function': {'name': 'get_source_wiki', 'description': 'Fetch the full approved wiki markdown for a source by its source_id. Use this after search_source_wikis to read a relevant source in full.',
                                      'parameters': {'type': 'object', 'properties': {'source_id': {'type': 'string', 'description': 'Source ID as returned by search_source_wikis.'}}, 'required': ['source_id']}}},
    {'type': 'function', 'function': {'name': 'flag_conflict', 'description': 'Report a disagreement between sources that the dates do not settle (sources dated close together, an older source that is more specific or authoritative, or a real disagreement rather than an update). Only for two statements about the same thing that cannot both be true; never to say there is no conflict. The page is then held for a person to decide. Write the page without mentioning the disagreement.',
                                      'parameters': {'type': 'object', 'properties': {'statements': {'type': 'array', 'minItems': 2, 'description': 'The statements that cannot both be true, each with the source it comes from.',
                                                                                                     'items': {'type': 'object', 'properties': {'statement': {'type': 'string'}, 'source_id': {'type': 'string'}}, 'required': ['statement', 'source_id']}},
                                                                                      'reason': {'type': 'string', 'description': 'One sentence: why the dates do not settle it.'}}, 'required': ['statements', 'reason']}}}
]


class TopicTools:
    """Tools a model may use on the topics of ONE collection (the analyzer's)."""

    def __init__(self, cid):
        self.cid = str(cid)

    def __call__(self, name, args):
        if name == 'search_topics':
            hits = search_content(self.cid, str(args.get('query', '')), max(1, min(int(args.get('limit') or 5), 8)))
            return json.dumps({'topics': [{'slug': h['slug'], 'title': h['title'], 'topic_type': h['topic_type'], 'summary': h['summary'], 'section': h['section'],
                                           'passage': (h['text'] or '')[:400]} for h in hits]})
        if name == 'get_topic':
            t = find(self.cid, str(args.get('slug', '')))
            if not t:
                return json.dumps({'error': f"topic not found: {args.get('slug', '')}"})
            with conn() as c:
                facts = [{'n': r['n'], 'text': r['text']} for r in c.execute("SELECT n, text FROM library.claim WHERE topic_id=%s AND status='active' ORDER BY n", (t['id'],)).fetchall()]
            return json.dumps({'slug': t['slug'], 'title': t['title'], 'topic_type': t['topic_type'], 'summary': t['summary'], 'markdown': current_markdown(t['id']), 'facts': facts})
        raise ValueError(f'unknown tool {name}')


def added_dates(cid, ids):
    """{source id: its date} for the given ids (those that exist): the date the document states for itself, else the day its current
    version was added: a document replaced with a new version, or a web page whose content changed at a refresh, is dated by that version, so the
    writers count what it says now as the newest evidence."""
    ids = sorted({str(i) for i in ids if i})
    if not ids:
        return {}
    with conn() as c:
        return {str(r['id']): r['at'].isoformat() for r in c.execute('SELECT id, coalesce(doc_date, version_at::date, created_at::date) AS at FROM library.source WHERE collection_id=%s AND id::text = ANY(%s)', (cid, ids)).fetchall()}


def cited_dates_block(cid, markdown):
    """The sources a page cites, with each one's date: how the writer tells newer evidence from older."""
    d = added_dates(cid, CITATION.findall(markdown or ''))
    return '\n'.join(f'- `[source: {k}]` dated {v}' for k, v in sorted(d.items(), key=lambda x: x[1])) if d else ''


_NO_CONFLICT = re.compile(r'\bno (?:real |actual |genuine )?(?:conflict|contradiction|disagreement)|placeholder|not applicable|\bn/?a\b', re.I)


def conflict_statements(value):
    """The statements of a reported disagreement as one line, or '' when it is not one: fewer than two different statements, an empty list, or a
    report that there is no conflict (models sometimes call the tool to say so), or statements of one and the same source."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            pass
    if isinstance(value, list):
        items = [(str(x.get('statement', '')).strip(), str(x.get('source_id') or x.get('source') or '').strip()) if isinstance(x, dict) else (str(x).strip(), '') for x in value]
        items = [(t, src) for t, src in items if len(t) > 3 and not _NO_CONFLICT.search(t)]
        if len({norm(t) for t, _ in items}) < 2:
            return ''
        if len({src for _, src in items}) == 1 and re.fullmatch(r'[0-9a-fA-F-]{36}', items[0][1]):   # one document, or its versions: no disagreement between sources
            return ''
        return ' / '.join(f'"{t}"' + (f' `[source: {src}]`' if re.fullmatch(r'[0-9a-fA-F-]{36}', src) else f' ({src})' if src else '') for t, src in items)
    text = str(value or '').strip()
    return '' if len(re.sub(r'[\W_]+', '', text)) < 20 or _NO_CONFLICT.search(text) else text


class TopicWriterTools(TopicTools):
    """The topic writer's tools: topics, plus the approved source wikis of the same collection (search_source_wikis / get_source_wiki), plus
    flag_conflict, which records a disagreement for a person to decide (self.flags)."""

    def __init__(self, cid, current_sid=None):
        super().__init__(cid)
        self.current = str(current_sid) if current_sid else None
        self.flags = []

    def __call__(self, name, args):
        if name == 'flag_conflict':
            what, why = conflict_statements(args.get('statements')), str(args.get('reason', '')).strip()
            if not what:
                return json.dumps({'error': 'Not recorded: a disagreement needs at least two different statements that cannot both be true, each with its source. '
                                            'If there is none, do not call flag_conflict.'})
            self.flags.append({'statements': what[:1500], 'reason': why[:500]})
            return json.dumps({'ok': True, 'note': 'Recorded: the page will be held for a person to decide. Write the page without mentioning the disagreement.'})
        if name == 'search_source_wikis':
            limit = max(1, min(int(args.get('limit') or 5), 8))
            seen, out = set(), []
            for h in index.search_wiki_chunks(self.cid, str(args.get('query', '')), pool=40, exclude_source=self.current):
                sid = str(h['source_id'])
                if sid not in seen:
                    seen.add(sid)
                    out.append({'source_id': sid, 'title': h['title'] or h['name'], 'url': h['url'] or h['name'], 'matched': h['text'][:300]})
                if len(out) >= limit:
                    break
            dates = added_dates(self.cid, [o['source_id'] for o in out])
            for o in out:
                o['dated'] = dates.get(o['source_id'], '')
            return json.dumps({'sources': out})
        if name == 'get_source_wiki':
            sid = str(args.get('source_id', '')).strip()
            if not sid:
                return json.dumps({'error': 'source_id is required'})
            if sid == self.current:
                return json.dumps({'error': 'the current source wiki is already provided in the task context'})
            if not re.fullmatch(r'[0-9a-f-]{36}', sid):
                return json.dumps({'error': f'no approved wiki found for source: {sid}'})
            ver, md = index.approved_wiki(self.cid, sid)
            if md is None:
                return json.dumps({'error': f'no approved wiki found for source: {sid}'})
            with conn() as c:
                r = c.execute('SELECT name, title FROM library.source WHERE id=%s AND collection_id=%s', (sid, self.cid)).fetchone()
            return json.dumps({'source_id': sid, 'title': (r['title'] or r['name']) if r else '', 'dated': added_dates(self.cid, [sid]).get(sid, ''), 'markdown': md})
        return super().__call__(name, args)


# ---------------------------------------------------------------- analyzing
def _vocab_text(cid):
    """The ontology as the analyzer receives it: `- name — description` (pending ones marked)."""
    v = vocab.get(cid)
    fmt = lambda rows: '\n'.join(f"- {r['name']}{' (pending)' if r['status'] == 'pending' else ''}" + (f" — {r['description']}" if r.get('description') else '') for r in rows)
    return fmt(v['topic_types']) or '- Topic', fmt(v['relation_types']) or '- related_to'


def _template(cid, topic_type):
    with conn() as c:
        r = c.execute('SELECT template FROM library.topic_type WHERE collection_id=%s AND name=%s', (cid, topic_type)).fetchone()
    return (r['template'] if r else '') or ''


def _entities_text(markdown):
    """The model's entities as the analyzer sees them (structure only: name, domain, a short definition). A very large model is narrowed to the likely ones."""
    from . import bridge
    cat = bridge.entity_catalog(markdown[:2500])
    if not cat:
        return '(there is no published data model: leave model_links empty)'
    return '\n'.join(f"{k} | {e['name']} | {e.get('domain') or ''} | {(e.get('definition') or '')[:140]}" for k, e in cat.items())


def analyze(cid, markdown, title, previous=None):
    """The topic analyzer, with the collection's ontology and the data model injected; it may search and read existing topics first. `previous`: the
    topics this source already feeds, when it is a new version of a source (replaced or captured again), so they are updated rather than duplicated."""
    tt, rt = _vocab_text(cid)
    system = (PROMPTS / 'analyzer.md').read_text().replace('{{topic_types}}', tt).replace('{{relation_types}}', rt).replace('{{entities}}', _entities_text(markdown))
    before = ''
    if previous:
        rows = '\n'.join(f"- {p['slug']}: {p['title']}" for p in previous)
        before = ('This source is a new version of a document already in the collection. Its previous version fed these topics. Where the new version '
                  'still covers one of these subjects, update that topic (action "update", existing_slug set to its slug) instead of creating a new '
                  'one; leave out the ones it no longer covers.\n\n' + rows + '\n\n')
    msgs = [{'role': 'system', 'content': system}, {'role': 'user', 'content': f'{before}Source title: {title or ""}\n\nVerified source wiki:\n\n{markdown}'}]
    for attempt in range(2):
        text, _ = llm.chat_tools(msgs, TOOLS, TopicTools(cid), role='analyzer', max_rounds=20, max_tokens=12000)
        data = wiki._json_object(text)
        if isinstance(data, dict) and isinstance(data.get('topics'), list):
            return data
        msgs = msgs + [{'role': 'assistant', 'content': text or ''}, {'role': 'user', 'content': 'You have gathered sufficient evidence. Output your final JSON analysis now.'}]
    return None                                                                       # normalize() falls back to one topic from the page


def _title_from_markdown(markdown, fallback='Knowledge Topic'):
    for line in (markdown or '').splitlines():
        m = re.match(r'^#\s+(.+)$', line.strip())
        if m:
            return m.group(1).strip()[:160]
    return (fallback or 'Knowledge Topic')[:160]


def _first_paragraph(markdown):
    paras = [p.strip() for p in re.split(r'\n\s*\n', markdown or '') if p.strip()]
    for p in paras:
        if not p.startswith('#'):
            return p[:700]
    return (markdown or '').strip()[:700]


def normalize(data, markdown, fallback_title='Knowledge Topic'):
    """Keep only what can be trusted: claims whose quote really is in the source wiki, known actions, bounded sizes. No usable analysis: one topic from
    the page's title and first paragraph."""
    page = norm(markdown)
    raw_topics = (data or {}).get('topics') if isinstance(data, dict) else None
    if not isinstance(raw_topics, list) or not raw_topics:
        title, para = _title_from_markdown(markdown, fallback_title), _first_paragraph(markdown)
        raw_topics = [{'title': title, 'slug': slugify(title), 'topic_type': 'Topic', 'summary': para, 'aliases': [], 'action': 'create',
                       'claims': [{'claim_text': para, 'claim_type': 'fact', 'source_quote': para}] if para else [], 'links': []}]
        data = {'topics': raw_topics}
    topics = []
    for t in raw_topics[:MAX_TOPICS]:
        if not isinstance(t, dict):
            continue
        title = str(t.get('title') or '').strip() or fallback_title
        summary = str(t.get('summary') or '').strip() or _first_paragraph(markdown)
        claims, seen = [], set()
        for cl in (t.get('claims') or [])[:MAX_CLAIMS]:
            text, quote = str((cl or {}).get('claim_text', '')).strip(), str((cl or {}).get('source_quote', '')).strip()
            if not text or not quote or norm(quote) not in page or norm(text) in seen:
                continue                                                                  # a claim that cannot be traced to the wiki is dropped
            seen.add(norm(text))
            rf = str(cl.get('replaces_fact') or '').strip().lstrip('#c')
            claims.append({'text': text[:1000], 'kind': cl.get('claim_type') if cl.get('claim_type') in KINDS else 'fact', 'quote': quote[:1000],
                           **({'replaces': int(rf)} if rf.isdigit() else {})})
        topics.append({'title': title[:160], 'slug': slugify(t.get('slug') or title), 'action': t.get('action') if t.get('action') in ('create', 'update', 'complement') else 'create',
                       'existing_slug': str(t.get('existing_slug') or '').strip()[:120], 'topic_type': str(t.get('topic_type') or 'Topic').strip()[:80] or 'Topic',
                       'fallback': str(t.get('topic_type_fallback') or '').strip()[:80], 'summary': summary[:900],
                       'aliases': [str(a).strip()[:160] for a in (t.get('aliases') or []) if str(a).strip()][:20], 'claims': claims,
                       'model_links': [m for m in t.get('model_links') or [] if isinstance(m, dict)][:12],
                       'links': [{'target': str(l.get('target_title', '')).strip()[:160], 'relation': str(l.get('relation_type') or 'related_to').strip()[:80] or 'related_to', 'context': str(l.get('context') or '')[:500]}
                                 for l in (t.get('links') or []) if isinstance(l, dict) and str(l.get('target_title', '')).strip()][:20]})
    proposals = []
    for p in (data.get('ontology_proposals') or []):                                   # the analyzer's shape
        if isinstance(p, dict) and p.get('proposal_type') in ('topic_type', 'relation_type'):
            pay = p.get('payload') if isinstance(p.get('payload'), dict) else {}
            if str(pay.get('name', '')).strip():
                proposals.append({'kind': p['proposal_type'], 'name': str(pay['name']).strip()[:80], 'description': str(pay.get('description') or '')[:500], 'reason': str(p.get('reason') or '')[:1000]})
    for p in (data.get('vocabulary_proposals') or []):                                 # the older shape, still accepted
        if isinstance(p, dict) and p.get('kind') in ('topic_type', 'relation_type') and str(p.get('name', '')).strip():
            proposals.append({'kind': p['kind'], 'name': str(p['name']).strip()[:80], 'description': str(p.get('description') or '')[:500], 'reason': str(p.get('reason') or '')[:1000]})
    return {'topics': topics, 'proposals': proposals[:20]}


DATE_PAGE_CHARS = 6000                                  # a document states its own date near its start (title, header, first lines)
DATE_START_CHARS = 1500                                 # ...and the page written from it may leave such a line out


def read_document_date(cid, sid, force=False):
    """The date the document states for itself (it decides which document is newer), read once per approved source page version, as soon as the page is
    approved: every document then has its date before any topic work uses it, whatever order the documents are processed in. Stored in
    library.source.doc_date (NULL: it states none). -> the date or None."""
    ver, md = index.approved_wiki(cid, sid)
    if md is None:
        return None
    with conn() as c:
        row = c.execute("SELECT doc_date, stats->>'date_read' AS read FROM library.source WHERE id=%s", (sid,)).fetchone()
        first = c.execute('SELECT text FROM library.source_chunk WHERE source_id=%s ORDER BY idx LIMIT 1', (sid,)).fetchone()
    if not row or (not force and row['read'] == str(ver)):
        return row['doc_date'] if row else None
    try:
        text = llm.chat([{'role': 'system', 'content': (PROMPTS / 'document_date.md').read_text()},
                         {'role': 'user', 'content': md[:DATE_PAGE_CHARS] + (f"\n\n---\n\nHow the document itself begins:\n\n{first['text'][:DATE_START_CHARS]}" if first else '')}],
                        role='analyzer', max_tokens=200, temperature=0)
        data = wiki._json_object(text)
        day = _iso_date(data.get('document_date')) if isinstance(data, dict) else None
    except Exception:                                                                  # no date is a safe answer: the day it was added counts instead
        return row['doc_date']
    with conn() as c:
        c.execute("UPDATE library.source SET doc_date=%s, stats = coalesce(stats, '{}'::jsonb) || jsonb_build_object('date_read', %s::text) WHERE id=%s", (day, str(ver), sid))
    return day


def _iso_date(value):
    """A date the analyzer read as YYYY-MM-DD (or YYYY-MM, YYYY), or None."""
    m = re.fullmatch(r'\s*(\d{4})(?:-(\d{1,2}))?(?:-(\d{1,2}))?\s*', str(value or ''))
    if not m:
        return None
    try:
        return datetime.date(int(m[1]), int(m[2] or 1), int(m[3] or 1))
    except ValueError:
        return None


# ---------------------------------------------------------------- writing topic pages
def _fallback_page(topic, sid):
    facts = '\n'.join(f"- {c['text']} `[source: {sid}]`" for c in (topic.get('claims') or [])[:8])
    links = '\n'.join(f"- {l['target']} ({l['relation']})" for l in (topic.get('links') or [])[:12])
    return (f"# {topic['title']}\n\n## Overview\n\n{topic.get('summary') or ''}\n\n## Key Facts\n\n{facts or '- No atomic facts recorded yet.'}\n\n"
            f"## Related Topics\n\n{links or '- No related topics recorded yet.'}\n\n## Sources\n\n" + (f"- `{sid}`\n" if sid else ''))


def _candidate_json(topic):
    """The analyzer's candidate as the writer receives it."""
    return {'title': topic['title'], 'slug': topic.get('slug', ''), 'topic_type': topic.get('topic_type', 'Topic'), 'summary': topic.get('summary', ''), 'aliases': topic.get('aliases', []),
            'action': topic.get('action', 'create'), 'claims': [{'claim_text': c['text'], 'claim_type': c.get('kind', 'fact'), 'source_quote': c.get('quote', '')} for c in topic.get('claims') or []],
            'links': [{'target_title': l['target'], 'relation_type': l['relation'], 'context': l.get('context', '')} for l in topic.get('links') or []]}


_UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')


def unsupported_numbers(cid, sid, markdown, source_markdown, existing_markdown='', evidence=()):
    """The numbers, dates and codes a topic page states that none of its evidence contains. The evidence: this source's
    page, the page as it was, the approved pages of the sources it cites, their names and dates, and the pages of the topics it links to."""
    ids = sorted({str(sid)} | set(_UUID.findall(markdown or '')) - {'None'})
    texts = [source_markdown or '', existing_markdown or '', *evidence]
    with conn() as c:
        for r in c.execute("SELECT s.name, s.title, w.markdown FROM library.source s LEFT JOIN LATERAL (SELECT markdown FROM library.wiki_version w WHERE w.source_id=s.id "
                           "ORDER BY version DESC LIMIT 1) w ON s.wiki_status='approved' WHERE s.collection_id=%s AND s.id::text = ANY(%s)", (cid, ids)).fetchall():
            texts += [r['name'] or '', r['title'] or '', r['markdown'] or '']
    texts += list(added_dates(cid, ids).values())
    for slug in set(re.findall(r'\]\(([a-z0-9][a-z0-9-]*)\)', markdown or '')):
        t = find(cid, slug)
        if t:
            texts.append(current_markdown(t['id']) or '')
    return numcheck.unsupported(markdown, texts)


def unsupported_text(bad):
    return f"This version states numbers, dates or codes that none of its documents contains: {', '.join(bad)}."


def write_checked(cid, sid, topic, source_markdown, existing_markdown, keep, evidence=(), corrected=(), **kw):
    """write_topic_markdown, then three checks: the page no longer states the values of the facts a newer document replaced, it still states every fact in `keep` (claims {'n', 'text', 'quote'}), and it states no number,
    date or code its evidence lacks. A page that fails either goes to the writer once more with the facts or numbers named, and the better one is kept.
    `evidence`: more texts its numbers may come from (the held version a person approved). `corrected`: replaced sentences as they read now, whose values stay. -> (page, the facts it still leaves out, the numbers it
    still states without evidence)."""
    from . import crosscheck
    gone = [*(kw.get('replaced') or []), *(kw.get('outdated') or [])]

    def stale(page):
        return crosscheck.still_stated(page, gone, [*(k['text'] for k in keep or []), *corrected])
    md = write_topic_markdown(cid, sid, topic, source_markdown, existing_markdown, **kw)
    again = {norm(cl['text']) for cl in topic.get('claims') or []}
    earlier = [x for x in kw.get('old_claims') or [] if norm(x['text']) not in again]
    if earlier and existing_markdown:                                                  # what the new version of the document no longer says leaves the page
        try:
            md = surgical_rewrite(cid, md, earlier, sid, flags=kw.get('flags'), now_says=source_markdown) or md
        except Exception as e:
            if kw.get('strict'):
                raise WriterFailed(f'the AI model could not check the page against the new version of its document ({type(e).__name__}: {str(e)[:160]})')
            if kw.get('flags') is not None:                                            # a person looks at it
                kw['flags'].append({'text': 'The page could not be checked for what the new version of this document no longer says.'})
    lost = unstated(md, keep, cid) if keep else []
    bad = unsupported_numbers(cid, sid, md, source_markdown, existing_markdown, evidence)
    old = stale(md)
    if lost or bad or old:
        # a page that exists is corrected from where the first attempt left it; a new one is written again
        again = write_topic_markdown(cid, sid, topic, source_markdown, md if existing_markdown else '', **{**kw, 'flags': None, 'must_state': lost or None, 'unsupported': bad or None, 'stale': old or None})
        still = unstated(again, keep, cid) if keep else []
        bad2 = unsupported_numbers(cid, sid, again, source_markdown, existing_markdown, evidence)
        old2 = stale(again)
        if len(still) + len(bad2) + len(old2) < len(lost) + len(bad) + len(old):
            md, lost, bad, old = again, still, bad2, old2
    if old and kw.get('flags') is not None:                                            # a person looks at it
        kw['flags'].append({'text': f"The page still states {', '.join(old)}, which a newer document replaced: {' / '.join(gone)}"[:1500]})
    return md, lost, bad


def write_topic_markdown(cid, sid, topic, source_markdown, existing_markdown='', old_claims=None, flags=None, strict=False, suspect=None, must_state=None,
                         replaced=None, outdated=None, unsupported=None, stale=None):
    """The topic page, written, or changed with edits (editing.edit) when it exists, from the candidate and the full verified source wiki, with tools to read related topics and other approved
    source wikis of the collection. A new page that does not come back as Markdown falls back to a plain page built from the candidate. Disagreements the writer
    reports with flag_conflict are appended to `flags` (a list) when one is given. `suspect`: statements of the existing page the new evidence states
    differently with the same date (the writer decides). `must_state`: verified facts a first attempt left out. `replaced`: facts of the existing
    page this newer source replaces; `outdated`: statements of this source a newer document already replaced; `unsupported`: numbers, dates or codes
    a first attempt stated that no evidence contains."""
    parts = []
    if existing_markdown:
        parts.append(f'Existing topic page (enrich and amend this — do not drop cited facts unless the new evidence supersedes them):\n\n{existing_markdown}\n\n---')
        cited = cited_dates_block(cid, existing_markdown)
        if cited:
            parts.append(f'Sources cited on the existing page, with the date of each:\n\n{cited}\n\n---')
    if old_claims:
        block = '\n'.join(f"- claim: {c['text']}\n  quote: {c.get('quote') or '(no quote)'}" for c in old_claims)
        parts.append(f'Claims from the previous version of this source that are being replaced (for context on what changed):\n\n{block}\n\n---')
    if suspect and suspect.get('text'):
        parts.append('The analysis of this source noted that it states these statements of the existing page differently:\n\n'
                     f"> {suspect['text']}\n\n" + (f"Its note: {suspect['reason']}\n\n" if suspect.get('reason') else '')
                     + 'Both documents carry the same date. Decide with "Newer and older evidence": when the documents\' own words settle it, write the current '
                     'statement; call flag_conflict only when they do not.\n\n---')
    if replaced:
        parts.append('This source is newer than the documents behind these facts of the existing page, and states them differently. Write the new '
                     'value and leave these out of the page (the knowledge base keeps them as history):\n\n' + '\n'.join(f'- {x}' for x in replaced) + '\n\n---')
    if outdated:
        parts.append('This source also states the following, but a newer document already states it differently. Do not write these '
                     '(the knowledge base keeps them as history):\n\n' + '\n'.join(f'- {x}' for x in outdated) + '\n\n---')
    if must_state:
        parts.append('A first version of this page left out these verified facts. State each of them, unless the new source evidence replaces it:\n\n'
                     + '\n'.join(f"- {c['text']}" for c in must_state) + '\n\n---')
    if stale:
        parts.append('A first version of this page still stated these values, which a newer document replaced: ' + ', '.join(stale) +
                     '. Correct each place that has one to the current value, or leave it out; also where the page describes another page or document.\n\n---')
    if unsupported:
        parts.append('A first version of this page stated these numbers, dates or codes, and none of the evidence contains them: '
                     + ', '.join(unsupported) + '. Correct each from the evidence or leave it out. An example uses the documents\' own figures; '
                     'do not invent figures or compute new ones.\n\n---')
    added = added_dates(cid, [sid]).get(str(sid), '') if sid else ''
    parts.append(f"Source id: {sid}" + (f" (dated {added}, the newest evidence here unless a source above is dated later)" if added else '') + f"\n\nTopic candidate JSON:\n{json.dumps(_candidate_json(topic), indent=2, ensure_ascii=False)}\n\nVerified source wiki evidence:\n\n{source_markdown}")
    system = ((PROMPTS / 'topic_writer.md').read_text().replace('{{title}}', topic['title']).replace('{{type_template}}', _template(cid, topic.get('topic_type') or ''))
              .replace('{{output}}', 'The page exists: change it with edits, as described at the end.' if existing_markdown else 'Output only Markdown: the whole page, starting with its # heading.'))
    user, tools, text = '\n\n'.join(parts), TopicWriterTools(cid, sid), ''
    try:
        if existing_markdown:
            md = editing.edit(existing_markdown, system, user, WRITER_TOOLS, tools, 'topic_writer', temperature=0.2)
        else:
            text, _ = llm.chat_tools([{'role': 'system', 'content': system}, {'role': 'user', 'content': user}], WRITER_TOOLS, tools, role='topic_writer', max_rounds=12, max_tokens=12000, temperature=0.2)
    except Exception as e:
        if strict:                                                                     # a page a person approved must not become the plain fallback
            raise WriterFailed(f'the AI model could not write the page ({type(e).__name__}: {str(e)[:160]})')
        md = existing_markdown                                                         # (the checks then hold the update: the page lacks its facts)
    if flags is not None:
        flags.extend(tools.flags)
    if existing_markdown:
        return md
    md = (text or '').strip().lstrip('\ufeff')
    if not md.startswith('#'):
        md = wiki._strip_preamble(md)
    if not md.startswith('#') and strict:
        raise WriterFailed('the AI model did not return a page')
    return md if md.startswith('#') else _fallback_page(topic, sid)


def surgical_rewrite(cid, md, superseded, current_sid=None, missing_sources=(), flags=None, now_says=None, again=True):
    """The surgical rewrite: audit each withdrawn claim against the remaining sources (with tools) and remove or soften only the passages
    nothing else supports. Sources the page still cites but that no longer exist (removed, or replaced by a newer upload) are named, so that what
    rests only on them goes too. `now_says`: the source itself is still there, in a new version that reads like this. -> the revised page (as it was when all of it is still supported), or None when there is nothing to review."""
    if now_says and superseded and again:
        from . import crosscheck
        superseded = crosscheck.no_longer_said(superseded, now_says)
    if not md or not (superseded or missing_sources):
        return None
    block = '\n'.join(f"- claim: {c['text']}\n  quote: {c.get('quote') or '(no quote)'}" for c in superseded) or '(none)'
    user = f'Current topic page:\n\n{md}\n\n---\n\nClaims that are no longer attributed to any remaining source and must be reviewed:\n\n{block}'
    if now_says:
        user += f'\n\n---\n\nThese claims come from the previous version of source {current_sid}. Its new version does not say them, or says them differently:\n\n{now_says}'
    if missing_sources:
        user += ('\n\n---\n\nSources cited on this page that no longer exist (removed, or replaced by a newer upload):\n\n'
                 + '\n'.join(f'- `[source: {s}]`' for s in missing_sources))
    cited = cited_dates_block(cid, md)
    if cited:
        user += f'\n\n---\n\nSources cited on this page that still exist, with the date of each:\n\n{cited}'
    tools = TopicWriterTools(cid, current_sid)
    out = editing.edit(md, (PROMPTS / 'topic_surgical.md').read_text(), user, WRITER_TOOLS, tools, 'topic_writer')
    if flags is not None:
        flags.extend(tools.flags)
    if now_says and superseded and again:                                              # what the page still says after that gets one more pass
        gone = crosscheck.no_longer_said(superseded, out)
        left = [x for x in superseded if not any(x is g for g in gone)]
        if left:
            out = surgical_rewrite(cid, out, left, current_sid, flags=flags, now_says=now_says, again=False) or out
    return out


# ---------------------------------------------------------------- storing
def _unique_slug(c, cid, base):
    slug, n = base, 2
    while c.execute('SELECT 1 FROM library.topic WHERE collection_id=%s AND slug=%s', (cid, slug)).fetchone():
        slug = f'{base}-{n}'; n += 1
    return slug


def store_version(cid, tid, markdown, reason, status='published'):
    """A new version of a topic page (published, or held for review), chunked and embedded. -> version number."""
    with conn() as c:
        ver = _version(c, tid)
        c.execute('INSERT INTO library.topic_version (collection_id,topic_id,version,markdown,update_reason,status) VALUES (%s,%s,%s,%s,%s,%s)', (cid, tid, ver, markdown, reason, status))
        if status == 'published':
            c.execute('UPDATE library.topic SET needs_revision=false, updated_at=now() WHERE id=%s', (tid,))
    index.index_topic(cid, tid, ver, markdown)
    return ver


def supersede_from_source(c, tid, sid):
    """This source no longer states its claims on a topic: a claim only it supported is superseded (kept, with its quote, for the surgical rewrite);
    a claim another source also supports stays active and only loses this source's quote. -> the superseded claims (with their quote)."""
    rows = c.execute("SELECT DISTINCT cl.id, cl.n, cl.text, cs.quote, EXISTS (SELECT 1 FROM library.claim_source o WHERE o.claim_id=cl.id AND o.source_id IS NOT NULL AND o.source_id<>%s) AS shared "
                     "FROM library.claim cl JOIN library.claim_source cs ON cs.claim_id=cl.id AND cs.source_id=%s WHERE cl.topic_id=%s AND cl.status='active'", (sid, sid, tid)).fetchall()
    only = [r for r in rows if not r['shared']]
    if only:
        c.execute("UPDATE library.claim SET status='superseded', superseded_at=now() WHERE id = ANY(%s)", ([r['id'] for r in only],))
    shared = [r['id'] for r in rows if r['shared']]
    if shared:
        c.execute('DELETE FROM library.claim_source WHERE source_id=%s AND claim_id = ANY(%s)', (sid, shared))
    return only


def earlier_statements(c, cid, tid, sid, wiki_version, page):
    """What the version of this source the topic page was written from said, and may no longer say: the claims no other source supports, and, as the
    claims are only a selection, the other lines of that version whose words are on the page and which the new version does not repeat."""
    claims = [dict(r) for r in c.execute("SELECT DISTINCT cl.n, cl.text, cs.quote FROM library.claim cl JOIN library.claim_source cs ON cs.claim_id=cl.id AND cs.source_id=%s "
                     "WHERE cl.topic_id=%s AND cl.status='active' AND cs.wiki_version IS DISTINCT FROM %s "
                     "AND NOT EXISTS (SELECT 1 FROM library.claim_source o WHERE o.claim_id=cl.id AND o.source_id IS DISTINCT FROM %s) ORDER BY cl.n", (sid, tid, wiki_version, sid)).fetchall()]
    seen = {r['version']: r['markdown'] for r in c.execute(
        "SELECT w.version, w.markdown FROM library.wiki_version w WHERE w.source_id=%s AND (w.version=%s OR w.version=(SELECT ts.wiki_version FROM library.topic_source ts "
        "WHERE ts.topic_id=%s AND ts.source_id=%s))", (sid, wiki_version, tid, sid)).fetchall()}
    now, quoted = norm(seen.pop(wiki_version, '')), norm('\n'.join(x['quote'] or '' for x in claims))
    lines = [s.strip() for md in seen.values() for l in md.split('\n') if not l.lstrip().startswith('#') for s in re.split(r'(?<=[.!?])\s+(?=[A-Z])', l) if re.search(r'\w', s)]
    lines = [{'n': -i, 'text': re.sub(r'^[-*] ', '', l), 'quote': None} for i, l in enumerate(dict.fromkeys(lines), 1)]
    lines = [l for l in lines if norm(l['text']) not in now and norm(l['text']) not in quoted]
    absent = {x['n'] for x in unstated(page, lines, cid)}
    return claims + [l for l in lines if l['n'] not in absent]


def insert_claims(c, cid, tid, sid, wiki_version, claims, status='active'):
    """Store the source's claims on the topic with their quote and the wiki version (and chunk) the quote is in. A claim the topic already states (same
    words) is re-attached rather than duplicated, so its number stays stable. -> the claim numbers."""
    out = []
    existing = {norm(r["text"]): r for r in c.execute("SELECT id, n, text, status FROM library.claim WHERE topic_id=%s AND status<>'rejected'", (tid,)).fetchall()}
    for cl in claims:
        hit = existing.get(norm(cl['text']))
        if hit:
            claim_id, n = hit['id'], hit['n']
            if hit['status'] != 'active':
                c.execute("UPDATE library.claim SET status=%s, superseded_at=CASE WHEN %s='superseded' THEN now() END, kind=%s WHERE id=%s", (status, status, cl['kind'], claim_id))
            if cl.get('replaces_id'):
                c.execute('UPDATE library.claim SET replaces=%s WHERE id=%s', (cl['replaces_id'], claim_id))
            c.execute('DELETE FROM library.claim_source WHERE claim_id=%s AND source_id=%s', (claim_id, sid))
        else:
            n = c.execute('SELECT coalesce(max(n),0)+1 AS n FROM library.claim WHERE topic_id=%s', (tid,)).fetchone()['n']
            claim_id = c.execute("INSERT INTO library.claim (collection_id,topic_id,n,text,kind,status,replaces,superseded_at) VALUES (%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s='superseded' THEN now() END) RETURNING id",
                                 (cid, tid, n, cl['text'], cl['kind'], status, cl.get('replaces_id'), status)).fetchone()['id']
            existing[norm(cl['text'])] = {'id': claim_id, 'n': n, 'status': status}
        c.execute('INSERT INTO library.claim_source (collection_id,claim_id,source_id,quote,wiki_version,wiki_chunk) VALUES (%s,%s,%s,%s,%s,%s)',
                  (cid, claim_id, sid, cl['quote'], wiki_version, index.quote_place(cid, sid, wiki_version, cl['quote']) if wiki_version else None))
        out.append(n)
    return out


def nearest(cid, title, aliases, summary):
    """The existing active topic most like a candidate (by meaning): (row, similarity) or (None, 0). The candidate is embedded the way topics are
    (index.identity_text), so the two vectors are comparable."""
    if not embeddings.available():
        return None, 0
    try:
        q = embeddings.vec_literal(embeddings.embed([index.identity_text(title, aliases, summary)])[0])
    except RuntimeError:
        return None, 0
    cast = vectors.spec(config.EMBEDDING_DIM)['cast']
    with conn() as c:
        c.execute('SET LOCAL hnsw.iterative_scan = strict_order')
        r = c.execute(f"SELECT id, slug, title, 1 - (embedding <=> %s::{cast}) AS sim FROM library.topic WHERE collection_id=%s AND status='active' AND embedding IS NOT NULL ORDER BY embedding <=> %s::{cast} LIMIT 1", (q, cid, q)).fetchone()
    return (r, r['sim']) if r else (None, 0)


def _version(c, tid):
    return c.execute('SELECT coalesce(max(version),0)+1 AS v FROM library.topic_version WHERE topic_id=%s', (tid,)).fetchone()['v']


def _published_version(c, tid):
    r = c.execute("SELECT max(version) AS v FROM library.topic_version WHERE topic_id=%s AND status='published'", (tid,)).fetchone()
    return r['v']


def _wiki_version(cid, sid):
    with conn() as c:
        r = c.execute('SELECT max(version) AS v FROM library.wiki_version WHERE source_id=%s AND collection_id=%s', (sid, cid)).fetchone()
    return r['v'] if r else None


def flag_text(flags):
    """How a disagreement reported by the writer reads on the review page."""
    return ' '.join(f.get('text') or f"The sources disagree and their dates do not settle it: {f['statements']}" + (f" ({f['reason']})" if f['reason'] else '') for f in flags)[:1000]


def hold(cid, tid, markdown, reason, flags, base, source_id=None, lost=()):
    """Store a revision as held for review, with the writer's reported disagreement (or the verified facts it no longer states) as the reason. -> the version."""
    ver = store_version(cid, tid, markdown, reason, 'held')
    text = ' '.join(x for x in (flag_text(flags) if flags else '', missing_text(lost) if lost else '') if x)
    with conn() as c:
        c.execute("INSERT INTO library.topic_conflict (collection_id,topic_id,version,base_version,kind,description,source_id) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                  (cid, tid, ver, base, 'contradiction' if flags else 'missing_facts', text[:1000], source_id))
        c.execute('UPDATE library.topic SET needs_revision=false WHERE id=%s', (tid,))
    return ver


def target_of(cid, t):
    """The existing topic a candidate of the analyzer goes to, or None: a new topic."""
    return (find(cid, t['existing_slug'], drafts=True) if t['existing_slug'] else None) or find(cid, t['slug'], drafts=True) or find(cid, t['title'], drafts=True)


ALREADY = 0.75                                          # a new topic is held when one existing topic already states this share of its facts (and two at least)


def compare_elsewhere(cid, sid, analysis, doc_date):
    """Compare the claims of a document with what the topics it does not update say (crosscheck), and let the dates decide. Changes `analysis`:
      the other topic's document is older   its page is corrected (`corrections`, see correct_elsewhere)
      it is newer                           the claim is not written, only kept as history (`outdated`)
      same date                             the writer is told, and holds the page when it cannot settle it (`unsettled`); so is a difference that could not be confirmed
    and a new topic whose facts an existing topic mostly states already is marked (`already`): probably the same subject."""
    from . import crosscheck
    entries, targets = [], {}
    for t in analysis['topics']:
        target = target_of(cid, t)
        if target:
            targets.setdefault(str(target['id']), t)
        with conn() as c:
            facts = {r['n']: r['text'] for r in c.execute("SELECT n, text FROM library.claim WHERE topic_id=%s AND status='active'", (target['id'],)).fetchall()} if target else {}
        entries += [{'text': cl['text'], 'quote': cl['quote'], 'target': target['id'] if target else None, 'was': facts.get(cl.get('replaces')), 'topic': t, 'claim': cl} for cl in t['claims']]
    if not entries:
        return
    got = crosscheck.compare(cid, sid, entries)
    analysis['stated_on'] = {str(x['topic_id']) for x in got['same']}
    for t in analysis['topics']:
        if target_of(cid, t) or len(t['claims']) < 2:
            continue
        n = {}
        for x in got['same']:
            if entries[x['claim']]['topic'] is t:
                n.setdefault(str(x['topic_id']), [x, 0])[1] += 1
        x, k = max(n.values(), key=lambda v: v[1], default=(None, 0))
        if k >= 2 and k / len(t['claims']) >= ALREADY:
            t['already'] = {'topic_id': x['topic_id'], 'title': x['title'], 'facts': k, 'of': len(t['claims'])}
    for d in got['differs']:
        e, at = entries[d['claim']], datetime.date.fromisoformat(d['at'])
        t, cl = e['topic'], e['claim']
        if str(d['topic_id']) == str(e['target']) and (not d['sure'] or at == datetime.date.min):   # its own topic: the writer reads that page anyway
            continue
        if at > doc_date and d['sure']:
            if any(x is cl for x in t['claims']):
                t['claims'] = [x for x in t['claims'] if x is not cl]
                t.setdefault('outdated', []).append(cl)
        elif at >= doc_date:
            t.setdefault('unsettled', []).append(d)
        elif str(d['topic_id']) in targets:                                            # the document updates that topic as well: part of that update
            mine = targets[str(d['topic_id'])]
            if d['sure']:
                _replace_on(mine, cl, d)
            else:                                                                      # a person looks at that update
                mine.setdefault('doubts', []).append({**d, 'new': cl})
        else:
            analysis.setdefault('corrections', {}).setdefault(str(d['topic_id']), []).append({**d, 'new': cl})


def _replace_on(t, cl, d):
    """A confirmed difference with a topic this document updates as well joins that update: the facts behind the sentence are replaced, each by the
    whole fact corrected; when none is recognised, the writer is told which sentence the claim replaces."""
    from . import crosscheck
    edits = d['edits'] or [(d['sentence'], cl['text'])]
    with conn() as c:
        ns = {r['id']: r['n'] for r in c.execute("SELECT id, n FROM library.claim WHERE topic_id=%s AND status='active'", (d['topic_id'],)).fetchall()}
        behind, _ = crosscheck.facts_behind(c, d['topic_id'], edits)
    stated = {norm(x['text']) for x in t['claims']}
    for fact, text, k in behind:
        if any(x.get('replaces') == ns[fact] for x in t['claims']):
            continue
        whole = crosscheck.corrected_fact(text, *edits[k], '')[:1000]
        mine = next((x for x in t['claims'] if x is cl), None)
        if mine and mine.get('replaces') is None and numcheck.values(whole) == numcheck.values(cl['text']):
            mine['replaces'] = ns[fact]                                                # the claim says all the old fact did
        elif norm(whole) not in stated:
            t['claims'].append({**cl, 'text': whole, 'replaces': ns[fact]})
            stated.add(norm(whole))
    if not behind:
        t.setdefault('replaced_texts', []).append(d['sentence'])
        now = d['sentence'] if all(old in d['sentence'] for old, _ in edits) else ''
        for old, new in edits:
            now = now.replace(old, new) if now else ''
        t.setdefault('corrected', []).extend([now] if now else [new for _, new in edits])
        if norm(cl['text']) not in stated:
            t['claims'].append({k: v for k, v in cl.items() if k != 'replaces'})


def newer_text(items, doc_date):
    return 'A newer document states this differently: ' + ' '.join(dict.fromkeys(
        f'the page says "{d["sentence"]}" (from {d["at"]}), the new document says "{d["new"]["text"]}" (from {doc_date.isoformat()}).' for d in items))


def correct_elsewhere(cid, sid, wiki_version, corrections, doc_date):
    """Correct the pages this document is not about but whose facts it replaces: only the sentences concerned are edited. The correction is published when
    it is certain (the comparison was confirmed, every edit could be made, the fact behind each edited sentence is known, and the page keeps its
    other facts); otherwise it is held for a person. -> (slugs corrected, slugs held)."""
    from . import crosscheck
    done, waiting = [], []
    for tid, items in corrections.items():
        with conn() as c:
            row = c.execute("SELECT slug, title, summary FROM library.topic WHERE id=%s AND status='active'", (tid,)).fetchone()
            if not row or c.execute("SELECT 1 FROM library.topic_conflict WHERE topic_id=%s AND source_id=%s AND status='open'", (tid, sid)).fetchone():
                continue                                                               # this document already has a change waiting on that page
            base = _published_version(c, tid)
        page = current_markdown(tid)
        md, made, ok = crosscheck.apply_edits(page, [(o, n, f"{d['new']['text']} {d['new']['quote']}") for d in items for o, n in d['edits']], sid)
        with conn() as c:
            facts, known = crosscheck.facts_behind(c, tid, made)
            certain, claims = ok and known and bool(made) and not crosscheck.left_behind(md, made) and all(d['sure'] and d['edits'] for d in items), []
            for fact, text, k in facts:
                old, new = made[k]
                cl = next((d['new'] for d in items if any(crosscheck.same_text(n, new) for _, n in d['edits'])), items[0]['new'])
                claims.append({'text': crosscheck.corrected_fact(text, old, new, md)[:1000], 'kind': cl['kind'], 'quote': cl['quote'], 'replaces_id': fact})
            stale_ns = {r['n'] for r in c.execute('SELECT n FROM library.claim WHERE id = ANY(%s)', ([f for f, _, _ in facts],)).fetchall()}
            lost = unstated(md, [k for k in kept_claims(c, tid, sid) if k['n'] not in stale_ns], cid) if made else []
            already_lost = {k['n'] for k in unstated(page, kept_claims(c, tid, sid), cid)}
            lost = [k for k in lost if k['n'] not in already_lost]                     # only what the edits took away
        certain = certain and not lost
        ver = store_version(cid, tid, md, f'Corrected from source {sid}, which states a fact of this page differently', 'published' if certain else 'held')
        with conn() as c:
            if claims:
                insert_claims(c, cid, tid, sid, wiki_version, claims, 'active' if certain else 'pending')
            if certain:
                apply_replacements(c, tid)
                c.execute('INSERT INTO library.topic_source (collection_id,topic_id,source_id,wiki_version) VALUES (%s,%s,%s,%s) ON CONFLICT (topic_id, source_id) DO UPDATE SET wiki_version=EXCLUDED.wiki_version',
                          (cid, tid, sid, wiki_version))
                c.execute('UPDATE library.topic SET updated_at=now(), summary=%s WHERE id=%s', (crosscheck.corrected_summary(row['summary'], made), tid))
            else:
                why = newer_text(items, doc_date)
                c.execute("INSERT INTO library.topic_conflict (collection_id,topic_id,version,base_version,kind,description,source_id) VALUES (%s,%s,%s,%s,'contradiction',%s,%s)",
                          (cid, tid, ver, base, (why + (' ' + missing_text(lost) if lost else ''))[:1000], sid))
        if certain:
            index.embed_topic(cid, tid)
        (done if certain else waiting).append(row['slug'])
    return done, waiting


def run(cid, sid, markdown, title, ctx=None, user='system'):
    """Update the topic wiki of one collection from an approved source wiki. Changes that contradict the existing page, and new topics that look like
    an existing one, are written but held for a person (the review gate). Returns {'created', 'updated', 'held', 'proposals', 'revised'}."""
    step = ctx.progress if ctx else (lambda *a, **k: None)
    step('deciding which topics this source changes', 20)
    wiki_version = _wiki_version(cid, sid)
    with conn() as c:
        prev_rows = c.execute("SELECT t.id, t.slug, t.title FROM library.topic_source ts JOIN library.topic t ON t.id=ts.topic_id WHERE ts.source_id=%s AND ts.collection_id=%s AND t.status='active' ORDER BY t.title",
                              (sid, cid)).fetchall()
        prev_topics = {str(r['topic_id']) for r in c.execute('SELECT topic_id FROM library.topic_source WHERE source_id=%s AND collection_id=%s', (sid, cid)).fetchall()}
    analysis = normalize(analyze(cid, markdown, title, previous=[dict(r) for r in prev_rows]), markdown, title or 'Knowledge Topic')
    read_document_date(cid, sid)                                                      # read when the page was approved; read now if it was not
    with conn() as c:
        doc_date = c.execute('SELECT coalesce(doc_date, version_at::date, created_at::date) AS at FROM library.source WHERE id=%s', (sid,)).fetchone()['at']
    compare_elsewhere(cid, sid, analysis, doc_date)
    created, updated, held_list, by_title, touched, held_titles, new_topics = [], [], [], {}, [], set(), set()
    v = vocab.get(cid)
    approved_t = {r['name'] for r in v['topic_types'] if r['status'] == 'approved'}
    known_t = {r['name'] for r in v['topic_types']}
    approved_r = {r['name'] for r in v['relation_types'] if r['status'] == 'approved'}
    known_r = {r['name'] for r in v['relation_types']}
    proposals = list(analysis['proposals'])
    seen_p = {(p['kind'], p['name']) for p in proposals}
    threshold = settings.get('DUPLICATE_SIMILARITY')
    total = max(1, len(analysis['topics']))
    for i, t in enumerate(analysis['topics']):
        step(f"writing the topic '{t['title']}'", 30 + int(60 * i / total))
        ttype = t['topic_type']
        if ttype not in known_t:                                                       # unknown type: created as pending and proposed to the manager
            if ('topic_type', ttype) not in seen_p:
                proposals.append({'kind': 'topic_type', 'name': ttype, 'description': '', 'reason': f"New type encountered while processing '{title}'"})
                seen_p.add(('topic_type', ttype))
            known_t.add(ttype)
        fallback = None if ttype in approved_t else (t['fallback'] if t['fallback'] in approved_t else 'Topic')
        stored_type = ttype if ttype in approved_t else fallback                       # a pending type is used only once it is approved
        target = target_of(cid, t)
        if not target and not t['claims'] and t.get('outdated'):                        # all it says was replaced by newer documents: no page to write
            continue
        # --- the review gate: a contradiction of the existing page, or a new topic that is probably an existing one
        # The facts the analyzer says this source states differently are weighed by the documents' dates: the newer document's fact is
        # current and the older one is superseded; the same date goes to the writer, which holds the page (flag_conflict) when it cannot settle it.
        conflict, suspect, suspect_n, replaced, outdated = None, None, None, [], []
        if target:
            with conn() as c:
                replaced, outdated, unsettled = weigh_replacements(c, target['id'], sid, t['claims'], doc_date)
            replaced += [{'n': None, 'text': x} for x in t.get('replaced_texts') or []]
            if outdated:                                                               # a newer document already says otherwise: kept as history only
                t = {**t, 'claims': [cl for cl in t['claims'] if not any(cl is o for o, _ in outdated)]}
            if unsettled:
                suspect, suspect_n = {'text': ' / '.join(u['text'] for u in unsettled), 'reason': 'this source states it differently, and the documents carry the same date'}, unsettled[0]['n']
        else:
            dup, sim = nearest(cid, t['title'], t['aliases'], t['summary'])
            if t.get('already'):                                                       # most of what it says is already on another topic
                a = t['already']
                conflict = {'kind': 'duplicate_topic', 'n': None, 'dup': a['topic_id'], 'text': f"\"{a['title']}\" already states {a['facts']} of the {a['of']} facts of the new topic \"{t['title']}\" — likely the same subject."}
            elif dup and sim >= threshold:
                conflict = {'kind': 'duplicate_topic', 'n': None, 'dup': dup['id'], 'text': f"New topic \"{t['title']}\" is {sim:.0%} similar to existing topic \"{dup['title']}\" — likely the same subject."}
        outdated += [(cl, None) for cl in t.get('outdated') or []]
        if not suspect and t.get('unsettled'):
            suspect = {'text': ' / '.join(f"{u['sentence']} (on the page \"{u['title']}\")" for u in t['unsettled']), 'reason': 'another page of the knowledge base states it differently, from a document with the same date'}
        held = conflict is not None
        with conn() as c:
            if target:
                tid, slug = target['id'], target['slug']
                existing_md = current_markdown(tid)                                     # an existing page is always extended, never overwritten
                base = _published_version(c, tid)
                is_new = False
            else:
                slug = _unique_slug(c, cid, t['slug'])
                tid = c.execute('INSERT INTO library.topic (collection_id,slug,title,topic_type,summary,status) VALUES (%s,%s,%s,%s,%s,%s) RETURNING id',
                                (cid, slug, t['title'], stored_type, t['summary'], 'draft' if held else 'active')).fetchone()['id']
                existing_md, is_new, base = '', True, None
            for a in [t['title']] + t['aliases']:
                c.execute('INSERT INTO library.topic_alias (collection_id,topic_id,alias) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING', (cid, tid, a))
            old_claims = earlier_statements(c, cid, tid, sid, wiki_version, existing_md) if existing_md else []
            keep = kept_claims(c, tid, sid) if existing_md else []                     # what other sources support must still be on the page
        gone_ns = {r['n'] for r in replaced}
        keep = [x for x in keep if x['n'] not in gone_ns]                              # ...except what a newer document replaced
        flags = []
        known = {norm(x['text']) for x in keep}
        keep += [{'n': None, 'text': cl['text'], 'quote': cl['quote']} for cl in t['claims'] if norm(cl['text']) not in known]
        md, lost, bad = write_checked(cid, sid, {**t, 'slug': slug, 'topic_type': stored_type}, markdown, existing_md, keep,
                                 old_claims=old_claims or None, flags=flags, suspect=suspect, corrected=t.get('corrected') or (),
                                 replaced=[r['text'] for r in replaced] or None, outdated=[o['text'] for o, _ in outdated] or None)
        if flags:                                                                      # the writer found a disagreement the dates do not settle: a person decides
            text = flag_text(flags)
            conflict = {**conflict, 'text': f"{conflict['text']} {text}"} if conflict else {'kind': 'contradiction', 'n': suspect_n, 'dup': None, 'text': text}
        if not conflict and t.get('doubts'):                                           # it may replace a fact the comparison was not sure about: a person decides
            conflict = {'kind': 'contradiction', 'n': None, 'dup': None, 'text': newer_text(t['doubts'], doc_date)}
        if lost:                                                                       # the page would lose verified facts: a person decides
            conflict = {**conflict, 'text': f"{conflict['text']} {missing_text(lost)}"} if conflict else {'kind': 'missing_facts', 'n': None, 'dup': None, 'text': missing_text(lost)}
        if bad:                                                                        # the page states numbers no document holds: a person decides
            conflict = {**conflict, 'text': f"{conflict['text']} {unsupported_text(bad)}"} if conflict else {'kind': 'unsupported_numbers', 'n': None, 'dup': None, 'text': unsupported_text(bad)}
        if conflict and not held:
            if is_new:
                with conn() as c:
                    c.execute("UPDATE library.topic SET status='draft' WHERE id=%s", (tid,))
            held = True
        reason = f"{'Created' if is_new else 'Updated'} from source {sid}" + (f" ({t['action']})" if not is_new else '')
        ver = store_version(cid, tid, md, reason, 'held' if held else 'published')
        with conn() as c:
            if not held:                                                               # a held change's source and summary count once a person approves it
                if not is_new:
                    c.execute("UPDATE library.topic SET updated_at=now(), summary=CASE WHEN %s<>'' THEN %s ELSE summary END WHERE id=%s", (t['summary'], t['summary'], tid))
                c.execute('INSERT INTO library.topic_source (collection_id,topic_id,source_id,wiki_version) VALUES (%s,%s,%s,%s) ON CONFLICT (topic_id, source_id) DO UPDATE SET wiki_version=EXCLUDED.wiki_version',
                          (cid, tid, sid, wiki_version))
                supersede_from_source(c, tid, sid)
            insert_claims(c, cid, tid, sid, wiki_version, t['claims'], 'pending' if held else 'active')
            if outdated:
                insert_claims(c, cid, tid, sid, wiki_version, [o for o, _ in outdated], 'superseded')
            if not held:
                apply_replacements(c, tid)
            if held:
                c.execute('INSERT INTO library.topic_conflict (collection_id,topic_id,version,base_version,kind,description,contradicts_n,duplicate_of,source_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                          (cid, tid, ver, base, conflict['kind'], conflict['text'][:1000], conflict['n'], conflict['dup'], sid))
        if not held:
            index.embed_topic(cid, tid)                                                 # identity rebuilt with the claims (held drafts do not move it)
        by_title[t['title'].lower()] = tid
        by_title[slug] = tid
        new_topics.add(str(tid))
        if held:
            held_titles.add(t['title'].lower())
        (held_list if held else created if is_new else updated).append(slug)
        if not held:
            touched.append(str(tid))
    corrected, waiting = correct_elsewhere(cid, sid, wiki_version, analysis.get('corrections') or {}, doc_date)
    new_topics |= set(analysis.get('corrections') or {})                               # (not a topic this source dropped)
    with conn() as c:                                                                  # nor one it only corrected before, and still agrees with
        new_topics |= {tid for tid in prev_topics & analysis.get('stated_on', set()) if not c.execute(
            "SELECT 1 FROM library.claim cl JOIN library.claim_source cs ON cs.claim_id=cl.id AND cs.source_id=%s WHERE cl.topic_id=%s AND cl.status='active' AND cl.replaces IS NULL LIMIT 1", (sid, tid)).fetchone()}
    updated, held_list = updated + corrected, held_list + waiting
    with conn() as c:                                                                  # links, once every topic of this run exists
        for t in analysis['topics']:
            src = by_title.get(t['title'].lower()) or by_title.get(t['slug'])
            for l in t['links']:
                rel = l['relation']
                if rel not in approved_r:                                              # pending/new relation types stay related_to until approved
                    if rel not in known_r and ('relation_type', rel) not in seen_p:
                        proposals.append({'kind': 'relation_type', 'name': rel, 'description': '', 'reason': l['context'] or f"New relation type encountered while processing '{title}'"})
                        seen_p.add(('relation_type', rel))
                    known_r.add(rel)
                    rel = 'related_to'
                dst = by_title.get(l['target'].lower()) or (find(cid, slugify(l['target'])) or find(cid, l['target']) or {}).get('id')
                if src and dst and src != dst:
                    c.execute('INSERT INTO library.topic_link (collection_id,from_topic,to_topic,relation,context) VALUES (%s,%s,%s,%s,%s) ON CONFLICT (from_topic,to_topic,relation) DO UPDATE SET context=EXCLUDED.context, embedding=NULL',
                              (cid, src, dst, rel, l['context']))
        for p in proposals:
            c.execute('INSERT INTO library.vocab_proposal (collection_id,kind,name,description,reason,source_id) VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING', (cid, p['kind'], p['name'], p['description'], p['reason'], sid))
            c.execute(f"INSERT INTO library.{p['kind']} (collection_id,name,description,status) VALUES (%s,%s,%s,'pending') ON CONFLICT DO NOTHING", (cid, p['name'], p['description']))
        links = c.execute('SELECT from_topic, to_topic, relation FROM library.topic_link WHERE collection_id=%s AND embedding IS NULL', (cid,)).fetchall()
    for l in links:
        index.embed_link(l['from_topic'], l['to_topic'], l['relation'])
    # --- topics this source used to feed but no longer mentions: supersede its claims there and rewrite surgically now
    revised = []
    for tid in prev_topics - new_topics:
        with conn() as c:
            old = supersede_from_source(c, tid, sid)
            c.execute('DELETE FROM library.topic_source WHERE topic_id=%s AND source_id=%s', (tid, sid))
            left = c.execute('SELECT count(*) AS n FROM library.topic_source WHERE topic_id=%s', (tid,)).fetchone()['n']
            if not left:                                                               # nothing supports it any more: archived (kept, not deleted)
                c.execute("UPDATE library.topic SET status='archived', needs_revision=false, updated_at=now() WHERE id=%s AND status='active'", (tid,))
                continue
        if old:
            flags = []
            try:
                out = surgical_rewrite(cid, current_markdown(tid), [dict(x) for x in old], sid, flags=flags)
            except Exception:
                out = None
            with conn() as c:
                lost = unstated(out, kept_claims(c, tid, sid), cid) if out else []
                base = _published_version(c, tid)
            if out and (flags or lost):
                hold(cid, tid, out, f'Revised after source {sid} dropped this topic', flags, base, lost=lost)
            elif out:
                store_version(cid, tid, out, f'Revised after source {sid} dropped this topic')
                revised.append(str(tid))
            else:
                with conn() as c:
                    c.execute('UPDATE library.topic SET needs_revision=true WHERE id=%s', (tid,))
            index.embed_topic(cid, tid)
    embed_missing(cid)
    queue_revisions(cid, user)
    link_to_model(cid, analysis['topics'], by_title, held_titles)
    return {'created': created, 'updated': updated, 'held': held_list, 'proposals': len(proposals), 'revised': revised, 'corrected': corrected}


# ---------------------------------------------------------------- deciding on held changes
def _claims_of_source(c, tid, sid, status):
    return c.execute("SELECT cl.id, cl.n FROM library.claim cl WHERE cl.topic_id=%s AND cl.status=%s AND EXISTS (SELECT 1 FROM library.claim_source s WHERE s.claim_id=cl.id AND s.source_id=%s)", (tid, status, sid)).fetchall()


def conflict_detail(cid, conflict_id):
    with conn() as c:
        k = c.execute('SELECT * FROM library.topic_conflict WHERE id=%s AND collection_id=%s', (conflict_id, cid)).fetchone()
    return k


class WriterFailed(RuntimeError):
    """The AI model could not write a page that has to be written (an approved change): nothing was changed."""


class WriterUnavailable(RuntimeError):
    """A page has to be written but no AI model may be used for this collection."""


def _approval_plan(c, k):
    """-> (current published version, whether the held page has to be written again on top of it). It has when the published page moved on since the
    change was held (another update or a revision was published meanwhile), or when the change contradicts a statement the page makes."""
    current = _published_version(c, k['topic_id'])
    stale = (current or None) != (k['base_version'] or None)
    return current, bool(current) and (stale or k['contradicts_n'] is not None)


def approval_needs_writer(cid, conflict_id):
    k = conflict_detail(cid, conflict_id)
    if not k or k['status'] != 'open':
        return False
    with conn() as c:
        return _approval_plan(c, k)[1]


def approval_job(cid, conflict_id):
    """The latest background approval of this held change, if any: {'status', 'error', 'progress'}."""
    with conn() as c:
        return c.execute("SELECT status, error, progress, created_by FROM library.job WHERE kind='topic.approve' AND collection_id=%s AND payload->>'conflict_id'=%s ORDER BY id DESC LIMIT 1",
                         (cid, str(conflict_id))).fetchone()


def queue_approval(cid, conflict_id, user):
    """Approve in the background (the page is written again by the AI model). -> False when an approval of this change is already waiting or running."""
    with conn() as c:
        if c.execute("SELECT 1 FROM library.job WHERE kind IN ('topic.approve','topic.rewrite') AND collection_id=%s AND payload->>'conflict_id'=%s AND status IN ('queued','running')",
                     (cid, str(conflict_id))).fetchone():
            return False
        c.execute("INSERT INTO library.job (kind,collection_id,payload,created_by,max_attempts) VALUES ('topic.approve',%s,%s,%s,1)", (cid, J({'conflict_id': conflict_id}), user))
    return True


def approve(cid, conflict_id, user):
    """Publish the held change: its claims become active (the source's earlier claims on the topic are superseded), a contradicted claim is superseded.
    If the published page moved on since the change was held, or a claim was contradicted, the page is first written again by the AI model on top of
    the current page and published as a new version (the held version stays as the record of what was reviewed); otherwise the held version itself
    is published. The page is written before anything changes, and everything changes in one transaction, so a failed writer leaves the change open
    and the topic as it was. -> the published version."""
    k = conflict_detail(cid, conflict_id)
    if not k or k['status'] != 'open':
        raise LookupError('no such open conflict')
    tid, sid = k['topic_id'], k['source_id']
    with conn() as c:
        held = c.execute('SELECT markdown FROM library.topic_version WHERE topic_id=%s AND version=%s', (tid, k['version'])).fetchone()
        pending = c.execute("SELECT cl.id, cl.n, cl.text, cl.kind, cs.quote FROM library.claim cl JOIN library.claim_source cs ON cs.claim_id=cl.id AND cs.source_id=%s WHERE cl.topic_id=%s AND cl.status='pending'",
                            (sid, tid)).fetchall() if sid else []
        current, rewrite = _approval_plan(c, k)
        row = c.execute('SELECT title, topic_type, summary, slug FROM library.topic WHERE id=%s', (tid,)).fetchone()
        # a change held because it no longer states some facts: approving it withdraws them (the review listed them)
        gone = {x["n"] for x in unstated(held["markdown"], kept_claims(c, tid, sid), cid)} if k['kind'] == 'missing_facts' else set()
    markdown = held['markdown']
    if rewrite:                                                                        # the held page was written beside a page that has since changed
        if not (llm.available() and S.trusted(cid).allow_ai):
            raise WriterUnavailable('the page has to be written again with the AI model, and no AI model may be used for this collection')
        _, wiki_md = index.approved_wiki(cid, sid) if sid else (None, None)
        cand = {**row, 'claims': [{'text': p['text'], 'kind': p['kind'], 'quote': p['quote']} for p in pending], 'aliases': [], 'links': []}
        with conn() as c:
            keep = [x for x in kept_claims(c, tid, sid) if x['n'] != k['contradicts_n'] and x['n'] not in gone]   # a contradicted or withdrawn one may go
        keep += [{'n': p['n'], 'text': p['text'], 'quote': p['quote']} for p in pending]
        # what a person approved stands: the numbers of the held version count as evidence when the page is written again on top of a newer one
        markdown, lost, bad = write_checked(cid, sid, cand, wiki_md or markdown, current_markdown(tid), keep, evidence=[held['markdown']], strict=True)
        if lost:
            raise WriterFailed(f'the page written again leaves out verified facts, so nothing was published: {missing_text(lost)}'[:600])
        if bad:
            raise WriterFailed(f'the page written again states numbers no document contains, so nothing was published: {", ".join(bad)}'[:600])
    reason = f"Held change (version {k['version']}) approved by {user}, applied on top of version {current}" if rewrite else None
    return _publish(cid, k, user, pending, gone, markdown if rewrite else None, reason, 'approved')


def _publish(cid, k, user, pending, gone, markdown, reason, decision):
    """Publish a held change in one transaction: the source's pending claims become active (its earlier ones on the topic are superseded), a
    contradicted claim and the facts in `gone` are superseded, the source counts for the topic. `markdown`: a page written again, published as a new
    version with `reason`; None publishes the held version itself. The conflict is closed as `decision` by `user`. -> the published version."""
    conflict_id, tid, sid = k['id'], k['topic_id'], k['source_id']
    with conn() as c:
        if c.execute('SELECT status FROM library.topic_conflict WHERE id=%s FOR UPDATE', (conflict_id,)).fetchone()['status'] != 'open':
            raise LookupError('no such open conflict')                                 # decided by someone else while the page was written
        if sid:                                                                         # the source's earlier claims its held version no longer states
            cur = c.execute('SELECT max(cs.wiki_version) AS v FROM library.claim_source cs JOIN library.claim cl ON cl.id=cs.claim_id WHERE cl.topic_id=%s AND cs.source_id=%s',
                            (tid, sid)).fetchone()['v']
            old = c.execute("SELECT cl.id, EXISTS (SELECT 1 FROM library.claim_source o WHERE o.claim_id=cl.id AND o.source_id IS DISTINCT FROM %s) AS shared FROM library.claim cl "
                            "WHERE cl.topic_id=%s AND cl.status='active' AND NOT (cl.id = ANY(%s)) AND EXISTS (SELECT 1 FROM library.claim_source cs WHERE cs.claim_id=cl.id AND cs.source_id=%s) "
                            "AND NOT EXISTS (SELECT 1 FROM library.claim_source cs WHERE cs.claim_id=cl.id AND cs.source_id=%s AND cs.wiki_version IS NOT DISTINCT FROM %s)",
                            (sid, tid, [p['id'] for p in pending], sid, sid, cur)).fetchall()
            c.execute("UPDATE library.claim SET status='superseded', superseded_at=now() WHERE id = ANY(%s)", ([r['id'] for r in old if not r['shared']],))
            c.execute('DELETE FROM library.claim_source WHERE source_id=%s AND claim_id = ANY(%s)', (sid, [r['id'] for r in old if r['shared']]))   # another source still states it
        c.execute("UPDATE library.claim SET status='active' WHERE id = ANY(%s)", ([p['id'] for p in pending],))
        apply_replacements(c, tid)
        if k['contradicts_n'] is not None:
            c.execute("UPDATE library.claim SET status='superseded', superseded_at=now() WHERE topic_id=%s AND n=%s", (tid, k['contradicts_n']))
        if gone:
            c.execute("UPDATE library.claim SET status='superseded', superseded_at=now() WHERE topic_id=%s AND status='active' AND n = ANY(%s)", (tid, sorted(gone)))
        if sid:                                                                         # the source now counts for this topic
            c.execute('INSERT INTO library.topic_source (collection_id,topic_id,source_id,wiki_version) SELECT %s,%s,%s,max(version) FROM library.wiki_version WHERE source_id=%s '
                      'ON CONFLICT (topic_id, source_id) DO UPDATE SET wiki_version=EXCLUDED.wiki_version', (cid, tid, sid, sid))
        if markdown is not None:
            ver = _version(c, tid)
            c.execute("INSERT INTO library.topic_version (collection_id,topic_id,version,markdown,update_reason,status) VALUES (%s,%s,%s,%s,%s,'published')",
                      (cid, tid, ver, markdown, reason))
        else:
            ver = k['version']
            c.execute("UPDATE library.topic_version SET status='published' WHERE topic_id=%s AND version=%s", (tid, ver))
        c.execute("UPDATE library.topic SET status='active', needs_revision=false, updated_at=now() WHERE id=%s", (tid,))
        c.execute("UPDATE library.topic_conflict SET status=%s, decided_by=%s, decided_at=now() WHERE id=%s", (decision, user, conflict_id))
    if markdown is not None:                                                           # a held version was indexed when it was stored
        index.index_topic(cid, tid, ver, markdown)
    index.embed_topic(cid, tid)
    embed_missing(cid)
    return ver


REWRITABLE = ('missing_facts', 'unsupported_numbers')


def rewrite(cid, conflict_id, user):
    """Write a held page again from scratch, as the pipeline would have: on top of the page readers see now (when the topic exists, whatever sources
    built it), with the held source's claims, and every fact that another source supports named as a fact it must state. A page that passes both
    checks is published at once and the change closes as 'rewritten'; one that still fails replaces the held version, so the review shows the new
    attempt and what it still lacks. Only for changes held by the checks (REWRITABLE) that came from a source: a contradiction or a duplicate is a
    person's call. -> ('rewritten', the published version) or ('held', the new held version)."""
    k = conflict_detail(cid, conflict_id)
    if not k or k['status'] != 'open' or k['kind'] not in REWRITABLE or not k['source_id']:
        raise LookupError('no such open change to write again')
    if not (llm.available() and S.trusted(cid).allow_ai):
        raise WriterUnavailable('writing the page again needs the AI model, and no AI model may be used for this collection')
    tid, sid = k['topic_id'], k['source_id']
    wiki_version, wiki_md = index.approved_wiki(cid, sid)
    if not wiki_md:
        raise WriterFailed('the source of this change no longer has an approved page to write from')
    with conn() as c:
        pending = c.execute("SELECT cl.id, cl.n, cl.text, cl.kind, cs.quote FROM library.claim cl JOIN library.claim_source cs ON cs.claim_id=cl.id AND cs.source_id=%s WHERE cl.topic_id=%s AND cl.status='pending'",
                            (sid, tid)).fetchall()
        row = c.execute('SELECT title, topic_type, summary, slug FROM library.topic WHERE id=%s', (tid,)).fetchone()
        current = _published_version(c, tid)
        keep = kept_claims(c, tid, sid)                                                # what the other sources support stays, all of it
        old_claims = earlier_statements(c, cid, tid, sid, wiki_version, current_markdown(tid)) if current else []
        replaced = [r['text'] for r in c.execute("SELECT cl.text FROM library.claim cl WHERE cl.topic_id=%s AND cl.status='active' AND EXISTS (SELECT 1 FROM library.claim r "
                                                 "WHERE r.replaces=cl.id AND r.status='pending' AND r.topic_id=%s)", (tid, tid)).fetchall()]
    keep += [{'n': p['n'], 'text': p['text'], 'quote': p['quote']} for p in pending]
    cand = {**row, 'claims': [{'text': p['text'], 'kind': p['kind'], 'quote': p['quote']} for p in pending], 'aliases': [], 'links': []}
    existing = current_markdown(tid)
    markdown, lost, bad = write_checked(cid, sid, cand, wiki_md, existing, keep, strict=True, old_claims=old_claims or None, replaced=replaced or None)
    if not lost and not bad:
        return 'rewritten', _publish(cid, k, user, pending, set(), markdown, f"Held change (version {k['version']}) written again at {user}'s request" +
                                     (f", on top of version {current}" if current else ''), 'rewritten')
    text = ' '.join(x for x in (missing_text(lost) if lost else '', unsupported_text(bad) if bad else '') if x)
    ver = store_version(cid, tid, markdown, f"Held change (version {k['version']}) written again at {user}'s request", 'held')
    with conn() as c:
        if c.execute('SELECT status FROM library.topic_conflict WHERE id=%s FOR UPDATE', (conflict_id,)).fetchone()['status'] != 'open':
            c.execute("UPDATE library.topic_version SET status='rejected' WHERE topic_id=%s AND version=%s", (tid, ver))
            raise LookupError('no such open conflict')                                 # decided by someone else while the page was written
        c.execute("UPDATE library.topic_version SET status='rejected' WHERE topic_id=%s AND version=%s", (tid, k['version']))
        c.execute('UPDATE library.topic_conflict SET version=%s, base_version=%s, kind=%s, description=%s WHERE id=%s',
                  (ver, current, 'missing_facts' if lost else 'unsupported_numbers', text[:1000], conflict_id))
    return 'held', ver


def rewrite_job(cid, conflict_id):
    """The latest background rewrite of this held change, if any: {'status', 'error', 'progress', 'created_by'}."""
    with conn() as c:
        return c.execute("SELECT status, error, progress, created_by FROM library.job WHERE kind='topic.rewrite' AND collection_id=%s AND payload->>'conflict_id'=%s ORDER BY id DESC LIMIT 1",
                         (cid, str(conflict_id))).fetchone()


def queue_rewrite(cid, conflict_id, user):
    """Write a held page again in the background. -> False when this change is already being written or approved."""
    with conn() as c:
        if c.execute("SELECT 1 FROM library.job WHERE kind IN ('topic.approve','topic.rewrite') AND collection_id=%s AND payload->>'conflict_id'=%s AND status IN ('queued','running')",
                     (cid, str(conflict_id))).fetchone():
            return False
        c.execute("INSERT INTO library.job (kind,collection_id,payload,created_by,max_attempts) VALUES ('topic.rewrite',%s,%s,%s,1)", (cid, J({'conflict_id': conflict_id}), user))
    return True


def reject(cid, conflict_id, user):
    """Discard the held change: its version and claims are rejected; a new topic that never had a published page disappears."""
    k = conflict_detail(cid, conflict_id)
    if not k or k['status'] != 'open':
        raise LookupError('no such open conflict')
    with conn() as c:
        tid = k['topic_id']
        c.execute("UPDATE library.topic_version SET status='rejected' WHERE topic_id=%s AND version=%s", (tid, k['version']))
        if k['source_id']:
            c.execute("UPDATE library.claim SET status='rejected' WHERE id = ANY(%s)", ([m['id'] for m in _claims_of_source(c, tid, k['source_id'], 'pending')],))
        if not _published_version(c, tid):
            c.execute('DELETE FROM library.topic WHERE id=%s', (tid,))                  # (its conflict goes with it)
        else:
            c.execute("UPDATE library.topic_conflict SET status='rejected', decided_by=%s, decided_at=now() WHERE id=%s", (user, conflict_id))


def merge(cid, from_id, into_id, user, reason='merged'):
    """Fold a topic into another: its statements (renumbered), aliases, links and sources move over, its address redirects, and the target's page is written again."""
    if str(from_id) == str(into_id):
        raise ValueError('a topic cannot be merged into itself')
    with conn() as c:
        src = c.execute('SELECT * FROM library.topic WHERE id=%s AND collection_id=%s', (from_id, cid)).fetchone()
        dst = c.execute('SELECT * FROM library.topic WHERE id=%s AND collection_id=%s', (into_id, cid)).fetchone()
        if not src or not dst:
            raise LookupError('no such topic')
        known = {norm(r['text']): r['id'] for r in c.execute("SELECT id, text FROM library.claim WHERE topic_id=%s AND status IN ('active','pending')", (into_id,)).fetchall()}
        n = c.execute('SELECT coalesce(max(n),0) AS n FROM library.claim WHERE topic_id=%s', (into_id,)).fetchone()['n']
        for cl in c.execute("SELECT id, text, status FROM library.claim WHERE topic_id=%s AND status IN ('active','pending') ORDER BY n", (from_id,)).fetchall():
            if norm(cl['text']) in known:                                              # the target already states it: its evidence is added to that statement
                c.execute('UPDATE library.claim_source SET claim_id=%s WHERE claim_id=%s', (known[norm(cl['text'])], cl['id']))
            else:
                n += 1
                c.execute("UPDATE library.claim SET topic_id=%s, n=%s, status='active' WHERE id=%s", (into_id, n, cl['id']))
        aliases = [src['title']] + [r['alias'] for r in c.execute('SELECT alias FROM library.topic_alias WHERE topic_id=%s', (from_id,)).fetchall()]
        c.execute('DELETE FROM library.topic_alias WHERE topic_id=%s', (from_id,))
        for a in aliases:
            c.execute('INSERT INTO library.topic_alias (collection_id,topic_id,alias) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING', (cid, into_id, a))
        c.execute('INSERT INTO library.topic_source (collection_id,topic_id,source_id) SELECT collection_id, %s, source_id FROM library.topic_source WHERE topic_id=%s ON CONFLICT DO NOTHING', (into_id, from_id))
        c.execute('INSERT INTO library.topic_link (collection_id,from_topic,to_topic,relation,context) SELECT collection_id, %s, to_topic, relation, context FROM library.topic_link WHERE from_topic=%s AND to_topic<>%s ON CONFLICT DO NOTHING', (into_id, from_id, into_id))
        c.execute('INSERT INTO library.topic_link (collection_id,from_topic,to_topic,relation,context) SELECT collection_id, from_topic, %s, relation, context FROM library.topic_link WHERE to_topic=%s AND from_topic<>%s ON CONFLICT DO NOTHING', (into_id, from_id, into_id))
        c.execute('UPDATE library.topic_redirect SET to_topic=%s WHERE to_topic=%s', (into_id, from_id))
        c.execute('INSERT INTO library.topic_redirect (collection_id,from_slug,to_topic,reason) VALUES (%s,%s,%s,%s) ON CONFLICT (collection_id, from_slug) DO UPDATE SET to_topic=EXCLUDED.to_topic', (cid, src['slug'], into_id, reason))
        merged_md = current_markdown(from_id)
        c.execute('DELETE FROM library.topic WHERE id=%s', (from_id,))                  # versions, links and open conflicts of the merged topic go with it
        old_md = current_markdown(into_id)
    # the merged topic's page is the evidence for amending the target
    with conn() as c:
        keep = kept_claims(c, into_id)
    md, _, _ = write_checked(cid, None, {**dst, 'claims': [], 'aliases': [], 'links': []}, merged_md or src['summary'], old_md, keep)
    store_version(cid, into_id, md, f"merged with '{src['title']}' by {user}")
    with conn() as c:
        c.execute("UPDATE library.topic SET status='active', updated_at=now() WHERE id=%s", (into_id,))
    index.embed_topic(cid, into_id)
    embed_missing(cid)
    return dst['slug']


# ---------------------------------------------------------------- revising pages after a source is gone
def missing_citations(c, cid, markdown):
    """Source ids the page cites that are not (any more) in the collection."""
    cited = sorted(set(CITATION.findall(markdown or '')))
    if not cited:
        return []
    alive = {str(r['id']) for r in c.execute('SELECT id FROM library.source WHERE collection_id=%s AND id::text = ANY(%s)', (cid, cited)).fetchall()}
    return [s for s in cited if s not in alive]


def revise(cid, tid):
    """The lint pass: claims superseded since the page was last published are audited by a surgical rewrite against the remaining sources. A page
    that still cites sources which no longer exist is revised too, with every withdrawn claim that has no remaining source (an earlier rewrite may
    have carried such a passage over). A topic with no source left is archived."""
    with conn() as c:
        t = c.execute('SELECT * FROM library.topic WHERE id=%s AND collection_id=%s', (tid, cid)).fetchone()
        if not t or t['status'] != 'active':
            return 'skipped'
        if not c.execute('SELECT 1 FROM library.topic_source WHERE topic_id=%s', (tid,)).fetchone():
            c.execute("UPDATE library.topic SET status='archived', needs_revision=false, updated_at=now() WHERE id=%s", (tid,))
            return 'archived'
        missing = missing_citations(c, cid, current_markdown(tid))
        since = c.execute("SELECT max(created_at) AS at FROM library.topic_version WHERE topic_id=%s AND status='published'", (tid,)).fetchone()['at']
        orphan = ("NOT EXISTS (SELECT 1 FROM library.claim_source o JOIN library.source s ON s.id=o.source_id WHERE o.claim_id=cl.id)" if missing else 'false')
        gone = c.execute("SELECT cl.n, cl.text, (SELECT cs.quote FROM library.claim_source cs WHERE cs.claim_id=cl.id ORDER BY cs.id DESC LIMIT 1) AS quote FROM library.claim cl "
                         f"WHERE cl.topic_id=%s AND cl.status='superseded' AND (%s::timestamptz IS NULL OR cl.superseded_at > %s OR {orphan}) "
                         "ORDER BY cl.superseded_at DESC, cl.n LIMIT 60", (tid, since, since)).fetchall()
        if not gone and not missing:
            c.execute('UPDATE library.topic SET needs_revision=false WHERE id=%s', (tid,))
            return 'unchanged'
    flags = []
    new = surgical_rewrite(cid, current_markdown(tid), sorted((dict(g) for g in gone), key=lambda g: g['n']), missing_sources=missing, flags=flags)
    if not new:
        raise RuntimeError('the topic has no published page to revise')
    if flags:                                                                          # a disagreement the dates do not settle: a person decides
        with conn() as c:
            base = _published_version(c, tid)
        hold(cid, tid, new, 'Lint pass: revised after a contributing source was removed or replaced', flags, base)
        return 'held'
    store_version(cid, tid, new, 'Lint pass: revised after a contributing source was removed or replaced')
    index.embed_topic(cid, tid)
    return 'revised'


def withdraw_source(cid, sid):
    """A source is being deleted: its claims are superseded everywhere (kept, with their quotes, for the lint pass) and the topics that relied on it
    are flagged for a surgical rewrite. Topics left with no source are archived by the lint pass."""
    with conn() as c:
        # a claim another source still supports stays active (one claim is shared between the sources that state it)
        ids = [r['claim_id'] for r in c.execute('SELECT DISTINCT cs.claim_id FROM library.claim_source cs WHERE cs.collection_id=%s AND cs.source_id=%s AND NOT EXISTS '
                                                '(SELECT 1 FROM library.claim_source o WHERE o.claim_id=cs.claim_id AND o.source_id IS NOT NULL AND o.source_id<>%s)', (cid, sid, sid)).fetchall()]
        if ids:
            c.execute("UPDATE library.claim SET status='superseded', superseded_at=now() WHERE id = ANY(%s) AND status IN ('active','pending')", (ids,))
        c.execute('UPDATE library.topic SET needs_revision=true WHERE collection_id=%s AND id IN (SELECT topic_id FROM library.topic_source WHERE source_id=%s)', (cid, sid))
    return len(ids)


def queue_revisions(cid, user=None):
    from . import jobs
    with conn() as c:
        ids = [r['id'] for r in c.execute("SELECT id FROM library.topic WHERE collection_id=%s AND needs_revision AND status='active'", (cid,)).fetchall()]
        for tid in ids:
            if not c.execute("SELECT 1 FROM library.job WHERE kind='topic.revise' AND collection_id=%s AND payload->>'topic_id'=%s AND status IN ('queued','running')", (cid, str(tid))).fetchone():
                c.execute("INSERT INTO library.job (kind,collection_id,payload,created_by) VALUES ('topic.revise',%s,%s,%s)", (cid, J({'topic_id': str(tid)}), user))
    return len(ids)


def queue(cid, sid, user=None):
    """Ask for the topic wiki to be updated from a source, unless that is already waiting."""
    from . import jobs
    with conn() as c:
        if c.execute("SELECT 1 FROM library.job WHERE kind='source.topics' AND source_id=%s AND status IN ('queued','running')", (sid,)).fetchone():
            return None
    return jobs.enqueue('source.topics', cid, sid, user=user)


def embed_missing(cid=None, limit=500):
    """Compute the vectors that are missing (new ones, or after the embedding size changed): active claims, topic identities,
    then wiki chunks, topic chunks and links. Returns how many."""
    if not embeddings.available():
        return 0
    cast = vectors.spec(config.EMBEDDING_DIM)['cast']
    done = 0
    with conn() as c:
        claims = c.execute("SELECT cl.id, cl.text FROM library.claim cl JOIN library.topic t ON t.id=cl.topic_id WHERE cl.embedding IS NULL AND cl.status='active' AND t.status='active' AND (%s::uuid IS NULL OR cl.collection_id=%s) ORDER BY cl.id LIMIT %s", (cid, cid, limit)).fetchall()
        tops = c.execute("SELECT id, collection_id FROM library.topic WHERE embedding IS NULL AND status='active' AND (%s::uuid IS NULL OR collection_id=%s) ORDER BY id LIMIT %s", (cid, cid, limit)).fetchall()
    try:
        for i in range(0, len(claims), 16):
            batch = claims[i:i + 16]
            vecs = embeddings.embed([b['text'] for b in batch])
            with conn() as c:
                for b, v in zip(batch, vecs):
                    c.execute(f'UPDATE library.claim SET embedding=%s::{cast} WHERE id=%s', (embeddings.vec_literal(v), b['id']))
            done += len(batch)
    except RuntimeError:
        return done
    for t in tops:
        index.embed_topic(t['collection_id'], t['id'])
        done += 1
    return done + index.backfill(limit)


def link_to_model(cid, topics_, by_title, held_titles):
    """The analyzer saw the data model while it read the source: record the entities it says each topic is about. A topic still held for review gets its links when it is approved."""
    from . import bridge
    for t in topics_:
        tid = by_title.get(t['title'].lower())
        if not tid or t['title'].lower() in held_titles:
            continue
        for m in t.get('model_links') or []:
            try:
                conf = max(0.0, min(1.0, float(m.get('confidence', 0))))
                if m.get('relation') in bridge.RELATIONS:
                    bridge.set_link(cid, tid, 'entity', str(m.get('entity', '')), m['relation'], 'ai', 'confirmed' if conf >= bridge.AUTO_CONFIRM else 'suggested', 'ai', conf, str(m.get('reason') or ''))
            except (ValueError, TypeError):
                continue                                                              # an entity that is not in the model: dropped


def queue_model_links(cid, topic_ids, user=None):
    """Ask for the topics to be connected to model entities (a background job; skipped when there is no published model)."""
    from . import bridge, jobs
    if topic_ids and bridge._onto():
        jobs.enqueue('topic.link_model', cid, None, {'topic_ids': list(topic_ids)}, user)
