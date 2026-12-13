"""Skills: the guide carries a catalog filtered by access, load_skill returns a skill's steps, a weak document result names dig-deeper, and one
prompt per skill starts it on purpose."""
from studio import access, auth, mcp_server, skills, tools
from studio.library import agent as library_agent
from test_access import _rpc, mcp_call

INIT = {'protocolVersion': '2025-03-26', 'capabilities': {}, 'clientInfo': {'name': 't', 'version': '1'}}


def _names(client, tok, what='tools'):
    return sorted(x['name'] for x in _rpc(client, tok, f'{what}/list')[what])


def test_the_shipped_skills_are_well_formed():
    assert set(skills.SKILLS) == {'dig-deeper', 'follow-connections', 'rule-meets-data'}
    for s in skills.SKILLS.values():
        assert s['description'].startswith('Use when'), s['name']
        assert 80 < len(s['body'].split()) < 250, (s['name'], len(s['body'].split()))         # short: loaded whole into the conversation
        assert s['needs'] in ('any', 'documents', 'data', 'documents+data')


def test_the_guide_has_a_catalog_by_access_and_load_skill(client, dbmod):
    data_only = auth.create_api_token('sk-on', {'data': True})
    ins = _rpc(client, data_only, 'initialize', INIT)['instructions']
    assert '## Skills' in ins and '`follow-connections`: Use when' in ins
    assert '`dig-deeper`' not in ins and '`rule-meets-data`' not in ins                    # they need documents this credential cannot read
    for needle in ('ONE SQL', 'pending_confirmation', 'synthetic', 'Never search for restricted data', 'optional or unreliable', 'pre-aggregated'):
        assert needle in ins, needle                                                       # the rules every answer keeps stay in the guide
    assert 'load_skill' in _names(client, data_only)
    got = mcp_call(client, data_only, 'load_skill', {'name': 'follow-connections'})
    assert got['skill'] == 'follow-connections' and 'join_path' in got['instructions'] and 'server instructions' in got['note'] and 'use_when' not in got
    assert 'needs access' in mcp_call(client, data_only, 'load_skill', {'name': 'rule-meets-data'})['error']
    unknown = mcp_call(client, data_only, 'load_skill', {'name': 'make-coffee'})
    assert 'no skill' in unknown['error'] and unknown['available'] == ['follow-connections']
    assert _names(client, data_only, 'prompts') == ['apply_rule', 'data_question', 'everything_about', 'explore_model', 'investigate']
    text = _rpc(client, data_only, 'prompts/get', {'name': 'investigate', 'arguments': {'question': 'refund after shipment'}})['messages'][0]['content']['text']
    assert "load_skill('dig-deeper')" in text and 'refund after shipment' in text
    assert '## Skills' in mcp_server.mcp.instructions and '@' not in mcp_server.mcp.instructions   # the default instructions are filled in too


def test_only_a_weak_document_result_names_a_skill(dbmod):
    access.set_caller('t', {'data': True})
    assert "load_skill('dig-deeper')" in library_agent._skill_hint(False, 'none')
    assert "load_skill('dig-deeper')" in library_agent._skill_hint(True, 'low')
    assert library_agent._skill_hint(True, 'high') == ''                                    # a good result names nothing: the catalog says when
    assert 'load_skill' not in tools.describe('customer')['next']


def test_alfred_gets_the_skills_too(dbmod):
    import asyncio
    from studio import alfred
    access.set_caller('t', {'data': True})
    offered = {t['function']['name'] for t in asyncio.run(alfred.alfred_tools(True))}
    assert {'load_skill', 'library_context', 'describe'} <= offered and not {'get_access', 'library_figure'} & offered    # only tools Alfred can call
    assert not any(n.startswith('library_') for n in (t['function']['name'] for t in asyncio.run(alfred.alfred_tools(False))))
    assert '## Skills' in alfred.system_prompt(None)[0]
    got = tools.call('load_skill', {'name': 'follow-connections'})                         # Alfred calls tools by name
    assert got['skill'] == 'follow-connections' and 'join_path' in got['instructions']
