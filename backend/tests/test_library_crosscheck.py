"""A new document is compared with the topics it is not about: what it replaces there is corrected in place, and what is uncertain waits for a person."""
import datetime
import hashlib
import json

import pytest

from studio import db, embeddings, llm
from studio.library import crosscheck, topics, wiki
from test_library_access import world, _as   # noqa: F401

OLD, NEW = datetime.date(2025, 3, 1), datetime.date(2026, 1, 1)
CLUB = 'Club members ship free from 95 EUR, while other customers need an order above 140 EUR.'


def claim(text, **kw):
    return {'claim_text': text, 'claim_type': 'fact', 'source_quote': text, **kw}


def topic(title, *claims, **kw):
    return {'title': title, 'slug': topics.slugify(title), 'action': 'create', 'existing_slug': '', 'topic_type': 'Policy', 'summary': claims[0]['claim_text'], 'aliases': [], 'claims': list(claims), 'links': [], **kw}


class Models:
    """The quick look reports every pair in `suspects` [(words of the statement, words of the page's sentence)]; the second reading answers with `verdict` and `edits`."""
    def __init__(self, monkeypatch):
        self.analysis, self.suspects, self.same, self.verdict, self.edits, self.asked, self.flag = None, [], [], 'conflict', [], [], False
        monkeypatch.setattr(llm, 'available', lambda: True)
        monkeypatch.setattr(embeddings, 'available', lambda: False)
        monkeypatch.setattr(llm, 'chat', self.chat)
        monkeypatch.setattr(topics, 'analyze', lambda cid, md, title, previous=None: self.analysis)
        monkeypatch.setattr(topics, 'write_topic_markdown', self.write)

    def write(self, cid, sid, t, source_md, existing='', **kw):
        gone = [x for k in ('replaced', 'outdated') for x in kw.get(k) or []]
        old = [l for l in existing.splitlines() if l.startswith('- ') and not any(g in l for g in gone)]
        self.suspect = kw.get('suspect')
        if self.suspect and self.flag:
            kw['flags'].append({'statements': self.suspect['text'], 'reason': ''})
        return f"# {t['title']}\n\n" + '\n'.join(old + [f"- {c['text']} `[source: {sid}]`" for c in t['claims'] if not any(c['text'] in l for l in old)])

    def chat(self, messages, role='assistant', **kw):
        system, user = messages[0]['content'], messages[1]['content']
        if system.startswith('You check new statements'):
            self.asked.append('look')
            st, ps = user.split('\n\nPassages:\n\n')
            st, ps = st.split('\n')[1:], ps.split('\n\n[')

            def pairs(wanted):
                return [{'statement': i + 1, 'passage': j + 1, 'sentence': next(l for l in p.splitlines() if b in l)}
                        for a, b in wanted for i, s in enumerate(st) if a in s for j, p in enumerate(ps) if b in p]
            return json.dumps({'differs': pairs(self.suspects), 'same': pairs(self.same)})
        if system.startswith('A document was added'):
            self.asked.append(user)
            n = len(user.split('Suspicions:\n')[1].split('\n'))
            return json.dumps({'checks': [{'suspicion': i + 1, 'verdict': self.verdict} for i in range(n)], 'edits': [{'suspicion': 1, 'old': o, 'new': w} for o, w in self.edits]})
        return '{}'


@pytest.fixture
def models(client, world, monkeypatch):
    m = Models(monkeypatch)
    m.cid = world['a']['id']
    return m


def add(m, day, *ts):
    """A document of that day, already approved, goes through the topic stage. -> (its id, the result)"""
    text = '\n'.join(c['source_quote'] for t in ts for c in t['claims'])
    with db.conn() as c:
        sid = c.execute("INSERT INTO library.source (collection_id,name,sha256,storage_key,status,wiki_status,doc_date) VALUES (%s,%s,%s,'x','ready','approved',%s) RETURNING id",
                        (m.cid, f'{day}.md', hashlib.sha256((text + str(day)).encode()).hexdigest(), day)).fetchone()['id']
    ver = wiki.save_version(m.cid, sid, text, 'written')
    with db.conn() as c:
        c.execute("UPDATE library.source SET stats=jsonb_build_object('date_read', %s::text) WHERE id=%s", (str(ver), sid))
    return sid, again(m, sid, text, *ts)


def again(m, sid, text, *ts):
    m.analysis = {'topics': list(ts)}
    return topics.run(m.cid, sid, text, 'A document')


def page(m, slug):
    return topics.current_markdown(topics.find(m.cid, slug)['id'])


def facts(m, slug, status='active'):
    with db.conn() as c:
        return [r['text'] for r in c.execute('SELECT text FROM library.claim WHERE topic_id=%s AND status=%s ORDER BY n', (topics.find(m.cid, slug, drafts=True)['id'], status)).fetchall()]


def held(m):
    with db.conn() as c:
        return c.execute("SELECT k.*, t.slug FROM library.topic_conflict k JOIN library.topic t ON t.id=k.topic_id WHERE k.collection_id=%s AND k.status='open' ORDER BY k.id", (m.cid,)).fetchall()


def base(m):
    return add(m, OLD, topic('Shipping', claim('Orders above 140 EUR ship free.')), topic('Club', claim(CLUB), claim('The club costs 29 EUR per year.')))[0]


SHIPPING = topic('Shipping', claim('Orders above 160 EUR ship free.', replaces_fact='1'), action='update', existing_slug='shipping')


def test_a_fact_replaced_on_its_topic_is_corrected_on_the_others_in_place(models):
    first = base(models)
    before = page(models, 'club')
    models.edits = [('other customers need an order above 140 EUR', 'other customers need an order above 160 EUR')]
    sid, r = add(models, NEW, SHIPPING)                                                  # the quick look reports nothing: the replaced value is looked for anyway
    assert r['corrected'] == ['club'] and r['updated'] == ['shipping', 'club'] and not held(models)
    after = page(models, 'club')
    assert '95 EUR, while other customers need an order above 160 EUR' in after and 'above 140' not in after
    assert [l for l in after.splitlines() if 'above' not in l] == [l for l in before.splitlines() if 'above' not in l]         # nothing else on the page moved
    line = next(l for l in after.splitlines() if '160' in l)
    assert str(first) in line and str(sid) in line                                       # the sentence cites both documents
    assert CLUB.replace('140', '160') in facts(models, 'club') and facts(models, 'club', 'superseded') == [CLUB]
    assert 'above 140' not in topics.find(models.cid, 'club')['summary']
    assert '160' in page(models, 'shipping')


def test_reading_the_document_again_keeps_the_correction(models):
    base(models)
    models.edits = [('above 140 EUR', 'above 160 EUR')]
    sid, _ = add(models, NEW, SHIPPING)
    models.same = [('160', 'above 160')]
    again(models, sid, 'Orders above 160 EUR ship free.', SHIPPING)
    assert 'above 160 EUR' in page(models, 'club') and any('160' in f for f in facts(models, 'club'))


def test_another_case_is_not_a_contradiction(models):
    base(models)
    before = page(models, 'shipping')
    models.suspects, models.verdict = [('reseller', 'Orders above 140')], 'no_conflict'
    models.edits = [('Orders above 140 EUR ship free.', 'Orders above 900 EUR ship free.')]
    _, r = add(models, NEW, topic('Reseller terms', claim('A reseller ships free above 900 EUR.')))
    assert page(models, 'shipping') == before and r['corrected'] == [] and not held(models)                  # edits without a confirmed conflict count for nothing


def test_what_cannot_be_confirmed_or_applied_waits_for_a_person(models):
    base(models)
    before = page(models, 'club')
    for verdict, edits in (('unsure', [('above 140 EUR', 'above 160 EUR')]),              # the model could not tell
                           ('conflict', []),                                              # no correction given
                           ('conflict', [('above 140 EUR', 'above 170 EUR')]),            # a number no text has
                           ('conflict', [('a sentence the page does not have', 'x')]),
                           ('conflict', [('95 EUR, while other customers need an order above 140 EUR', '95 EUR')])):
        models.verdict, models.edits = verdict, edits
        models.suspects = [('160', 'above 140')]
        _, r = add(models, NEW, topic('Notice', claim('Orders above 160 EUR ship free.')))
        ks = [k for k in held(models) if k['slug'] == 'club']
        assert len(ks) == 1 and ks[0]['kind'] == 'contradiction' and 'above 140 EUR' in ks[0]['description'] and 'above 160 EUR' in ks[0]['description'], (verdict, edits)
        assert page(models, 'club') == before and facts(models, 'club')[0] == CLUB
        with db.conn() as c:                                                             # next case
            c.execute('DELETE FROM library.source WHERE collection_id=%s AND doc_date=%s', (models.cid, NEW))
            c.execute('DELETE FROM library.topic_conflict WHERE collection_id=%s', (models.cid,))
            c.execute("DELETE FROM library.topic WHERE collection_id=%s AND slug LIKE 'notice%%'", (models.cid,))
            c.execute("UPDATE library.claim SET status='rejected' WHERE collection_id=%s AND status='pending'", (models.cid,))


def test_approving_a_held_correction_publishes_it(models):
    base(models)
    models.suspects, models.verdict, models.edits = [('160', 'above 140')], 'unsure', [('above 140 EUR', 'above 160 EUR')]
    add(models, NEW, topic('Notice', claim('Orders above 160 EUR ship free.')))
    k = next(k for k in held(models) if k['slug'] == 'club')
    topics.approve(models.cid, k['id'], 'ann')
    assert 'above 160 EUR' in page(models, 'club') and 'above 140' not in page(models, 'club')
    assert CLUB in facts(models, 'club', 'superseded') and any('160' in f for f in facts(models, 'club'))


def test_an_older_document_does_not_bring_back_what_was_replaced(models):
    base(models)
    before = page(models, 'shipping')
    models.suspects = [('120', 'Orders above 140')]
    _, r = add(models, datetime.date(2024, 1, 1), topic('Handbook', claim('Orders above 120 EUR ship free.'), claim('Tools are checked every 12 months.')))
    assert page(models, 'shipping') == before and r['corrected'] == []
    assert 'above 120' not in page(models, 'handbook') and facts(models, 'handbook', 'superseded') == ['Orders above 120 EUR ship free.']


def test_the_same_date_is_left_to_the_writer_who_can_hold_the_page(models):
    base(models)
    models.suspects, models.flag = [('150', 'Orders above 140')], True
    _, r = add(models, OLD + datetime.timedelta(0), topic('Flyer', claim('Orders above 150 EUR ship free.')))
    assert 'Orders above 140 EUR' in models.suspect['text'] and 'Shipping' in models.suspect['text']
    assert r['held'] == ['flyer'] and '140' in page(models, 'shipping')


def test_a_new_topic_whose_facts_another_topic_already_states_is_held_as_a_duplicate(models):
    base(models)
    models.same = [('29 EUR', '29 EUR'), ('95 EUR', '95 EUR')]
    _, r = add(models, NEW, topic('Club history', claim('It costs 29 EUR per year.'), claim('Members ship free from 95 EUR.'), claim('It began in a garage.')))
    assert not held(models)                                                              # a third of it is new: a subject of its own
    _, r = add(models, NEW, topic('Membership scheme', claim('It costs 29 EUR per year.'), claim('Members ship free from 95 EUR.')))
    k = held(models)[0]
    assert r['held'] == ['membership-scheme'] and k['kind'] == 'duplicate_topic' and k['duplicate_of'] == topics.find(models.cid, 'club')['id'] and '2 of the 2' in k['description']


def test_a_failing_check_leaves_the_update_as_it_always_was(models, monkeypatch):
    base(models)
    monkeypatch.setattr(llm, 'chat', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('down')))
    _, r = add(models, NEW, SHIPPING)
    assert r['updated'] == ['shipping'] and '160' in page(models, 'shipping')


def test_edits_find_their_text_with_its_bold_and_citations_and_refuse_new_numbers(client):
    sid, other = '2' * 8 + '-2222-2222-2222-' + '2' * 12, '1' * 8 + '-1111-1111-1111-' + '1' * 12
    md = f'## Terms\n\n- **Window:** 37 days `[source: {other}]` after delivery.\n| Who | Days |\n| Seller | 37 days |\n- Other line.'
    out, made, ok = crosscheck.apply_edits(md, [('Window: 37 days after delivery.', 'Window: 45 days after delivery.', 'within 45 days'), ('| Seller | 37 days |', '| Seller | 45 days |', 'within 45 days')], sid)
    assert ok and len(made) == 2 and '37 days' not in out.replace(other, '') and out.count(sid) == 2 and other in out and out.endswith('- Other line.')
    assert crosscheck.apply_edits(md, [('37 days |', '50 days |', 'within 45 days')], sid) == (md, [], False)


def test_the_summary_follows_the_page(client):
    assert crosscheck.corrected_summary('Returns take 37 days. Labels cost 6 EUR.', [('in 37 days', 'in 45 days')]) == 'Returns take 45 days. Labels cost 6 EUR.'
    assert crosscheck.corrected_summary('Free. It takes 37 days.', [('in 37 days', 'without a limit')]) == 'Free.'                    # no one value takes its place


def test_the_list_of_sources_is_not_corrected(client):
    sid = '2' * 8 + '-2222-2222-2222-' + '2' * 12
    md = '# T\n\n- The battery is covered for 26 months.\n\n## Sources\n\n- Warranty, published 7 April 2025 (battery coverage of 26 months)\n'
    out, made, ok = crosscheck.apply_edits(md, [('covered for 26 months', 'covered for 32 months', '32 months'), ('battery coverage of 26 months', 'battery coverage of 32 months', '32 months')], sid)
    assert ok and len(made) == 1 and 'covered for 32 months' in out and out.endswith('(battery coverage of 26 months)\n')
    assert crosscheck.body('# T\n\n## Sources\n\na\n\n## After\n\nb')[1] == ''                # only as the last section


def test_a_difference_whose_correction_changes_nothing_is_not_one(models):
    base(models)
    models.suspects, models.edits = [('140', 'above 140')], [('above 140 EUR', 'above **140 EUR**')]
    add(models, NEW, topic('Notice', claim('Orders above 140 EUR ship free.')))
    assert not held(models)


def test_a_fact_the_analyzer_did_not_see_replaced_on_the_topic_it_updates(models):
    base(models)
    models.suspects, models.edits = [('160', 'above 140')], [('above 140 EUR', 'above 160 EUR')]
    add(models, NEW, topic('Shipping', claim('Orders above 160 EUR ship free.'), action='update', existing_slug='shipping'))      # no replaces_fact
    assert facts(models, 'shipping') == ['Orders above 160 EUR ship free.'] and '140' in facts(models, 'shipping', 'superseded')[0]
    models.suspects, models.edits = [('120', 'above 160')], [('above 160 EUR', 'above 120 EUR')]
    add(models, datetime.date(2024, 1, 1), topic('Shipping', claim('Orders above 120 EUR ship free.'), claim('Parcels leave at noon.'), action='update', existing_slug='shipping'))
    assert 'above 120' not in page(models, 'shipping') and 'noon' in page(models, 'shipping') and not held(models)                    # older: history, not a missing fact


def test_a_document_that_updates_both_topics_replaces_the_fact_on_each(models):
    base(models)
    models.suspects, models.edits = [('160', 'above 140')], [('other customers need an order above 140 EUR', 'other customers need an order above 160 EUR')]
    add(models, NEW, SHIPPING, topic('Club', claim('The club has a newsletter.'), action='update', existing_slug='club'))
    assert not held(models) and CLUB.replace('140', '160') in facts(models, 'club') and facts(models, 'club', 'superseded') == [CLUB]
    assert 'above 140' not in page(models, 'club') and '29 EUR' in page(models, 'club')


def test_a_doubt_about_a_statement_that_repeats_the_pages_values_holds_nothing(models):
    base(models)
    models.suspects, models.verdict = [('95', 'Orders above 140')], 'unsure'
    add(models, NEW, topic('Notice', claim('Members ship free from 95 EUR, others above 140 EUR.')))
    assert not held(models)


def test_a_replaced_value_left_elsewhere_on_the_page_is_noticed(client):
    made = [('within the first 26 months', 'within the first 32 months')]
    assert crosscheck.left_behind('# B\n\nCovered within the first 32 months.\n\nAfter the 26-month period a battery costs 300 EUR.', made) == ['26 months']
    assert not crosscheck.left_behind('# B\n\nCovered within the first 32 months. It weighs 26 kg and lasts 126 months.\n\n## Sources\n\n- Warranty (26 months)', made)


def test_a_value_the_corrected_sentence_keeps_is_not_taken_for_a_replaced_one(models, monkeypatch):
    """One sentence states two values and only one changed. No fact is known behind it, so the sentence itself is what was replaced."""
    base(models)
    with db.conn() as c:
        c.execute("UPDATE library.claim SET status='superseded' WHERE collection_id=%s AND text=%s", (models.cid, CLUB))
    models.suspects, models.edits = [('160', 'above 140')], [('other customers need an order above 140 EUR', 'other customers need an order above 160 EUR')]
    monkeypatch.setattr(topics, 'write_topic_markdown', lambda cid, sid, t, source_md, existing='', **kw:
                        existing.replace('140', '160') + ''.join(f"\n- {c['text']}" for c in t['claims']))
    update = topic('Club', claim('The club has a newsletter.'), action='update', existing_slug='club')
    add(models, NEW, SHIPPING, update)
    assert not [(k['slug'], k['description']) for k in held(models)] and '95 EUR' in page(models, 'club') and '140 EUR' not in page(models, 'club')


def test_a_replaced_value_is_still_noticed_next_to_one_that_stays(client):
    gone, now = [CLUB], [CLUB.replace('140', '160')]
    assert crosscheck.still_stated('# C\n\nFree from 95 EUR for members, 160 EUR for others.', gone, now) == []
    assert crosscheck.still_stated('# C\n\nFree from 95 EUR for members, 140 EUR for others.', gone, now) == ['140 EUR']


def test_a_doubt_about_a_topic_the_document_updates_holds_that_update(models):
    base(models)
    before = page(models, 'club')
    models.suspects, models.verdict = [('160', 'above 140')], 'unsure'
    add(models, NEW, SHIPPING, topic('Club', claim('The club has a newsletter.'), action='update', existing_slug='club'))
    ks = held(models)
    assert [k['slug'] for k in ks] == ['club'] and 'above 140 EUR' in ks[0]['description'] and 'above 160 EUR' in ks[0]['description']
    assert page(models, 'club') == before and 'above 160' in page(models, 'shipping')


def test_a_page_that_keeps_a_replaced_value_is_corrected_once_more_then_held(models, monkeypatch):
    base(models)
    told = []

    def write(cid, sid, t, source_md, existing='', **kw):
        told.append(kw.get('stale'))
        return f"# {t['title']}\n\n- Orders above 160 EUR ship free.\n- The club page says others need 140 EUR." if len(told) < times else f"# {t['title']}\n\n- Orders above 160 EUR ship free."
    monkeypatch.setattr(topics, 'write_topic_markdown', write)
    times = 2
    add(models, NEW, SHIPPING)
    assert told == [None, ['140 EUR']] and not [k for k in held(models) if k['slug'] == 'shipping'] and '140 EUR' not in page(models, 'shipping')
    with db.conn() as c:
        c.execute("DELETE FROM library.topic WHERE collection_id=%s", (models.cid,))
    told.clear(); times = 0
    add(models, OLD, topic('Shipping', claim('Orders above 140 EUR ship free.')))
    told.clear(); times = 9
    add(models, NEW + datetime.timedelta(1), SHIPPING)
    assert len(told) == 2 and '140 EUR' in held(models)[0]['description']


def test_a_value_another_fact_states_is_not_outdated(client):
    md = '# R\n\nPrivate customers have 45 days, resellers 37 days. In force since 10 March 2025.'
    assert crosscheck.still_stated(md, ['Returns within 37 days, from 10 March 2025.'], ['Resellers have 37 days.']) == []
    assert crosscheck.still_stated(md, ['Returns within 37 days.'], ['Private customers have 45 days.']) == ['37 days']


def test_every_passage_naming_the_code_of_a_fact_is_compared(models, monkeypatch):
    """A table row that names the setting is found after passages that only sound alike: here no place is left for the closest ones."""
    monkeypatch.setattr(crosscheck, 'PASSAGES_PER_CLAIM', 0)
    add(models, OLD, topic('Settings', claim('| LOG_SIZE_LIMIT | 8000 | other |')),
        *[topic(f'Log notes {w}', claim(f'The log keeps answers up to a size by default, see {w}.')) for w in ('audit', 'export', 'backup', 'search', 'review')])
    models.suspects, models.edits = [('LOG_SIZE_LIMIT', '8000')], [('| LOG_SIZE_LIMIT | 8000 |', '| LOG_SIZE_LIMIT | 2000 |')]
    add(models, NEW, topic('Notice', claim('The log keeps answers up to a size of 2000 by default (LOG_SIZE_LIMIT is 2000).')))
    assert '| LOG_SIZE_LIMIT | 2000 |' in page(models, 'settings') and '8000' not in ' '.join(facts(models, 'settings'))


def test_what_the_previous_version_said_is_reviewed_also_when_no_fact_records_it(models, monkeypatch):
    """The facts of a topic are a selection: the page may state more of its document than they do."""
    told = []
    monkeypatch.setattr(topics, 'surgical_rewrite', lambda cid, md, old, *a, **kw: told.append([x['text'] for x in old]) or md)
    write = models.write
    monkeypatch.setattr(topics, 'write_topic_markdown', lambda cid, sid, t, source_md, existing='', **kw:
                        write(cid, sid, t, source_md, existing, **kw) + ('' if existing else '\n- A parcel over 30 kg needs a pallet.'))
    with db.conn() as c:
        sid = c.execute("INSERT INTO library.source (collection_id,name,sha256,storage_key,status,wiki_status,doc_date,stats) VALUES (%s,'s.md','s','x','ready','approved',%s,'{}') RETURNING id", (models.cid, OLD)).fetchone()['id']

    def version(*lines):
        text = '# Shipping\n\n' + '\n'.join(f'- {l}' for l in lines)
        ver = wiki.save_version(models.cid, sid, text, 'written')
        with db.conn() as c:
            c.execute("UPDATE library.source SET stats=jsonb_build_object('date_read', %s::text) WHERE id=%s", (str(ver), sid))
        return text
    free, pallet, depot = 'Orders above 140 EUR ship free.', 'A parcel over 30 kg needs a pallet.', 'Our depot moved to Utrecht.'
    again(models, sid, version(free, pallet, depot), topic('Shipping', claim(free)))
    assert pallet in page(models, 'shipping') and facts(models, 'shipping') == [free]
    again(models, sid, version(free, depot), topic('Shipping', claim(free), action='update', existing_slug='shipping'))
    assert told == [[pallet]]                                                            # not what is repeated, nor what the page never said


def test_a_statement_is_still_said_only_when_its_sentence_is_in_the_new_version(monkeypatch):
    statements = [{'text': t} for t in ('Returns within 45 days.', 'Sale items are excluded.', 'Open daily.', 'Closed on Sundays.')]
    answer = {'statements': [{'statement': 1, 'sentence': 'You have 45 days to return it.', 'verdict': 'same'}, {'statement': 2, 'sentence': 'Sale items are never taken back.', 'verdict': 'same'},
                             {'statement': 3, 'sentence': 'We open on weekdays.', 'verdict': 'changed'}]}
    monkeypatch.setattr(llm, 'chat', lambda *a, **kw: json.dumps(answer))
    document = '# Returns\n\nYou have **45 days** to return it.\n\nWe open on weekdays.'
    assert [s['text'] for s in crosscheck.no_longer_said(statements, document)] == ['Sale items are excluded.', 'Open daily.', 'Closed on Sundays.']    # invented, changed, no answer
    monkeypatch.setattr(llm, 'chat', lambda *a, **kw: 'no idea')
    assert crosscheck.no_longer_said(statements, document) == statements


def test_what_the_page_still_says_gets_one_more_pass(monkeypatch):
    said = {'doc': 'Returns within 45 days.', 'told': []}
    monkeypatch.setattr(crosscheck, 'no_longer_said', lambda st, text: [s for s in st if s['text'] not in text])

    def edit(md, task, user, *a, **kw):
        said['told'].append(user.split('must be reviewed:')[1].split('---')[0])
        return md.replace('A gone. ' if len(said['told']) == 1 else 'B gone. ', '')
    monkeypatch.setattr(topics.editing, 'edit', edit)
    page = '# T\n\nReturns within 45 days. A gone. B gone. '
    st = [{'text': t} for t in ('Returns within 45 days.', 'A gone.', 'B gone.')]
    out = topics.surgical_rewrite('0' * 8 + '-0000-0000-0000-' + '0' * 12, page, st, None, now_says=said['doc'])
    assert 'gone' not in out and len(said['told']) == 2 and 'Returns' not in said['told'][0] and 'A gone' not in said['told'][1]


def test_two_statements_of_one_source_are_no_disagreement_between_sources():
    a, b = '1' * 8 + '-0000-0000-0000-' + '0' * 12, '2' * 8 + '-0000-0000-0000-' + '0' * 12
    two = lambda x, y: topics.conflict_statements([{'statement': 'Returns within 37 days.', 'source_id': x}, {'statement': 'Returns within 45 days.', 'source_id': y}])
    assert two(a, a) == '' and two(a, b)
