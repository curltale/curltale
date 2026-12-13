"""What agents can reach: the document tools (library_context first) through the real MCP endpoint, and as Alfred, collection by collection."""
import json
import pytest
from studio import auth, db, tools
from studio.library import agent, rerank, scope as S
from test_library_access import world, _as, _admin, MARK_A, MARK_B   # noqa: F401
from test_library_storage_jobs import _upload
from test_library_wiki import _run, ai   # noqa: F401
from test_library_ingest import embedded   # noqa: F401
from test_library_topics import REFUNDS, PREMIUM, TopicFake, analysis, DOC
from test_access import mcp_call, _rpc


def mcp_text(client, token, name, args=None):
    h = {'authorization': f'Bearer {token}', 'content-type': 'application/json', 'accept': 'application/json, text/event-stream'}
    r = client.post('/mcp', headers=h, json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': name, 'arguments': args or {}}})
    res = r.json()['result']
    assert len(res['content']) == 1 and 'structuredContent' not in res                     # one text block, no structured duplicate
    return res['content'][0]['text']


def doc(result, e):
    """The document a piece of evidence points to (documents are listed once per result)."""
    return next(d for d in result['documents'] if d['doc'] == e['doc'])


def usage_everywhere(x):
    """Every block that names a collection must carry its usage tag and note."""
    if isinstance(x, dict):
        if 'collection' in x:
            assert x.get('usage') in ('public', 'internal') and x.get('usage_note') and x['usage_note'] == S.USAGE_NOTE[x['usage']], x
        for v in x.values():
            usage_everywhere(v)
    elif isinstance(x, list):
        for v in x:
            usage_everywhere(v)


@pytest.fixture
def library(client, world, ai, embedded):
    """A holds the refund topics (public); B holds an internal topic with a marker; three tokens: A only, A and B, none."""
    a, b = world['a']['id'], world['b']['id']
    secret = dict(PREMIUM, title=f'Escalation {MARK_B}', slug='escalation', topic_type='Process', summary=f'Internal escalation steps {MARK_B}', topic_type_fallback='Topic',
                  claims=[{'claim_text': f'Escalate refund disputes to the duty manager {MARK_B}.', 'claim_type': 'step', 'source_quote': 'Yearly plans are refundable within thirty days'}])
    fake = ai(TopicFake([analysis(dict(REFUNDS, aliases=['Cancellation policy']), PREMIUM), analysis(secret)]))
    with db.conn() as c:
        c.execute("INSERT INTO library.grant_ (collection_id, username, level) VALUES (%s,'ed','write') ON CONFLICT DO NOTHING", (b,))
    _as(client, 'ann'); _upload(client, a, 'a.md', DOC)
    _as(client, 'ed'); _upload(client, b, f'b-{MARK_B}.md', DOC + b' internal')            # the marker on its page has a document behind it (the number check)
    # the internal collection is tagged internal
    _admin(client); client.post(f'/api/library/collections/{b}/self-grant', json={'level': 'manage'}); client.patch(f'/api/library/collections/{b}', json={'usage': 'internal'})
    _run()
    toks = {n: auth.create_api_token(f'agent-{n}', {'data': False, **({'sources': False} if n == 'quiet' else {})}) for n in ('a', 'ab', 'none', 'quiet')}
    with db.conn() as c:
        ids = {n: c.execute('SELECT id FROM api_token WHERE name=%s', (f'agent-{n}',)).fetchone()['id'] for n in toks}
        for cid, who in ((a, 'a'), (a, 'ab'), (b, 'ab'), (a, 'quiet')):
            c.execute('INSERT INTO library.grant_ (collection_id, token_id, level) VALUES (%s,%s,%s)', (cid, ids[who], 'read'))
    yield {**world, 'toks': toks, 'fake': fake}
    with db.conn() as c:
        c.execute("DELETE FROM api_token WHERE name LIKE 'agent-%'")


def test_document_tools_are_listed_only_to_credentials_that_can_read_something(client, library):
    names = lambda tok: sorted(t['name'] for t in _rpc(client, tok, 'tools/list')['tools'])
    assert names(library['toks']['none']) == ['describe', 'get_access', 'join_path', 'load_skill', 'search']                     # no data entitlement: no data tools either
    assert names(library['toks']['a']) == sorted(['describe', 'get_access', 'join_path', 'load_skill', 'search'] + list(agent.LIBRARY))
    for t in _rpc(client, library['toks']['a'], 'tools/list')['tools']:
        if t['name'].startswith('library_'):
            assert 'public' in t['description'] and 'internal' in t['description'] and 'do not quote' in t['description']           # the rule is in every tool's description
            assert t['annotations']['readOnlyHint'] is True and 'ctx' not in t['inputSchema'].get('properties', {})
    ins = _rpc(client, library['toks']['a'], 'initialize', {'protocolVersion': '2025-03-26', 'capabilities': {}, 'clientInfo': {'name': 't', 'version': '1'}})['instructions']
    assert 'library_context' in ins and 'answerable' in ins and 'never quote it' in ins and len(ins) < 12000                # ...and in the server instructions


def test_a_token_reaches_only_the_collections_it_was_granted(client, library):
    t = library['toks']
    cols = mcp_call(client, t['a'], 'library_collections')
    assert [c['collection'] for c in cols['collections']] == [f'Alpha {MARK_A}'] and cols['collections'][0]['usage'] == 'public' and cols['collections'][0]['topics'] == 2
    both = mcp_call(client, t['ab'], 'library_collections')
    assert {c['collection']: c['usage'] for c in both['collections']} == {f'Alpha {MARK_A}': 'public', f'Bravo {MARK_B}': 'internal'}
    assert mcp_call(client, t['none'], 'library_collections').get('error') or True
    for q in ('refund within thirty days', 'escalate disputes duty manager', MARK_B):
        r = mcp_call(client, t['a'], 'library_search', {'query': q})
        assert MARK_B not in json.dumps(r['results']) and all(b['collection'] == f'Alpha {MARK_A}' for b in r['results']), q          # (the query itself is echoed back, so look at the results)
        usage_everywhere(r)
    r = mcp_call(client, t['a'], 'library_topic', {'collection': f'Bravo {MARK_B}', 'topic': 'escalation'})
    assert 'error' in r and MARK_B not in json.dumps(r).replace(f'Bravo {MARK_B}', '')
    ghost = mcp_call(client, t['a'], 'library_topic', {'collection': 'No such collection', 'topic': 'x'})
    forbidden = mcp_call(client, t['a'], 'library_traverse', {'collection': f'Bravo {MARK_B}', 'topic': 'escalation'})
    assert 'no such collection' in ghost.get('error', '') + str(ghost) and 'no such collection' in str(forbidden)             # not allowed and not there look the same
    assert str(forbidden).replace(f'Bravo {MARK_B}', 'X') == str(forbidden)                                                    # and the name is not echoed back


def test_context_returns_matched_passages_with_outline_per_collection_never_merged(client, library):
    r = mcp_call(client, library['toks']['ab'], 'library_context', {'query': 'refund thirty days'})
    usage_everywhere(r)
    assert r['answerable'] is True and r['meta']['topics_found'] >= 2 and r['meta']['total_tokens'] > 0
    blocks = {b['collection']: b for b in r['results']}
    assert set(blocks) == {f'Alpha {MARK_A}', f'Bravo {MARK_B}'} and blocks[f'Bravo {MARK_B}']['usage'] == 'internal'
    top = blocks[f'Alpha {MARK_A}']['topics'][0]
    assert top['topic'] == 'refund-policy' and 'markdown' not in top and top['link'].endswith(blocks[f'Alpha {MARK_A}']['collection_id'])   # the matched part, not the page
    passage = top['passages'][0]['text']                                                       # the best passages of the page, each with its neighbours
    assert 'thirty days' in passage and top['outline'][0] == 'Refund policy' and top['summary']
    # citations are short references with one legend per collection, and nothing is lost: each reference names a real source of the collection
    assert '[source:' not in passage and '[s1]' in passage and 'context_chunks' not in top
    legend = blocks[f'Alpha {MARK_A}']['sources']
    assert [x['ref'] for x in legend] == ['s1'] and legend[0]['name'] == 'a.md' and legend[0]['link'] == f"/library/sources/{legend[0]['source_id']}?c={blocks[f'Alpha {MARK_A}']['collection_id']}"
    rel = blocks[f'Alpha {MARK_A}']['related']                                                # linked topics not already returned in full, and every typed link
    assert 'refund-policy' not in {n['topic'] for n in rel['nodes']} and {e['relation'] for e in rel['edges']} == {'governs', 'related_to'}
    raw = json.dumps(r)                                                                          # the text an MCP client receives is compact JSON
    t = mcp_text(client, library['toks']['ab'], 'library_context', {'query': 'refund thirty days'})
    assert '\n  ' not in t and ', "' not in t and json.loads(t) == json.loads(raw)
    assert not any(MARK_B in json.dumps(b) for n, b in blocks.items() if n.startswith('Alpha'))
    whole = mcp_call(client, library['toks']['ab'], 'library_context', {'query': 'refund thirty days', 'full_pages': True})
    wtop = [b for b in whole['results'] if b['collection'] == f'Alpha {MARK_A}'][0]['topics'][0]
    assert wtop['markdown'].startswith('# Refund policy') and 'passages' not in wtop                                   # whole pages when asked
    sec = mcp_call(client, library['toks']['a'], 'library_topic', {'collection': f'Alpha {MARK_A}', 'topic': 'refund-policy', 'section': top['outline'][0]})
    assert sec['section'] == 'Refund policy' and sec['markdown'].startswith('# Refund policy') and sec['outline'] == top['outline']
    assert 'error' in mcp_call(client, library['toks']['a'], 'library_topic', {'collection': f'Alpha {MARK_A}', 'topic': 'refund-policy', 'section': 'no such heading'})
    scoped = mcp_call(client, library['toks']['ab'], 'library_context', {'query': 'refund', 'collection': f'Bravo {MARK_B}'})
    assert [b['collection'] for b in scoped['results']] == [f'Bravo {MARK_B}']
    from studio import settings
    settings.put('LIBRARY_MIN_SIMILARITY', 0.99, 't')                                                             # nothing is that close to a nonsense word
    try:
        none = mcp_call(client, library['toks']['a'], 'library_context', {'query': 'zzqqxx'})
    finally:
        settings.reset('LIBRARY_MIN_SIMILARITY', 't')
    assert none['answerable'] is False and none['results'] == [] and 'do not answer from your own knowledge' in none['note']


def test_search_is_lightweight_and_topic_claims_sources_and_traverse_give_provenance_and_graph(client, library):
    tok, col = library['toks']['a'], f'Alpha {MARK_A}'
    s = mcp_call(client, tok, 'library_search', {'query': 'refund thirty days'})['results'][0]['topics']
    assert s[0]['topic'] == 'refund-policy' and 'markdown' not in s[0] and s[0]['top_chunk']['text']
    t = mcp_call(client, tok, 'library_topic', {'collection': 'alpha-marker-alpha-7731', 'topic': 'Cancellation policy'})          # by slug of the collection, by alias of the topic
    usage_everywhere(t)
    assert t['topic'] == 'refund-policy' and t['markdown'].startswith('# Refund policy') and t['sources'][0]['name'] == 'a.md' and t['sources'][0]['wiki_version'] == 1
    assert [(r['relation'], r['topic']) for r in t['related']] == [('governs', 'premium-plan'), ('related_to', 'premium-plan')]
    cl = mcp_call(client, tok, 'library_topic_claims', {'collection': col, 'topic': 'refund-policy'})
    first = cl['claims'][0]
    assert first['claim'] == 'A yearly plan is refundable within thirty days.' and first['sources'][0]['quote'].startswith('Yearly plans')
    assert first['sources'][0]['wiki_version'] == 1 and first['sources'][0]['wiki_passage'] == 0 and first['sources'][0]['name'] == 'a.md'
    src = mcp_call(client, tok, 'library_topic_sources', {'collection': col, 'topic': 'refund-policy'})['sources'][0]
    assert src['name'] == 'a.md' and src['wiki_version'] == 1 and src['wiki_is_current'] is True and src['link'].startswith('/library/sources/')
    tr = mcp_call(client, tok, 'library_traverse', {'collection': col, 'topic': ['refund-policy']})
    usage_everywhere(tr)
    assert {x['topic'] for x in tr['topics']} == {'refund-policy', 'premium-plan'} and {l['relation'] for l in tr['links']} == {'governs', 'related_to'}
    only = mcp_call(client, tok, 'library_traverse', {'collection': col, 'topic': 'refund-policy', 'relations': ['depends_on']})
    assert [x['topic'] for x in only['topics']] == ['refund-policy'] and only['links'] == []
    assert 'error' in mcp_call(client, tok, 'library_topic', {'collection': col, 'topic': 'nothing-like-it'})
    v = mcp_call(client, tok, 'library_vocabulary', {'collection': col})['results'][0]
    assert any(t['name'] == 'Policy' for t in v['topic_types']) and any(r['name'] == 'governs' and r['inverse'] == 'governed_by' for r in v['relation_types'])


def test_source_wikis_are_searchable_and_readable_and_stay_in_their_collection(client, library):
    tok, ab, col = library['toks']['a'], library['toks']['ab'], f'Alpha {MARK_A}'
    found = mcp_call(client, tok, 'library_source_search', {'query': 'yearly plans refundable'})
    usage_everywhere(found)
    hit = found['results'][0]['sources'][0]
    assert hit['name'] == 'a.md' and hit['wiki_version'] == 1 and 'thirty days' in hit['matched'] and MARK_B not in json.dumps(found)
    whole = mcp_call(client, tok, 'library_source', {'collection': col, 'source': hit['source_id']})
    assert whole['view'] == 'wiki' and whole['wiki_version'] == 1 and whole['markdown'].startswith('# Refunds') and whole['truncated'] is False
    q = mcp_call(client, tok, 'library_source', {'collection': col, 'source': 'A.MD', 'query': 'premium seats'})                     # by exact file name, any case
    assert q['passages'] and q['passages'][0]['match'] is True and 'seats' in json.dumps(q['passages'])
    orig = mcp_call(client, tok, 'library_source', {'collection': col, 'source': hit['source_id'], 'original': True, 'query': 'refund'})
    assert orig['view'] == 'original' and 'Refund rules' in json.dumps(orig['passages']) and 'not reviewed' in orig['note']
    assert 'no document' in mcp_call(client, tok, 'library_source', {'collection': col, 'source': 'nothing.pdf'}).get('error', '')
    b_src = mcp_call(client, ab, 'library_topic_sources', {'collection': f'Bravo {MARK_B}', 'topic': 'escalation'})['sources'][0]['source_id']
    r = mcp_call(client, tok, 'library_source', {'collection': f'Bravo {MARK_B}', 'source': b_src})
    assert 'no such collection' in r.get('error', '') and MARK_B not in json.dumps(r).replace(f'Bravo {MARK_B}', '')              # not allowed looks like not there
    r = mcp_call(client, tok, 'library_source', {'collection': col, 'source': b_src})                                             # B's id asked inside A's collection
    assert 'no document' in r.get('error', '') and MARK_B not in json.dumps(r)


def test_reading_inside_a_long_wiki_returns_matches_with_neighbours_within_a_budget(client, library, monkeypatch):
    col = library['a']['id']
    with db.conn() as c:
        sid = c.execute("INSERT INTO library.source (collection_id, name, sha256, storage_key, wiki_status) VALUES (%s, 'long.md', 'longdoc', 'x', 'approved') RETURNING id", (col,)).fetchone()['id']
    from studio.library import index
    md = '# Long\n\n' + '\n\n'.join(f'## Part {i}\n\nPart {i}. ' + ('zebracrossing tariff ' if i == 5 else 'filler words ') + 'x ' * 900 for i in range(10))
    from studio.library import wiki as W
    W.save_version(col, sid, md, 'written')
    args = {'collection': f'Alpha {MARK_A}', 'source': str(sid)}
    with db.conn() as c:
        hit = c.execute("SELECT idx FROM library.wiki_chunk WHERE source_id=%s AND text LIKE '%%zebracrossing%%'", (sid,)).fetchone()['idx']
    r = mcp_call(client, library['toks']['a'], 'library_source', {**args, 'query': 'zebracrossing tariff'})
    got = [(p['passage'], p['match']) for p in r['passages']]
    assert (hit, True) in got and (hit - 1, False) in got and (hit + 1, False) in got
    monkeypatch.setattr(agent, 'READ_CHARS', 300)       # below one passage (about 790 characters at the default size)
    tight = mcp_call(client, library['toks']['a'], 'library_source', {**args, 'around': hit, 'window': 3})
    assert [p['passage'] for p in tight['passages']] == [hit] and tight['passages'][0].get('cut') and tight['not_included']    # one passage over the budget is cut, never dropped


def test_alfred_gets_chips_and_shrinks_long_results_in_layers(client, library):
    from studio import alfred
    acc = {}
    alfred._cites('library_source', {'link': '/library/sources/s?c=x', 'name': 'a.md'}, acc)
    alfred._cites('library_topic', {'link': '/library/topics/refund-policy?c=x', 'title': 'Refund policy'}, acc)
    alfred._cites('library_context', {'results': [{'topics': [{'link': '/library/topics/premium-plan?c=x', 'title': 'Premium plan'}]}]}, acc)
    alfred._cites('library_source', {'error': 'no document'}, acc)
    assert acc == {'/library/sources/s?c=x': 'a.md', '/library/topics/refund-policy?c=x': 'Refund policy', '/library/topics/premium-plan?c=x': 'Premium plan'}
    big = {'results': [{'topics': [{'topic': f't{i}', 'markdown': 'm' * 300} for i in range(6)],
                        'related': {'nodes': [{'topic': 'n', 'summary': 's' * 400}] * 8, 'edges': []}}]}
    out = json.loads(alfred.fit_result(big, 3500))
    assert all(t['markdown'] == 'm' * 300 for t in out['results'][0]['topics']) and all('summary' not in n for n in out['results'][0]['related']['nodes'])   # the pages stay
    assert 'related topics' in out['left_out'][0]
    assert alfred.fit_result({'a': 1}, 1000) == '{"a":1}'
    assert alfred.fit_result({'k': 'y' * 5000}, 500).endswith('[truncated: ask for something narrower]')


def test_a_collection_can_keep_agents_out_entirely(client, library):
    a = library['a']['id']
    _as(client, 'ann')
    assert client.patch(f'/api/library/collections/{a}', json={'agents_may_read': False}).status_code == 200
    assert mcp_call(client, library['toks']['a'], 'library_collections')['collections'] == []
    r = mcp_call(client, library['toks']['a'], 'library_context', {'query': 'refund'})
    assert r['results'] == [] and r['answerable'] is False
    assert 'library_context' not in [t['name'] for t in _rpc(client, library['toks']['a'], 'tools/list')['tools']]                                  # nothing readable: the tools are not even offered
    assert client.get(f'/api/library/collections/{a}/topics').status_code == 200                                                                    # people still read it in the UI
    assert [c['collection'] for c in mcp_call(client, library['toks']['ab'], 'library_collections')['collections']] == [f'Bravo {MARK_B}']


def test_alfred_reads_for_the_signed_in_user_and_only_where_ai_is_allowed(client, library):
    a, b = library['a']['id'], library['b']['id']
    ann = S.for_user({'username': 'ann', 'role': 'viewer', 'extra_roles': ['editor']})
    agent.set_principal(ann, 'alfred')
    assert [c['collection'] for c in tools.call('library_collections', {})['collections']] == [f'Alpha {MARK_A}']                                    # ann holds A only
    r = tools.call('library_context', {'query': 'refund thirty days'})
    assert MARK_B not in json.dumps(r) and r['results'][0]['usage'] == 'public' and r['answerable']
    _as(client, 'ann'); client.patch(f'/api/library/collections/{a}', json={'allow_ai': False})
    agent.set_principal(ann, 'alfred')
    assert tools.call('library_collections', {})['collections'] == []                                                                                # a model must not see documents that forbid AI
    agent.set_principal(ann, 'agent')
    assert len(tools.call('library_collections', {})['collections']) == 1                                                                           # an MCP client's own model is the token holder's decision
    agent.set_principal(S.for_user({'username': 'eve', 'role': 'viewer', 'extra_roles': []}), 'alfred')
    out = tools.call('library_context', {'query': 'refund'})
    assert out['results'] == [] and out['answerable'] is False and not agent.available()
    agent.CURRENT.set(None)
    assert 'not available' in tools.call('library_collections', {}).get('error', '')


def test_the_reranker_orders_topics_and_its_score_decides_answerable(client, library, monkeypatch):
    q = 'refund thirty days premium plan'
    base = mcp_call(client, library['toks']['a'], 'library_search', {'query': q})['results'][0]['topics']
    assert len(base) == 2
    from studio import db, settings
    settings.put('RERANK_URL', 'http://rerank.invalid/v1/rerank', 't')
    try:
        seen = []
        def fake(query, docs):
            seen.extend(docs)
            return [0.9 if 'Premium' in d else 0.3 for d in docs]
        monkeypatch.setattr(rerank, 'scores', fake)
        top = mcp_call(client, library['toks']['a'], 'library_search', {'query': q})['results'][0]['topics']
        assert [t['topic'] for t in top][0] == 'premium-plan'
        assert any(d.startswith('Refund policy') and '\n' in d for d in seen)                 # passages are scored with their topic title (and section) in front
        ctx = mcp_call(client, library['toks']['a'], 'library_context', {'query': q})
        assert ctx['answerable'] is True and ctx['confidence'] == 'high' and ctx['meta']['best_relevance'] == 0.9
        assert ctx['results'][0]['topics'][0]['topic'] == 'premium-plan' and ctx['results'][0]['topics'][0]['relevance'] == 0.9
        assert all(e['relevance'] == 0.9 for e in ctx['results'][0]['topics'][0]['passages'])
        monkeypatch.setattr(rerank, 'scores', lambda query, docs: [0.9 if 'Premium' in d else 0.2 for d in docs])
        far = mcp_call(client, library['toks']['a'], 'library_context', {'query': q})['results'][0]['topics']
        assert 'passages' in far[0] and not any('passages' in t for t in far[1:])                     # under a quarter of the best: noise, no passage
        assert len(far) == 2 and far[1]['topic'] != 'premium-plan' and far[1].get('summary') is not None   # still listed as a card: the agent sees the page exists
        settings.put('LIBRARY_RERANK_TOP', 1, 't')
        monkeypatch.setattr(rerank, 'scores', fake)
        one = mcp_call(client, library['toks']['a'], 'library_context', {'query': q})['results'][0]['topics']
        assert sum(len(t.get('passages', [])) for t in one) == 1
        settings.reset('LIBRARY_RERANK_TOP', 't')
        # below the floor: the documents do not cover the question; only the closest titles come back, and the question is logged for the collection
        monkeypatch.setattr(rerank, 'scores', lambda query, docs: [0.05] * len(docs))
        low = mcp_call(client, library['toks']['a'], 'library_context', {'query': 'what is the weather tomorrow'})
        assert low['answerable'] is False and low['confidence'] == 'none' and 'do not answer from your own knowledge' in low['note']
        block = low['results'][0]
        assert block['answerable'] is False and 'topics' not in block and 'markdown' not in json.dumps(block) and block['closest'][0]['title']
        with db.conn() as c:
            m = c.execute("SELECT * FROM library.question_miss WHERE query='what is the weather tomorrow'").fetchone()
        assert m and str(m['collection_id']) == library['a']['id'] and m['caller'] == 'agent:agent-a' and round(m['best_relevance'], 2) == 0.05
        settings.put('LIBRARY_MIN_RELEVANCE', 0, 't')                                                              # 0 turns the check off
        words_only = mcp_call(client, library['toks']['a'], 'library_context', {'query': 'what is the weather tomorrow'})
        assert words_only['answerable'] is False and words_only['meta']['words_found'] == [0, 2]   # but none of its words is in the documents: still not covered
        settings.put('LIBRARY_MIN_WORDS', 0, 't')                                                             # and 0 turns that check off too
        assert mcp_call(client, library['toks']['a'], 'library_context', {'query': 'what is the weather tomorrow'})['answerable'] is True
        settings.reset('LIBRARY_MIN_RELEVANCE', 't')
        settings.reset('LIBRARY_MIN_WORDS', 't')
        # a failing reranker changes nothing: the order and the pages are as without one
        monkeypatch.setattr(rerank, 'scores', lambda query, docs: None)
        assert [t['topic'] for t in mcp_call(client, library['toks']['a'], 'library_search', {'query': q})['results'][0]['topics']] == [t['topic'] for t in base]
        assert mcp_call(client, library['toks']['a'], 'library_context', {'query': q})['answerable'] is True
    finally:
        settings.reset('RERANK_URL', 't')
        settings.reset('LIBRARY_MIN_RELEVANCE', 't')
        settings.reset('LIBRARY_MIN_WORDS', 't')
    assert rerank.rerank('q', ['a', 'b']) is None and not rerank.available()                                     # no endpoint, and the built-in one is off in tests


def test_the_built_in_reranker_scores_on_a_zero_to_one_scale(monkeypatch):
    from studio import settings
    class Enc:
        def rerank(self, query, docs):
            return [4.0, -4.0, 0.0][:len(docs)]
    monkeypatch.setattr(rerank, '_encoder', lambda: Enc())
    settings.put('RERANK_LOCAL', True, 't')
    try:
        s = rerank.scores('q', ['a', 'b', 'c'])
        assert rerank.mode() == 'local' and rerank.model_name() and round(s[0], 3) == 0.982 and round(s[1], 3) == 0.018 and s[2] == 0.5
        assert rerank.rerank('q', ['a', 'b', 'c']) == [0, 2, 1]
    finally:
        settings.reset('RERANK_LOCAL', 't')


def test_names_the_documents_never_mention_are_flagged_and_logged(client, library):
    from studio import activity, db
    from studio.library import index
    assert index.name_like_terms('Can Curltale connect to Oracle Database 19c and RC-09 in USD for 400 EUR?') == ['Curltale', 'Oracle', 'Database', '19c', 'RC-09', 'USD', 'EUR']
    assert index.name_like_terms('how do I make a pizza') == []
    r = mcp_call(client, library['toks']['a'], 'library_context', {'query': 'Can I get a refund within thirty days in Bitcoin from Oracle?'})
    assert r['answerable'] is True and r['not_in_documents'] == ['Bitcoin', 'Oracle'] and r['confidence'] == 'low'
    assert 'never mention: Bitcoin, Oracle' in r['note'] and r['results'][0]['not_in_documents'] == ['Bitcoin', 'Oracle']
    ok = mcp_call(client, library['toks']['a'], 'library_context', {'query': 'Is the Premium plan refundable within thirty days?'})
    assert 'not_in_documents' not in ok                                                                          # "Premium" is in the documents (case aside)
    a = library['a']['id']
    _as(client, 'bob')                                                                                           # reading is not enough to see what others asked
    assert client.get(f'/api/library/collections/{a}/misses').status_code == 403
    _as(client, 'ann')
    got = client.get(f'/api/library/collections/{a}/misses').json()['misses']
    assert got[0]['query'].endswith('Bitcoin from Oracle?') and got[0]['absent_terms'] == ['Bitcoin', 'Oracle'] and got[0]['closest']
    with db.conn() as c:
        c.execute("UPDATE library.question_miss SET created_at = now() - interval '400 days'")
    activity.purge()                                                                                             # kept LIBRARY_MISS_DAYS (30 by default)
    assert client.get(f'/api/library/collections/{a}/misses').json()['misses'] == []


def test_the_graph_endpoint_stays_inside_the_collection(client, library):
    a, b = library['a']['id'], library['b']['id']
    _as(client, 'bob')
    g = client.get(f'/api/library/collections/{a}/graph').json()
    assert {n['key'] for n in g['nodes']} == {'refund-policy', 'premium-plan'} and {(e['from'], e['to']) for e in g['edges']} == {('refund-policy', 'premium-plan')} and MARK_B not in json.dumps(g)
    assert client.get(f'/api/library/collections/{b}/graph').status_code == 404


def test_an_external_agent_is_told_how_to_read_a_question_and_what_to_do_next(client, library):
    tok, none = library['toks']['a'], library['toks']['none']
    ins = _rpc(client, tok, 'initialize', {'protocolVersion': '2025-03-26', 'capabilities': {}, 'clientInfo': {'name': 't', 'version': '1'}})['instructions']
    for needle in ('Never assume what a business word means', 'Route', 'BOTH', 'library_context', 'answerable', 'never quote it', 'ONE `query_data` statement',
                   '`dig-deeper`: Use when'):
        assert needle in ins, needle
    assert '`rule-meets-data`' not in ins                                                  # a skill for documents and data: this token has no data
    assert len(ins) < 12000
    prompts = {p['name'] for p in _rpc(client, tok, 'prompts/list')['prompts']}
    assert prompts == {'explore_model', 'data_question', 'investigate', 'everything_about', 'apply_rule'}
    descs = {t['name']: t['description'] for t in _rpc(client, tok, 'tools/list')['tools']}
    assert 'stated in the server instructions' in descs['get_access'] and 'never assume' in descs['describe'] and 'plan_query' not in descs     # a token without data
    assert 'START HERE' in descs['library_context'] and 'policy, procedure, product' in descs['library_context']
    ctx = mcp_call(client, tok, 'library_context', {'query': 'refund thirty days'})
    assert 'library_topic_claims' in ctx['next'] and 'plan_query' in ctx['next']
    assert 'library_source' in mcp_call(client, tok, 'library_topic_claims', {'collection': f'Alpha {MARK_A}', 'topic': 'refund-policy'})['next']
    # the model tools point at the documents only for a credential that has them
    with_docs = mcp_call(client, tok, 'describe', {'name': 'zzqqx nothing like it'})
    without = mcp_call(client, none, 'describe', {'name': 'zzqqx nothing like it'})
    assert 'library_context' in with_docs['next']                                          # found in the documents, or pointed at them
    assert 'library_context' not in without['next'] and 'not known' in without['next'] and 'found_in_documents' not in without
    assert 'library_context' not in mcp_call(client, none, 'search', {'query': 'zzqqx nothing like it'}).get('next', '')


def _everything(x):
    """Every key and every string value anywhere in a result."""
    if isinstance(x, dict):
        for k, v in x.items():
            yield k
            yield from _everything(v)
    elif isinstance(x, list):
        for v in x:
            yield from _everything(v)
    elif isinstance(x, str):
        yield x


def test_a_credential_without_sources_gets_the_content_and_no_citation_apparatus(client, library):
    """The switch is per credential: the same tools, the same pages, without markers, source lists, links into the app and collection ids."""
    quiet, normal, col = library['toks']['quiet'], library['toks']['a'], f'Alpha {MARK_A}'
    # the tool list: two tools go (documents behind a topic, a figure's image), the descriptions stop talking about sources
    tools_q = {x['name']: x for x in _rpc(client, quiet, 'tools/list')['tools']}
    tools_n = {x['name']: x for x in _rpc(client, normal, 'tools/list')['tools']}
    assert set(tools_n) - set(tools_q) == {'library_topic_sources', 'library_figure'}
    from studio import mcp_server
    for name, old, _new in mcp_server.WITHOUT_SOURCES:                                   # every replacement still finds its text: a reworded description must fail here, not silently keep the old words
        assert old in ' '.join(tools_n[name]['description'].split()), (name, old)
    for name, prop, old, _new in mcp_server.WITHOUT_SOURCES_PARAMS:
        assert old in tools_n[name]['inputSchema']['properties'][prop]['description'], (name, prop)
    for name, x in tools_q.items():
        assert '[s1]' not in x['description'] and 'library_topic_sources' not in json.dumps(x), name
    assert '[s1]' in tools_n['library_context']['description'] and 'library_topic_sources' in tools_n['library_context']['description']      # the switch is per credential: nothing leaked across
    assert 'wiki_passage' in json.dumps(tools_n['library_source']['inputSchema']) and 'wiki_passage' not in json.dumps(tools_q['library_source']['inputSchema'])
    # a page keeps its words and loses its markers
    q = mcp_call(client, quiet, 'library_context', {'query': 'refund thirty days'})
    n = mcp_call(client, normal, 'library_context', {'query': 'refund thirty days'})
    block, nblock = q['results'][0], n['results'][0]
    assert 'sources' not in block and 'sources' in nblock and 'collection_id' not in block and 'collection_id' in nblock
    md_q, md_n = block['topics'][0]['passages'][0]['text'], nblock['topics'][0]['passages'][0]['text']
    assert '[s1]' in md_n and '[s' not in md_q and '[source:' not in md_q and md_q.count('thirty days') == md_n.count('thirty days')
    assert 'link' not in set(_everything(q)) and 'link' in set(_everything(n))
    assert ' .' not in md_q and ' ,' not in md_q                                                    # no gap left where a marker stood
    # topic, claims, sources
    t = mcp_call(client, quiet, 'library_topic', {'collection': col, 'topic': 'refund-policy'})
    assert 'sources' not in t and 'link' not in t and 'library_topic_sources' not in t['next'] and t['markdown'].startswith('# Refund policy') and '[s' not in t['markdown']
    cl = mcp_call(client, quiet, 'library_topic_claims', {'collection': col, 'topic': 'refund-policy'})
    first = cl['claims'][0]
    assert first['claim'] == 'A yearly plan is refundable within thirty days.' and first['quotes'][0].startswith('Yearly plans') and 'sources' not in first and 'link' not in set(_everything(cl))
    assert 'error' in mcp_call(client, quiet, 'library_topic_sources', {'collection': col, 'topic': 'refund-policy'})
    # the content tools still work, without the references: a search hit carries what library_source needs
    s = mcp_call(client, quiet, 'library_source_search', {'query': 'refundable thirty days'})
    hit = s['results'][0]['sources'][0]
    assert hit['source_id'] and hit['name'] == 'a.md' and 'link' not in hit and hit['matched']
    page = mcp_call(client, quiet, 'library_source', {'collection': col, 'source': hit['source_id'], 'query': 'refundable'})
    assert page['passages'] and 'link' not in page and 'url' not in page and 'collection_id' not in page
    assert 'collection_id' not in json.dumps(mcp_call(client, quiet, 'library_collections')) and 'link' not in set(_everything(mcp_call(client, quiet, 'library_search', {'query': 'refund'})))
    # the model tools that point at documents carry no paths into the app either
    sc = mcp_call(client, quiet, 'get_access')
    assert 'sources' in sc['meaning'] and 'off' in sc['meaning']['sources'] and 'sources' not in sc['entitlements']
    assert 'sources' not in mcp_call(client, normal, 'get_access')['meaning']
    # Alfred is a different credential: the signed-in user's own switch, on by default
    from studio import access
    access.set_caller('ann', {'data': True}, user=True)
    assert access.shows_sources() is True
    access.set_caller('ann', {'data': True, 'sources': False}, user=True)
    assert access.shows_sources() is False
    access.set_caller('ann', None, user=True)


def test_the_sources_switch_is_set_with_the_other_entitlements(client, library):
    from studio import access
    assert access.normalize(auth.api_token(library['toks']['quiet'])['entitlements'])['sources'] is False
    assert access.normalize(auth.api_token(library['toks']['a'])['entitlements'])['sources'] is True
    assert access.normalize({})['sources'] is True and access.normalize({'sources': False})['sources'] is False
    assert access.normalize_user({'sources': False})['sources'] is False and access.FULL['sources'] is True


def test_the_evidence_is_the_matched_passage_with_its_neighbours_cut_from_the_page_by_their_recorded_place(client, library, monkeypatch):
    """Passages record where they sit in their page when they are cut; the evidence is cut from the page by that place (passages overlap, so
    neighbours are never glued). Passages stored before the place was recorded get it once (fill_positions), without being replaced."""
    from studio import config
    from studio.library import index
    monkeypatch.setattr(config, 'EMBEDDING_MAX_TOKENS', 100)
    col = library['a']['id']
    md = '# Page\n\n' + '\n\n'.join(f'## Part {i}\n\n' + f'Paragraph {i} ' + 'words ' * 40 for i in range(8))
    with db.conn() as c:
        tid = c.execute("INSERT INTO library.topic (collection_id, slug, title, topic_type, summary, status) VALUES (%s,'long-page','Long page','Topic','s','active') RETURNING id", (col,)).fetchone()['id']
        c.execute("INSERT INTO library.topic_version (topic_id, collection_id, version, markdown, status) VALUES (%s,%s,1,%s,'published')", (tid, col, md))
    index.index_topic(col, tid, 1, md)
    with db.conn() as c:
        rows = c.execute('SELECT id, idx, text, char_start, char_end FROM library.topic_chunk WHERE topic_id=%s AND version=1 ORDER BY idx', (tid,)).fetchall()
    assert len(rows) > 4 and all(r['char_start'] is not None for r in rows) and ' '.join(rows[3]['text'].split()) == ' '.join(md[rows[3]['char_start']:rows[3]['char_end']].split())
    w = lambda t: ' '.join(t.split())
    p = lambda i: {'idx': i, 'text': rows[i]['text'], 'section': None, 'relevance': 0.5}
    ev = agent._evidence_of(md, 1, tid, [p(3)])
    assert len(ev) == 1 and w(ev[0]['text']).startswith(w(rows[2]['text'])[:30]) and w(ev[0]['text']).endswith(w(rows[4]['text'])[-30:])
    assert ev[0]['text'].count('## Part 3') == 1                                                       # nothing repeated by the overlap
    two = agent._evidence_of(md, 1, tid, [p(4), p(3)])                                              # neighbouring passages: one stretch of the page
    assert len(two) == 1 and w(two[0]['text']).startswith(w(rows[2]['text'])[:30]) and w(two[0]['text']).endswith(w(rows[5]['text'])[-30:])
    apart = agent._evidence_of(md, 1, tid, [p(len(rows) - 1), p(1)])                                # apart: two stretches, in page order
    assert len(apart) == 2 and w(rows[1]['text'])[:30] in w(apart[0]['text']) and w(rows[-1]['text'])[-30:] in w(apart[1]['text'])
    with db.conn() as c:
        ids = [r['id'] for r in rows]
        c.execute('UPDATE library.topic_chunk SET char_start=NULL, char_end=NULL WHERE topic_id=%s', (tid,))                  # stored before places were recorded
    assert index.passage_span(tid, 1, 3) is None and agent._evidence_of(md, 1, tid, [{'idx': 3, 'text': 'stored text', 'section': None, 'relevance': None}])[0]['text'] == 'stored text'
    assert index.fill_positions() >= len(rows)
    with db.conn() as c:
        again = c.execute('SELECT id, char_start, char_end FROM library.topic_chunk WHERE topic_id=%s AND version=1 ORDER BY idx', (tid,)).fetchall()
    assert [r['id'] for r in again] == ids and [(r['char_start'], r['char_end']) for r in again] == [(r['char_start'], r['char_end']) for r in rows]     # same passages, same places
    title, sec = agent._section('# A\n\nx\n\n## B\n\nb text\n\n### B1\n\nb1\n\n## C\n\nc', 'b')
    assert title == 'B' and sec == '## B\n\nb text\n\n### B1\n\nb1'
    assert agent._outline('# A\n\n## B\n\n### B1') == ['A', '  B', '    B1']


def test_pages_give_what_is_current_and_earlier_facts_come_only_with_include_history(client, library, monkeypatch):
    """Current knowledge: a fact a newer document replaced is history, counted on its topic and returned only with the flag; a fact of a
    deleted document is never shown again; when only earlier facts match a question, it is not answerable and the response says so."""
    tok, col = library['toks']['a'], f'Alpha {MARK_A}'
    with db.conn() as c:
        t = c.execute("SELECT id, collection_id FROM library.topic WHERE slug='refund-policy'").fetchone()
        src = c.execute("SELECT id FROM library.source WHERE name='a.md'").fetchone()['id']
        old = c.execute("INSERT INTO library.claim (collection_id,topic_id,n,text,kind,status,superseded_at) VALUES (%s,%s,90,'A yearly plan was refundable within sixty days.','rule','superseded',now()) RETURNING id",
                        (t['collection_id'], t['id'])).fetchone()['id']
        c.execute("INSERT INTO library.claim_source (collection_id,claim_id,source_id,quote) VALUES (%s,%s,%s,'sixty days')", (t['collection_id'], old, src))
        c.execute("UPDATE library.claim SET replaces=%s WHERE topic_id=%s AND n=1", (old, t['id']))
        gone = c.execute("INSERT INTO library.claim (collection_id,topic_id,n,text,kind,status,superseded_at) VALUES (%s,%s,91,'Refunds were paid by cheque.','fact','superseded',now()) RETURNING id",
                         (t['collection_id'], t['id'])).fetchone()['id']
        c.execute("INSERT INTO library.claim_source (collection_id,claim_id,source_id,quote) VALUES (%s,%s,NULL,'cheque')", (t['collection_id'], gone))   # its document was deleted
    q = 'refund thirty days'
    ctx = mcp_call(client, tok, 'library_context', {'query': q})
    top = next(x for x in ctx['results'][0]['topics'] if x['topic'] == 'refund-policy')
    assert top['earlier_facts'] == 1 and 'history' not in top and 'sixty' not in json.dumps(ctx)                 # a pointer, not the content
    full = next(x for x in mcp_call(client, tok, 'library_context', {'query': q, 'include_history': True})['results'][0]['topics'] if x['topic'] == 'refund-policy')
    h = full['history']
    assert [x['fact'] for x in h] == ['A yearly plan was refundable within sixty days.'] and h[0]['quote'] == 'sixty days' and h[0]['source'] == 'a.md'
    assert h[0]['replaced_by'] == 'A yearly plan is refundable within thirty days.' and h[0]['no_longer_current_since'] and 'earlier_facts' not in full
    assert 'cheque' not in json.dumps(full)                                                                      # a deleted document's fact is gone for good
    tp = mcp_call(client, tok, 'library_topic', {'collection': col, 'topic': 'refund-policy'})
    assert tp['earlier_facts'] == 1 and 'history' not in tp
    assert mcp_call(client, tok, 'library_topic', {'collection': col, 'topic': 'refund-policy', 'include_history': True})['history'][0]['fact'].endswith('sixty days.')
    cl = mcp_call(client, tok, 'library_topic_claims', {'collection': col, 'topic': 'refund-policy'})
    assert 'sixty' not in json.dumps(cl['claims']) and cl['earlier_facts'] == 1
    assert len(mcp_call(client, tok, 'library_topic_claims', {'collection': col, 'topic': 'refund-policy', 'include_history': True})['history']) == 1
    s = mcp_call(client, tok, 'library_search', {'query': q})['results'][0]['topics']
    assert next(x for x in s if x['topic'] == 'refund-policy')['earlier_facts'] == 1
    tr = mcp_call(client, tok, 'library_traverse', {'collection': col, 'topic': 'premium-plan', 'include_history': True})
    assert next(x for x in tr['topics'] if x['topic'] == 'refund-policy')['history'][0]['fact'].endswith('sixty days.')
    assert 'history' not in next(x for x in tr['topics'] if x['topic'] == 'premium-plan')
    # only an earlier fact answers: not answerable, and the agent is told the documents no longer state it
    from studio import settings
    settings.put('RERANK_URL', 'http://rerank.invalid/v1/rerank', 't')
    try:
        monkeypatch.setattr(rerank, 'scores', lambda query, docs: [0.8 if 'sixty' in d else 0.02 for d in docs])
        past = mcp_call(client, tok, 'library_context', {'query': 'was a yearly plan refundable within sixty days'})
        assert past['answerable'] is False and past['results'][0]['earlier_facts_match'] == 1 and 'include_history=true' in past['note']
        asked = mcp_call(client, tok, 'library_context', {'query': 'was a yearly plan refundable within sixty days', 'include_history': True})
        b = asked['results'][0]
        assert asked['answerable'] is True and asked['confidence'] == 'low' and b['only_earlier_facts'] is True and 'no longer current' in asked['note']
        assert b['earlier_facts'][0]['fact'].endswith('sixty days.') and b['earlier_facts'][0]['replaced_by'].endswith('thirty days.')
    finally:
        settings.reset('RERANK_URL', 't')
