import json, re
import pytest
from studio import db, embeddings, llm
from studio.library import jobs, scope as S, topics, vocab
from test_library_access import world, _as, _admin, MARK_A, MARK_B   # noqa: F401
from test_library_storage_jobs import _upload
from test_library_wiki import Fake, PASS, ai, _run, _run_only, _src, _wiki   # noqa: F401
from test_library_ingest import embedded   # noqa: F401

PAGE = '# Refunds\n\nYearly plans are refundable within thirty days. Monthly plans end with the billing period. The premium plan includes unlimited seats.'
DOC = b'Refund rules. Yearly plans can be cancelled within thirty days for a full refund. Monthly plans end with the billing period. The premium plan includes unlimited seats.'


def analysis(*topics_, proposals=()):
    return {'topics': list(topics_), 'vocabulary_proposals': list(proposals)}


REFUNDS = {'title': 'Refund policy', 'slug': 'refund-policy', 'action': 'create', 'existing_slug': '', 'topic_type': 'Policy', 'summary': 'Rules for cancelling and refunds.', 'aliases': ['Cancellation policy'],
           'claims': [{'claim_text': 'A yearly plan is refundable within thirty days.', 'claim_type': 'rule', 'source_quote': 'Yearly plans are refundable within thirty days'},
                      {'claim_text': 'A monthly plan ends with the billing period.', 'claim_type': 'fact', 'source_quote': 'Monthly plans end with the billing period'},
                      {'claim_text': 'Refunds are paid in cash.', 'claim_type': 'fact', 'source_quote': 'Refunds are paid in cash'}],          # the quote is not on the page: dropped
           'links': [{'target_title': 'Premium plan', 'relation_type': 'governs', 'context': 'The refund rule covers the premium plan.'}, {'target_title': 'Premium plan', 'relation_type': 'rewards', 'context': 'x'}]}
PREMIUM = {'title': 'Premium plan', 'slug': 'premium-plan', 'action': 'create', 'existing_slug': '', 'topic_type': 'Gadget', 'topic_type_fallback': 'Product', 'summary': 'The top plan.',
           'aliases': [], 'claims': [{'claim_text': 'The premium plan includes unlimited seats.', 'claim_type': 'fact', 'source_quote': 'The premium plan includes unlimited seats'}], 'links': []}


class TopicFake(Fake):
    """The analyzer returns the scripted analyses; the topic writer receives the candidate JSON and the full verified source wiki,
    may call its tools, and writes a page citing `[source: <id>]`."""
    def __init__(self, analyses, writer_tools=(), **kw):
        super().__init__([PASS], pages=[PAGE], **kw)
        self.analyses, self.searches, self.writer_inputs, self.writer_tool_results, self.surgical_inputs = list(analyses), [], [], [], []
        self.writer_tools = list(writer_tools)
        self.surgical_preamble, self.surgical_flag, self.writer_flag = '', None, None
        self.dates_settle = False          # False: the writer confirms a contradiction the analyzer suspected (flag_conflict); True: the dates settle it

    def chat_tools(self, messages, tools, run_tool, role='assistant', **kw):
        if role == 'analyzer':
            self.searches.append(json.loads(run_tool('search_topics', {'query': 'refund premium secret'})))
            a = self.analyses.pop(0) if len(self.analyses) > 1 else self.analyses[0]
            return (a if isinstance(a, str) else json.dumps(a)), 1
        if role == 'topic_writer':
            user = messages[1]['content']
            if 'Claims that are no longer attributed' in user:                                  # the surgical rewrite: drop the lines that rest on withdrawn claims
                self.surgical_inputs.append(user)
                page = user.split('Current topic page:\n\n', 1)[1].split('\n\n---\n\n', 1)[0]
                if self.surgical_flag:
                    run_tool('flag_conflict', self.surgical_flag)
                gone = re.findall(r'- claim: (.+)', user)
                gone += [f'[source: {m}]' for m in re.findall(r'^- `\[source: ([0-9a-f-]{36})\]`$', user.split('no longer exist', 1)[1], re.M)] if 'no longer exist' in user else []
                run_tool('edit_page', {'old_text': page, 'new_text': '\n'.join(l for l in page.splitlines() if not any(g in l for g in gone))})
                return self.surgical_preamble + 'done', 1
            self.writer_inputs.append(user)
            for name, args in self.writer_tools:
                self.writer_tool_results.append(json.loads(run_tool(name, args)))
            if self.writer_flag and self.writer_flag[0] in user:
                run_tool('flag_conflict', self.writer_flag[1])
            if 'WRITER_BREAKS' in user:
                raise RuntimeError('writer down')
            cand = json.loads(user.split('Topic candidate JSON:\n', 1)[1].split('\n\nVerified source wiki evidence:', 1)[0])
            sid = re.search(r'Source id: (\S+)', user).group(1)
            if 'states these statements of the existing page differently' in user and not self.dates_settle:
                said = user.split('states these statements of the existing page differently:\n\n> ', 1)[1].split('\n', 1)[0]
                run_tool('flag_conflict', {'statements': [{'statement': said, 'source_id': 'the existing page'}, {'statement': cand['claims'][0]['claim_text'], 'source_id': sid}],
                                           'reason': 'the dates do not settle it'})
            old = user.split('Existing topic page (enrich and amend this', 1)[1].split('\n\n', 1)[1].split('\n\n---', 1)[0] if 'Existing topic page' in user else ''
            keep = [l for l in old.splitlines() if l.startswith('- ')]
            facts = [f"- {c['claim_text']} `[source: {sid}]`" for c in cand['claims']]
            new = f"# {cand['title']}\n\n## Key Facts\n\n" + '\n'.join(dict.fromkeys(keep + facts)) + f"\n\n## Sources\n\n- `[source: {sid}]`\n"
            if old:                                                                             # a page that exists is edited, not returned
                assert json.loads(run_tool('edit_page', {'old_text': old, 'new_text': new}))['ok']
                return 'done', 1
            return f'Sure!\n\n{new}', 0
        return super().chat_tools(messages, tools, run_tool, role, **kw)


@pytest.fixture
def tfake(ai):
    return lambda analyses, **kw: ai(TopicFake(analyses, **kw))


def _topics(client, a):
    return {t['slug']: t for t in client.get(f'/api/library/collections/{a}/topics').json()['topics']}


def test_an_approved_source_creates_topics_with_checked_claims_and_cited_pages(client, world, tfake, embedded):
    a = world['a']['id']
    f = tfake([analysis(REFUNDS, PREMIUM)])
    _as(client, 'ann'); sid = _upload(client, a, 'refunds.md', DOC).json()['id']
    _run()
    assert _src(client, a)['wiki_status'] == 'approved' and _src(client, a)['stats']['topics']['created'] == ['refund-policy', 'premium-plan']
    ts = _topics(client, a)
    assert ts['refund-policy']['claims'] == 2 and ts['premium-plan']['topic_type'] == 'Product'                          # the claim without a real quote was dropped; the unknown type fell back
    # the writer gets the candidate AND the full verified source wiki
    assert all('Verified source wiki evidence:' in w and 'Yearly plans are refundable within thirty days' in w and 'Topic candidate JSON:' in w for w in f.writer_inputs)
    t = client.get(f'/api/library/collections/{a}/topics/refund-policy').json()
    assert t['topic']['title'] == 'Refund policy' and t['aliases'] == ['Cancellation policy', 'Refund policy'] and t['version'] == 1
    assert f'`[source: {sid}]`' in t['markdown'] and 'Sure!' not in t['markdown']                                        # sources cited, preamble stripped
    c1 = t['claims'][0]
    assert c1['n'] == 1 and c1['evidence'][0]['source'] == 'refunds.md' and c1['evidence'][0]['quote'].startswith('Yearly plans') and c1['evidence'][0]['source_id'] == sid
    assert c1['evidence'][0]['wiki_version'] == 1 and c1['evidence'][0]['wiki_chunk'] == 0 and 'thirty days' in c1['evidence'][0]['passage']    # the quote's wiki version and passage
    assert [(l['relation'], l['slug']) for l in t['links']] == [('governs', 'premium-plan'), ('related_to', 'premium-plan')]
    assert t['sources'][0]['wiki_version'] == 1
    v = client.get(f'/api/library/collections/{a}/vocabulary').json()
    assert {(p['kind'], p['name'], p['status']) for p in v['proposals']} >= {('topic_type', 'Gadget', 'pending'), ('relation_type', 'rewards', 'pending')}
    assert any(r['name'] == 'Gadget' and r['status'] == 'pending' for r in v['topic_types'])
    assert client.get(f'/api/library/collections/{a}/topics', params={'type': 'Policy'}).json()['total'] == 1
    with db.conn() as c:                                                                                                    # every layer is chunked and embedded
        tid = topics.find(a, 'refund-policy')['id']
        assert c.execute('SELECT count(*) AS n FROM library.wiki_chunk WHERE source_id=%s AND embedding IS NOT NULL', (sid,)).fetchone()['n'] >= 1
        assert c.execute('SELECT count(*) AS n FROM library.topic_chunk WHERE topic_id=%s AND version=1 AND embedding IS NOT NULL', (tid,)).fetchone()['n'] >= 1
        assert c.execute('SELECT embedding IS NOT NULL AS e FROM library.topic WHERE id=%s', (tid,)).fetchone()['e']
        assert c.execute('SELECT count(*) AS n FROM library.topic_link WHERE from_topic=%s AND embedding IS NOT NULL', (tid,)).fetchone()['n'] >= 1


def test_a_second_source_extends_a_topic_and_reading_a_source_again_keeps_claim_numbers(client, world, tfake):
    a = world['a']['id']
    ext = dict(REFUNDS, action='update', existing_slug='refund-policy', claims=[{'claim_text': 'Refund requests must be made in writing.', 'claim_type': 'rule', 'source_quote': 'Yearly plans are refundable within thirty days'}], links=[], aliases=[])
    f = tfake([analysis(REFUNDS), analysis(ext), analysis(REFUNDS)])    # the third is source one read again: it states its two claims once more
    _as(client, 'ann'); first = _upload(client, a, 'one.md', DOC).json()['id']
    _run()
    two = _upload(client, a, 'two.md', DOC + b' Requests must be made in writing.').json()['id']
    _run()
    t = client.get(f'/api/library/collections/{a}/topics/refund-policy').json()
    assert [c['n'] for c in t['claims']] == [1, 2, 3] and t['version'] == 2 and [s['name'] for s in t['sources']] == ['one.md', 'two.md']
    assert 'Existing topic page (enrich and amend this' in f.writer_inputs[-1] and 'A yearly plan is refundable' in f.writer_inputs[-1]      # the old page reaches the writer
    assert f'Source id: {two}' in f.writer_inputs[-1] and 'Verified source wiki evidence:\n\n# Refunds' in f.writer_inputs[-1]   # with the new source's full wiki
    client.post(f'/api/library/collections/{a}/sources/{first}/wiki/regenerate'); _run()                                  # read again: the same claims are re-attached, not duplicated
    t = client.get(f'/api/library/collections/{a}/topics/refund-policy').json()
    assert [c['n'] for c in t['claims']] == [1, 2, 3] and t['version'] == 3
    assert 'Claims from the previous version of this source' in f.writer_inputs[-1]                                       # the writer sees what this source used to say
    assert not f.surgical_inputs                                                                                          # it says all it said before: nothing to take out


def test_removing_a_source_withdraws_what_only_it_supported(client, world, tfake):
    a = world['a']['id']
    shared = dict(REFUNDS, claims=[REFUNDS['claims'][0]], links=[], aliases=[])
    only_two = dict(REFUNDS, action='update', existing_slug='refund-policy', claims=[REFUNDS['claims'][0], REFUNDS['claims'][1]], links=[], aliases=[])
    tfake([analysis(shared), analysis(only_two)])
    _as(client, 'ann'); one = _upload(client, a, 'one.md', DOC).json()['id']
    _run()
    two = _upload(client, a, 'two.md', DOC + b' Extra words so that the file differs.').json()['id']
    _run()
    assert client.delete(f'/api/library/collections/{a}/sources/{one}').status_code == 200
    t = client.get(f'/api/library/collections/{a}/topics/refund-policy').json()
    assert [c['n'] for c in t['claims']] == [1, 2] and t['topic']['needs_revision'] is True                                # claim 1 is still supported by 'two', so both stay
    assert client.delete(f'/api/library/collections/{a}/sources/{two}').status_code == 200
    t = client.get(f'/api/library/collections/{a}/topics/refund-policy').json()
    assert t['claims'] == [] and t['topic']['needs_revision'] is True and t['sources'] == []                                # nothing supports it any more: flagged, not silently kept


def test_a_failing_writer_still_leaves_a_page_made_from_the_candidate(client, world, tfake):
    a = world['a']['id']
    tfake([analysis(dict(REFUNDS, title='WRITER_BREAKS topic', slug='wb'))])
    _as(client, 'ann'); _upload(client, a, 'r.md', DOC)
    _run()
    t = client.get(f'/api/library/collections/{a}/topics/wb').json()
    assert t['markdown'].startswith('# WRITER_BREAKS topic') and '## Key Facts' in t['markdown'] and '- A yearly plan is refundable within thirty days. `[source: ' in t['markdown']


def test_an_unusable_analysis_falls_back_to_one_topic_from_the_page(client, world, tfake):
    a = world['a']['id']
    tfake(['no json at all'])
    _as(client, 'ann'); _upload(client, a, 'r.md', DOC)
    _run()
    s = _src(client, a)
    assert s['status'] == 'ready' and s['wiki_status'] == 'approved'
    ts = _topics(client, a)                                                                                                 # the page's title and first paragraph
    assert list(ts) == ['refunds'] and ts['refunds']['claims'] == 1


def test_a_collection_that_forbids_ai_builds_no_topics(client, world, tfake):
    a = world['a']['id']
    tfake([analysis(REFUNDS)])
    _as(client, 'ann'); client.patch(f'/api/library/collections/{a}', json={'allow_ai': False}); _upload(client, a, 'r.md', DOC)
    _run()
    assert _topics(client, a) == {}


def test_every_collection_has_its_own_vocabulary_and_only_its_manager_decides(client, world, tfake):
    a, b = world['a']['id'], world['b']['id']
    tfake([analysis(PREMIUM)])
    _as(client, 'ann'); _upload(client, a, 'r.md', DOC)
    _run()
    va = client.get(f'/api/library/collections/{a}/vocabulary').json()
    assert {r['name'] for r in va['topic_types']} >= {'Topic', 'Policy', 'Product', 'Gadget'}
    pid = next(p['id'] for p in va['proposals'] if p['name'] == 'Gadget')
    _as(client, 'bob')
    assert client.post(f'/api/library/collections/{a}/vocabulary/proposals/{pid}', json={'approve': True}).status_code == 403
    _as(client, 'ann')
    assert client.post(f'/api/library/collections/{a}/vocabulary/proposals/{pid}', json={'approve': True}).status_code == 200
    assert next(r for r in client.get(f'/api/library/collections/{a}/vocabulary').json()['topic_types'] if r['name'] == 'Gadget')['status'] == 'approved'
    assert client.post(f'/api/library/collections/{a}/vocabulary/proposals/{pid}', json={'approve': True}).status_code == 404         # already decided
    with db.conn() as c:
        assert c.execute("SELECT count(*) AS n FROM library.topic_type WHERE collection_id=%s AND name='Gadget'", (b,)).fetchone()['n'] == 0        # B never heard of it
    _admin(client)
    assert 'vocabulary_approved' in {r['action'] for r in client.get('/api/admin/audit?kind=collection').json()}


def test_topics_never_cross_collections(client, world, tfake):
    a, b = world['a']['id'], world['b']['id']
    secret = dict(PREMIUM, title=f'Secret {MARK_B}', slug='secret-b', topic_type='Product', claims=[], summary=f'The {MARK_B} summary about premium refunds')
    f = tfake([analysis(secret), analysis(REFUNDS)])
    with db.conn() as c:
        c.execute("INSERT INTO library.grant_ (collection_id, username, level) VALUES (%s,'ed','write') ON CONFLICT DO NOTHING", (b,))
    _as(client, 'ed'); _upload(client, b, f'b-{MARK_B}.md', DOC + MARK_B.encode())        # the marker on its page has a document behind it (the number check)
    _run()
    assert 'secret-b' in _topics(client, b)
    _as(client, 'ann'); _upload(client, a, 'a.md', DOC)
    _run()
    assert all(MARK_B not in json.dumps(s) for s in f.searches[1:])                                                       # the analyzer working in A never saw B's topic
    assert 'secret-b' not in _topics(client, a)
    assert client.get(f'/api/library/collections/{a}/topics/secret-b').status_code == 404
    assert topics.find(a, 'secret-b') is None and topics.search(a, 'premium refunds secret') and MARK_B not in json.dumps(topics.search(a, f'{MARK_B} premium'))
    _as(client, 'eve')
    assert client.get(f'/api/library/collections/{a}/topics').status_code == 404 and client.get(f'/api/library/collections/{b}/topics/secret-b').status_code == 404


def test_the_starter_vocabulary_is_seeded_for_new_and_older_collections(client, world):
    a = world['a']['id']
    assert len(vocab.get(a)['topic_types']) >= 15
    with db.conn() as c:
        c.execute('DELETE FROM library.topic_type WHERE collection_id=%s', (a,))
    vocab.seed_all()
    assert len(vocab.get(a)['topic_types']) >= 15


def test_the_topic_writer_reads_other_approved_source_wikis_of_its_own_collection_only(client, world, tfake):
    a, b = world['a']['id'], world['b']['id']
    with db.conn() as c:
        c.execute("INSERT INTO library.grant_ (collection_id, username, level) VALUES (%s,'ed','write') ON CONFLICT DO NOTHING", (b,))
    tfake([analysis(dict(REFUNDS, links=[]))])
    _as(client, 'ed'); other_b = _upload(client, b, 'b.md', DOC + MARK_B.encode()).json()['id']
    _as(client, 'ann'); one = _upload(client, a, 'one.md', DOC).json()['id']
    _run()
    f = tfake([analysis(dict(REFUNDS, action='update', existing_slug='refund-policy', links=[]))],
              writer_tools=[('search_source_wikis', {'query': 'yearly plans refundable'}), ('get_source_wiki', {'source_id': one}), ('get_source_wiki', {'source_id': other_b})])
    two = _upload(client, a, 'two.md', DOC + b' Second copy.').json()['id']
    _run()
    found, read_one, read_b = f.writer_tool_results[-3:]
    assert [s['source_id'] for s in found['sources']] == [one] and MARK_B not in json.dumps(found)          # the other approved wiki of A; not the current one, not B's
    assert read_one['markdown'].startswith('# Refunds') and read_one['source_id'] == one
    assert 'error' in read_b and MARK_B not in json.dumps(read_b)                                            # B's source under A's collection: not found
    assert 'already provided' in json.loads(topics.TopicWriterTools(a, two)('get_source_wiki', {'source_id': two}))['error']


def test_a_topic_the_source_no_longer_covers_is_rewritten_surgically_and_archived_when_nothing_supports_it(client, world, tfake):
    a = world['a']['id']
    f = tfake([analysis(dict(REFUNDS, links=[]), dict(PREMIUM, topic_type='Product'))])
    _as(client, 'ann'); one = _upload(client, a, 'one.md', DOC).json()['id']
    _upload(client, a, 'two.md', DOC + b' Also about premium.')
    _run()                                                                                                   # both sources feed both topics
    with db.conn() as c:
        premium = topics.find(a, 'premium-plan')['id']
        assert c.execute('SELECT count(*) AS n FROM library.topic_source WHERE topic_id=%s', (premium,)).fetchone()['n'] == 2
    tfake([analysis(dict(REFUNDS, action='update', existing_slug='refund-policy', links=[]))])
    client.post(f'/api/library/collections/{a}/sources/{one}/wiki/regenerate'); _run_only(one)               # source one is read again and no longer mentions premium
    t = client.get(f'/api/library/collections/{a}/topics/premium-plan').json()
    assert [s['name'] for s in t['sources']] == ['two.md'] and [c['n'] for c in t['claims']] == [1]          # the premium claim is shared with source two: it stays active
    two = [x for x in client.get(f'/api/library/collections/{a}/sources').json()['sources'] if x['name'] == 'two.md'][0]['id']
    client.post(f'/api/library/collections/{a}/sources/{two}/wiki/regenerate'); _run_only(two)               # now nothing mentions premium any more
    assert client.get(f'/api/library/collections/{a}/topics/premium-plan').status_code == 404                # archived (kept in the database, not served)
    with db.conn() as c:
        assert c.execute('SELECT status FROM library.topic WHERE id=%s', (premium,)).fetchone()['status'] == 'archived'
        assert c.execute("SELECT status FROM library.claim WHERE topic_id=%s", (premium,)).fetchone()['status'] == 'superseded'


def test_deleting_a_source_keeps_its_quotes_for_the_lint_pass_which_rewrites_surgically(client, world, tfake):
    a = world['a']['id']
    only_one = dict(REFUNDS, links=[], claims=[REFUNDS['claims'][1]])
    both = dict(REFUNDS, action='update', existing_slug='refund-policy', links=[], claims=[REFUNDS['claims'][0]])
    f = tfake([analysis(only_one), analysis(both)])
    _as(client, 'ann'); one = _upload(client, a, 'one.md', DOC).json()['id']
    _run()
    _upload(client, a, 'two.md', DOC + b' Another file.')
    _run()
    assert client.delete(f'/api/library/collections/{a}/sources/{one}').status_code == 200
    with db.conn() as c:                                                                                     # the quote survives with no source
        r = c.execute("SELECT cl.status, cs.source_id, cs.quote FROM library.claim cl JOIN library.claim_source cs ON cs.claim_id=cl.id WHERE cl.text='A monthly plan ends with the billing period.'").fetchone()
    assert r['status'] == 'superseded' and r['source_id'] is None and r['quote'].startswith('Monthly plans')
    _run()                                                                                                   # the lint pass (topic.revise)
    assert f.surgical_inputs and 'A monthly plan ends with the billing period.' in f.surgical_inputs[-1] and 'quote: Monthly plans' in f.surgical_inputs[-1]
    t = client.get(f'/api/library/collections/{a}/topics/refund-policy').json()
    assert 'monthly plan' not in t['markdown'].lower() and 'yearly plan' in t['markdown'].lower() and t['topic']['needs_revision'] is False


def test_the_surgical_rewrite_keeps_the_page_when_the_writer_explains_itself_first(client, world, tfake):
    """Models sometimes write a sentence about their decision before the page; the revision must still be published, without that sentence."""
    a = world['a']['id']
    only_one = dict(REFUNDS, links=[], claims=[REFUNDS['claims'][1]])
    both = dict(REFUNDS, action='update', existing_slug='refund-policy', links=[], claims=[REFUNDS['claims'][0]])
    f = tfake([analysis(only_one), analysis(both)])
    f.surgical_preamble = "The yearly-plan passage is still supported by another source, so I am leaving it unchanged.\n\n"
    _as(client, 'ann'); one = _upload(client, a, 'one.md', DOC).json()['id']
    _run()
    _upload(client, a, 'two.md', DOC + b' Another file.')
    _run()
    assert client.delete(f'/api/library/collections/{a}/sources/{one}').status_code == 200
    _run()
    assert f.surgical_inputs
    t = client.get(f'/api/library/collections/{a}/topics/refund-policy').json()
    assert t['markdown'].startswith('#') and 'leaving it unchanged' not in t['markdown'] and 'monthly plan' not in t['markdown'].lower()
    assert t['topic']['needs_revision'] is False
    with db.conn() as c:
        assert not c.execute("SELECT 1 FROM library.job WHERE kind='topic.revise' AND status='failed'").fetchone()


def test_a_page_still_citing_a_removed_source_is_revised_with_the_claims_withdrawn_before_the_last_publish(client, world, tfake):
    """A later rewrite carried over a passage from a source that has since been replaced. The lint pass names the missing source, includes the
    withdrawn claim even though it was withdrawn before the last publish, and the passage goes."""
    a = world['a']['id']
    only_one = dict(REFUNDS, links=[], claims=[REFUNDS['claims'][1]])
    both = dict(REFUNDS, action='update', existing_slug='refund-policy', links=[], claims=[REFUNDS['claims'][0]])
    f = tfake([analysis(only_one), analysis(both)])
    _as(client, 'ann'); one = _upload(client, a, 'one.md', DOC).json()['id']
    _run()
    _upload(client, a, 'two.md', DOC + b' Another file.')
    _run()
    assert client.delete(f'/api/library/collections/{a}/sources/{one}').status_code == 200
    _run()                                                                                                   # the ordinary lint pass
    t = client.get(f'/api/library/collections/{a}/topics/refund-policy').json()
    stale = t['markdown'].rstrip() + f"\n\n- Legacy: the old file said monthly plans end early. `[source: {one}]`\n"
    with db.conn() as c:                                                                                     # a later rewrite brought the old passage back
        tid = c.execute("SELECT id, collection_id FROM library.topic WHERE slug='refund-policy'").fetchone()
    topics.store_version(tid['collection_id'], tid['id'], stale, 'a later rewrite')
    n = len(f.surgical_inputs)
    assert client.post(f'/api/library/collections/{a}/topics/refund-policy/revise').status_code == 200
    _run()
    assert len(f.surgical_inputs) == n + 1
    sent = f.surgical_inputs[-1]
    assert f'- `[source: {one}]`' in sent.split('no longer exist', 1)[1]                                   # the missing source is named
    assert 'A monthly plan ends with the billing period.' in sent                                             # withdrawn before the last publish, still offered
    t = client.get(f'/api/library/collections/{a}/topics/refund-policy').json()
    assert one not in t['markdown'] and 'Legacy' not in t['markdown'] and 'yearly plan' in t['markdown'].lower()
    assert t['topic']['needs_revision'] is False


def test_a_page_whose_citations_all_exist_and_nothing_new_is_withdrawn_is_left_alone(client, world, tfake):
    a = world['a']['id']
    f = tfake([analysis(dict(REFUNDS, links=[]))])
    _as(client, 'ann'); _upload(client, a, 'one.md', DOC)
    _run()
    before = client.get(f'/api/library/collections/{a}/topics/refund-policy').json()['markdown']
    assert client.post(f'/api/library/collections/{a}/topics/refund-policy/revise').status_code == 200
    _run()
    assert not f.surgical_inputs
    assert client.get(f'/api/library/collections/{a}/topics/refund-policy').json()['markdown'] == before


FLAG = {'statements': 'one.md says refunds within thirty days; two.md says fourteen days', 'reason': 'both added the same day'}


def _conflicts(client, a, status='open'):
    return client.get(f'/api/library/collections/{a}/conflicts', params={'status': status}).json()['conflicts']


def test_the_writer_sees_when_each_source_was_added(client, world, tfake):
    a = world['a']['id']
    ext = dict(REFUNDS, action='update', existing_slug='refund-policy', links=[], aliases=[])
    f = tfake([analysis(REFUNDS), analysis(ext)])
    _as(client, 'ann'); one = _upload(client, a, 'one.md', DOC).json()['id']
    _run()
    two = _upload(client, a, 'two.md', DOC + b' More.').json()['id']
    _run()
    with db.conn() as c:
        day = {str(r['id']): r['created_at'].date().isoformat() for r in c.execute('SELECT id, created_at FROM library.source WHERE id::text = ANY(%s)', ([one, two],)).fetchall()}
    w = f.writer_inputs[-1]
    assert f'Source id: {two} (dated {day[two]}' in w                                                       # the source being written from
    assert 'with the date of each' in w and f'`[source: {one}]` dated {day[one]}' in w                 # and the sources the existing page cites
    tools = topics.TopicWriterTools(a, two)
    got = json.loads(tools('get_source_wiki', {'source_id': one}))
    assert got['dated'] == day[one] and got['markdown']
    two_says = [{'statement': 'Refunds within thirty days', 'source_id': one}, {'statement': 'Refunds within fourteen days', 'source_id': two}]
    assert json.loads(tools('flag_conflict', {'statements': two_says, 'reason': 'both added the same day'}))['ok']
    assert tools.flags == [{'statements': f'"Refunds within thirty days" `[source: {one}]` / "Refunds within fourteen days" `[source: {two}]`', 'reason': 'both added the same day'}]
    for not_one in ('', [], '[]', '[] (Placeholder not used; no conflict identified.)', [{'statement': 'Refunds within thirty days', 'source_id': one}],
                    [{'statement': 'Refunds within thirty days', 'source_id': one}, {'statement': 'refunds within  thirty days', 'source_id': two}],
                    'There is no conflict between the sources here at all'):
        assert 'error' in json.loads(tools('flag_conflict', {'statements': not_one, 'reason': 'y'})), not_one     # an empty or one-sided report is not recorded
    assert len(tools.flags) == 1


def test_a_disagreement_the_writer_cannot_settle_by_date_holds_the_update_for_a_person(client, world, tfake):
    a = world['a']['id']
    ext = dict(REFUNDS, action='update', existing_slug='refund-policy', claims=[{'claim_text': 'Refund requests must be made in writing.', 'claim_type': 'rule', 'source_quote': 'Yearly plans are refundable within thirty days'}], links=[], aliases=[])
    f = tfake([analysis(REFUNDS), analysis(ext)])
    f.writer_flag = ('Existing topic page', FLAG)                                                             # only when amending
    _as(client, 'ann'); _upload(client, a, 'one.md', DOC)
    _run()
    assert not _conflicts(client, a)
    _upload(client, a, 'two.md', DOC + b' Requests must be made in writing.')
    _run()
    [k] = _conflicts(client, a)
    assert k['kind'] == 'contradiction' and 'dates do not settle it' in k['description'] and 'fourteen days' in k['description']
    t = client.get(f'/api/library/collections/{a}/topics/refund-policy').json()
    assert t['version'] == 1 and [s['name'] for s in t['sources']] == ['one.md'] and len(t['claims']) == 2      # nothing published until a person decides
    assert client.post(f'/api/library/collections/{a}/conflicts/{k["id"]}/approve').status_code == 200
    t = client.get(f'/api/library/collections/{a}/topics/refund-policy').json()
    assert t['version'] == 2 and [s['name'] for s in t['sources']] == ['one.md', 'two.md'] and len(t['claims']) == 3


def test_a_new_topic_with_a_disagreement_waits_as_a_draft_and_disappears_when_rejected(client, world, tfake):
    a = world['a']['id']
    f = tfake([analysis(dict(REFUNDS, links=[]))])
    f.writer_flag = ('Topic candidate JSON', FLAG)
    _as(client, 'ann'); _upload(client, a, 'one.md', DOC)
    _run()
    [k] = _conflicts(client, a)
    assert 'refund-policy' not in _topics(client, a)                                                          # a draft is not served
    assert client.post(f'/api/library/collections/{a}/conflicts/{k["id"]}/reject').status_code == 200
    with db.conn() as c:
        assert not c.execute("SELECT 1 FROM library.topic WHERE slug='refund-policy'").fetchone()


def test_a_revision_that_finds_a_disagreement_is_held_instead_of_published(client, world, tfake):
    a = world['a']['id']
    only_one = dict(REFUNDS, links=[], claims=[REFUNDS['claims'][1]])
    both = dict(REFUNDS, action='update', existing_slug='refund-policy', links=[], claims=[REFUNDS['claims'][0]])
    f = tfake([analysis(only_one), analysis(both)])
    _as(client, 'ann'); one = _upload(client, a, 'one.md', DOC).json()['id']
    _run()
    _upload(client, a, 'two.md', DOC + b' Another file.')
    _run()
    before = client.get(f'/api/library/collections/{a}/topics/refund-policy').json()
    f.surgical_flag = FLAG
    assert client.delete(f'/api/library/collections/{a}/sources/{one}').status_code == 200
    _run()                                                                                                   # the lint pass
    assert f.surgical_inputs and 'with the date of each' in f.surgical_inputs[-1]
    [k] = _conflicts(client, a)
    t = client.get(f'/api/library/collections/{a}/topics/refund-policy').json()
    assert t['version'] == before['version'] and t['markdown'] == before['markdown'] and t['topic']['needs_revision'] is False
    d = client.get(f'/api/library/collections/{a}/conflicts/{k["id"]}').json()
    assert d['source'] is None and 'monthly plan' not in d['proposed'].lower()
    assert client.post(f'/api/library/collections/{a}/conflicts/{k["id"]}/approve').status_code == 200
    t = client.get(f'/api/library/collections/{a}/topics/refund-policy').json()
    assert 'monthly plan' not in t['markdown'].lower() and 'yearly plan' in t['markdown'].lower()
    with db.conn() as c:
        assert not c.execute("SELECT 1 FROM library.job WHERE kind='topic.revise' AND status='failed'").fetchone()


# ------------------------------------------------------------------ replacing a file with a new version
def _replace(client, a, sid, name, data):
    return client.post(f'/api/library/collections/{a}/sources/{sid}/replace', files={'file': (name, data, 'text/markdown')})


def test_a_replaced_file_updates_its_topics_in_place_and_withdraws_what_it_no_longer_says(client, world, tfake, monkeypatch):
    import os
    a = world['a']['id']
    f = tfake([analysis(REFUNDS, PREMIUM), analysis(dict(REFUNDS, action='update', existing_slug='refund-policy', links=[]))])
    seen = []
    def watch(messages, tools, run_tool, role='assistant', **kw):
        if role == 'analyzer':
            seen.append(messages[1]['content'])
        return f.chat_tools(messages, tools, run_tool, role, **kw)
    monkeypatch.setattr(llm, 'chat_tools', watch)
    _as(client, 'ann'); sid = _upload(client, a, 'refunds.md', DOC).json()['id']
    _run()
    before = _topics(client, a)
    assert set(before) == {'refund-policy', 'premium-plan'}
    v_before = client.get(f'/api/library/collections/{a}/topics/refund-policy').json()['version']
    with db.conn() as c:                                                                                       # first added nine days ago
        c.execute("UPDATE library.source SET created_at = now() - interval '9 days', version_at = now() - interval '9 days' WHERE id=%s", (sid,))
    import datetime
    from studio.library import topics as T
    now = datetime.datetime.now(datetime.timezone.utc)
    today, first = now.date().isoformat(), (now - datetime.timedelta(days=9)).date().isoformat()
    assert T.added_dates(a, [sid]) == {sid: first}
    r = _replace(client, a, sid, 'refunds-2026.md', DOC + b' Refunds are paid within five working days.')
    assert r.status_code == 200 and r.json() == {'id': sid, 'name': 'refunds-2026.md', 'status': 'queued'}        # the same source, under its new name
    assert T.added_dates(a, [sid]) == {sid: today}                                                             # the writers date it by its new version
    listed = next(x for x in client.get(f'/api/library/collections/{a}/sources').json()['sources'] if x['id'] == sid)
    assert listed['created_at'][:10] == first and listed['version_at'][:10] == today                          # and it still shows when it was first added
    _run()
    listed = next(x for x in client.get(f'/api/library/collections/{a}/sources').json()['sources'] if x['id'] == sid)
    assert listed['stats']['replaced_by'] == 'ann' and listed['stats']['passages'] >= 1                      # reading it again keeps who replaced it
    assert 'Its previous version fed these topics' in seen[1] and '- refund-policy: Refund policy' in seen[1] and '- premium-plan: Premium plan' in seen[1]
    assert 'previous version' not in seen[0]                                                                   # a first upload gets no such list
    after = _topics(client, a)
    t = client.get(f'/api/library/collections/{a}/topics/refund-policy').json()
    assert 'refund-policy' in after and t['version'] > v_before and [s['name'] for s in t['sources']] == ['refunds-2026.md']     # updated in place, same name
    assert 'premium-plan' not in after                                                                         # the new version no longer covers it, and nothing else does
    with db.conn() as c:
        assert c.execute("SELECT status FROM library.topic WHERE slug='premium-plan'").fetchone()['status'] == 'archived'
        assert c.execute('SELECT count(*) AS n FROM library.source WHERE collection_id=%s', (a,)).fetchone()['n'] == 1
    folder = os.path.join(os.environ['DATA_DIR'], 'library', a, sid)
    assert os.listdir(folder) == ['refunds-2026.md']                                                            # the previous file is gone from storage
    assert client.get(f'/api/library/collections/{a}/sources/{sid}/download/original').content.endswith(b'five working days.')


def test_what_a_new_version_of_a_document_no_longer_says_leaves_the_page_of_a_topic_it_still_covers(client, world, tfake):
    a = world['a']['id']
    kept, dropped = REFUNDS['claims'][0], REFUNDS['claims'][1]
    f = tfake([analysis(dict(REFUNDS, links=[])), analysis(dict(REFUNDS, action='update', existing_slug='refund-policy', claims=[kept], links=[]))])
    _as(client, 'ann'); sid = _upload(client, a, 'refunds.md', DOC).json()['id']
    _run()
    url = f'/api/library/collections/{a}/topics/refund-policy'
    assert dropped['claim_text'] in client.get(url).json()['markdown']
    assert _replace(client, a, sid, 'refunds.md', DOC + b' Second edition.').status_code == 200
    _run()
    told = f.surgical_inputs[-1]
    assert 'Its new version does not say them, or says them differently:\n\n# Refunds' in told and f"- claim: {dropped['claim_text']}" in told and f"- claim: {kept['claim_text']}" not in told        # only what the new version does not repeat
    t = client.get(url).json()
    assert dropped['claim_text'] not in t['markdown'] and kept['claim_text'] in t['markdown'] and [c['text'] for c in t['claims']] == [kept['claim_text']]


def test_replacing_is_refused_when_it_would_change_nothing_or_is_not_a_file(client, world, tfake):
    a = world['a']['id']
    tfake([analysis(REFUNDS)])
    _as(client, 'ann')
    sid = _upload(client, a, 'refunds.md', DOC).json()['id']
    other = _upload(client, a, 'other.md', b'Another document about something else entirely.').json()['id']
    r = _replace(client, a, sid, 'refunds.md', DOC)
    assert r.status_code == 409 and 'still being read' in r.json()['detail']                                   # queued: not yet
    _run()
    r = _replace(client, a, sid, 'refunds.md', DOC)
    assert r.status_code == 409 and 'same file' in r.json()['detail']
    r = _replace(client, a, sid, 'copy.md', b'Another document about something else entirely.')
    assert r.status_code == 409 and "already in the collection as 'other.md'" in r.json()['detail']
    assert _replace(client, a, sid, 'x.exe', b'MZ').status_code == 422
    assert _replace(client, a, '00000000-0000-0000-0000-000000000000', 'a.md', b'x y z').status_code == 404
    with db.conn() as c:
        c.execute("UPDATE library.source SET kind='url', url='https://example.com/p' WHERE id=%s", (other,))
    r = _replace(client, a, other, 'p.md', b'Fresh text for the page.')
    assert r.status_code == 422 and 'Refresh' in r.json()['detail']
    _as(client, 'bob')                                                                                         # a reader cannot replace
    assert _replace(client, a, sid, 'refunds.md', DOC + b' more').status_code == 403
    _as(client, 'ann')
    assert client.get(f'/api/library/collections/{a}/sources/{sid}/wiki').json()['source']['kind'] == 'file'


def _stated(page, texts):
    return not topics.unstated(page, [{'n': 1, 'text': texts[0], 'quote': '\n'.join(texts[1:])}])


def test_a_page_states_a_fact_when_its_numbers_codes_and_most_words_are_there(client):
    page = ('# Credit notes\n\nA credit note is issued within 5 business days. Accounts that are suspended get no credit note until the debt is settled.\n'
            'Reason code RC-03 covers a duplicate charge.')
    assert _stated(page, ['Suspended accounts receive no credit note until the outstanding debt is settled.'])
    assert _stated(page, ['Credit notes are issued within 5 business days.'])
    assert _stated(page, ['Credit notes are issued within five business days.'])                            # a number word is its value
    assert not _stated(page, ['Credit notes are issued within 10 business days.'])                    # a number that is not there
    assert not _stated(page, ['RC-04 covers a duplicate charge.'])                                     # nor a code
    assert not _stated(page.split('Accounts')[0], ['Suspended accounts receive no credit note until the outstanding debt is settled.'])
    assert _stated(page, ['A paraphrase that misses.', 'Accounts that are suspended get no credit note until the debt is settled'])   # its quote counts too
    lost = topics.unstated(page.split('Accounts')[0], [{'n': 8, 'text': 'Suspended accounts receive no credit note until the outstanding debt is settled.', 'quote': ''}])
    assert [c['n'] for c in lost] == [8] and topics.missing_text(lost).endswith('(8) Suspended accounts receive no credit note until the outstanding debt is settled.')


def test_the_fact_check_reads_words_in_the_collections_language(client, world, monkeypatch):
    page = '# Rimborsi\n\nGli abbonamenti annuali sono rimborsabili entro trenta giorni dal 1 marzo 2026. Le note di credito richiedono un ticket.'
    fact = 'Un abbonamento annuale è rimborsabile entro 30 giorni dal 2026-03-01.'
    monkeypatch.setattr(topics.words, 'default_language', lambda: 'italian')
    assert _stated(page, [fact])                                                                       # abbonamenti ~ abbonamento, trenta = 30, marzo = 3
    assert not _stated(page, ['Un abbonamento annuale è rimborsabile entro 60 giorni.'])
    a = world['a']['id']
    with db.conn() as c:
        c.execute("UPDATE library.collection SET language='german' WHERE id=%s", (a,))
    assert not topics.unstated('# Rückerstattung\n\nJahresabos werden einundzwanzig Tage lang erstattet.', [{'n': 1, 'text': 'Jahresabos werden 21 Tage erstattet.', 'quote': ''}], a)


def test_topic_and_wiki_passages_are_cut_again_and_claims_keep_their_wiki_passage(client, world, tfake, monkeypatch):
    from studio import config
    from studio.library import index
    a = world['a']['id']
    tfake([analysis(REFUNDS, PREMIUM)])
    _as(client, 'ann'); sid = _upload(client, a, 'refunds.md', DOC).json()['id']
    _run()
    index.recut_all()
    with db.conn() as c:
        c.execute('UPDATE library.claim_source SET wiki_chunk=99 WHERE source_id=%s', (sid,))                     # wrong on purpose: found again by the re-cut
        c.execute("UPDATE library.collection SET chunked_as='an older rule' WHERE id=%s", (a,))
    assert index.recut(a) > 0
    with db.conn() as c:
        assert c.execute('SELECT count(*) AS n FROM library.topic_chunk WHERE collection_id=%s', (a,)).fetchone()['n'] >= 2
        assert c.execute('SELECT count(*) AS n FROM library.wiki_chunk WHERE collection_id=%s', (a,)).fetchone()['n'] >= 1
        assert {r['wiki_chunk'] for r in c.execute('SELECT wiki_chunk FROM library.claim_source WHERE source_id=%s', (sid,)).fetchall()} == {0}
    t = client.get(f'/api/library/collections/{a}/topics/refund-policy').json()
    assert 'thirty days' in t['claims'][0]['evidence'][0]['passage']
