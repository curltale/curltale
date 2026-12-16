"""The amendment writer corrects a source page with exact edits (edit_page), never by writing the page again: what it does not touch cannot be lost.
The cases come from real corrections that dropped half a changelog, the 0.2.x notes and a page's opening, while fixing one sentence."""
import json
from studio import llm
from studio.library import editing, wiki

CHANGELOG = '\n\n'.join(f'## [0.{m}.{p}] - 2026-12-{10 + p:02d}\n\n### Added\n\n- Feature {m}.{p} does one thing for release 0.{m}.{p}.\n\n### Changed\n\n- Setting {m}{p} now defaults to {p}.'
                        for m in (6, 5, 4) for p in (3, 2, 1, 0))
FLAGGED = '- Feature 4.0 does one thing for release 0.4.0.'


def test_an_edit_replaces_exactly_one_place():
    e = editing.PageEditor('# T\n\nA cat sat.\n\nA dog ran.')
    assert json.loads(e({'old_text': 'A dog ran.', 'new_text': 'A dog walked.'}))['ok']
    assert e.markdown == '# T\n\nA cat sat.\n\nA dog walked.' and e.applied == 1


def test_an_edit_that_is_ambiguous_or_absent_is_refused_and_changes_nothing():
    e = editing.PageEditor('# T\n\nA cat sat. A cat sat.')
    assert 'appears 2 times' in json.loads(e({'old_text': 'A cat sat.', 'new_text': 'x'}))['error']
    assert 'not on the page' in json.loads(e({'old_text': 'A bird flew.', 'new_text': 'x'}))['error']
    assert 'empty' in json.loads(e({'old_text': '  ', 'new_text': 'x'}))['error']
    assert e.markdown == '# T\n\nA cat sat. A cat sat.' and e.applied == 0


def test_an_edit_matches_across_other_spacing_and_line_breaks():
    e = editing.PageEditor('# T\n\nYearly plans are\nrefundable   within thirty days.')
    assert json.loads(e({'old_text': 'Yearly plans are refundable within thirty days.', 'new_text': 'Yearly plans are fully refundable within thirty days.'}))['ok']
    assert e.markdown == '# T\n\nYearly plans are fully refundable within thirty days.'


def test_delete_and_insert():
    e = editing.PageEditor('# T\n\n## Real\n\nTrue fact.\n\n## Invented\n\nMade up.\n\n## Last\n\nEnd.')
    e({'old_text': '## Invented\n\nMade up.\n\n', 'new_text': ''})                      # an unsupported section removed whole
    e({'old_text': 'True fact.', 'new_text': 'True fact.\n\nA missing fact from the document.'})     # a missing fact added after its place
    assert e.markdown == '# T\n\n## Real\n\nTrue fact.\n\nA missing fact from the document.\n\n## Last\n\nEnd.'


def _fixer(edits, final_text='done'):
    def chat_tools(messages, tools, run_tool, role='assistant', **kw):
        assert 'edit_page' in {t['function']['name'] for t in tools}
        for old, new in edits:
            run_tool('edit_page', {'old_text': old, 'new_text': new})
        return final_text, len(edits)
    return chat_tools


def test_a_correction_changes_only_the_flagged_text_however_long_the_page(monkeypatch):
    """Today's changelog: one sentence in 0.4.0 flagged; the correction must not touch 0.6.x-0.4.1 (it once dropped them all)."""
    page = '# Changelog\n\n' + CHANGELOG
    monkeypatch.setattr(llm, 'chat_tools', _fixer([(FLAGGED, '- Feature 4.0 does one thing, only for release 0.4.0.')]))
    out = wiki.amend(lambda n, a: '{}', page, [{'wiki_text': FLAGGED, 'type': 'MISSING_QUALIFIER'}])
    assert out == page.replace(FLAGGED, '- Feature 4.0 does one thing, only for release 0.4.0.')
    assert out.count('### Added') == 12 and '## [0.6.3]' in out and '# Changelog' in out


def test_what_the_writer_says_at_the_end_is_not_the_page(monkeypatch):
    """A model that writes a page out anyway (shortened, as a long rewrite can be) does not replace the page."""
    page = '# Changelog\n\n' + CHANGELOG
    monkeypatch.setattr(llm, 'chat_tools', _fixer([], final_text='## [0.4.0] - 2026-12-10\n\n### Added\n\n- only the tail'))
    assert wiki.amend(lambda n, a: '{}', page, [{'wiki_text': FLAGGED}]) == page


def test_a_round_without_edits_saves_no_version_and_checks_the_same_page_again(monkeypatch):
    saved, checks = [], []
    monkeypatch.setattr(wiki, 'write', lambda text, title, parts: '# T\n\nA fact.')
    monkeypatch.setattr(wiki, 'save_version', lambda cid, sid, md, origin, user=None: saved.append(origin) or len(saved))
    monkeypatch.setattr(wiki, 'save_check', lambda *a: None)
    monkeypatch.setattr(wiki, 'SourceTools', lambda cid, sid: None)
    verdicts = iter([('FAIL', [{'wiki_text': 'A fact.'}], 0), ('PASS', [], 0)])
    monkeypatch.setattr(wiki, 'check', lambda tools, md, whole=None: checks.append(md) or next(verdicts))
    monkeypatch.setattr(wiki, 'amend', lambda tools, md, spans: md)                       # the writer made no edit
    assert wiki.run('c', 's', 'A fact.', 'T', []) == 'approved'
    assert saved == ['written'] and checks == ['# T\n\nA fact.', '# T\n\nA fact.']


def test_the_checker_is_asked_for_coverage_and_the_writer_to_edit():
    v, a = wiki.prompt('verifier'), wiki.prompt('amend')
    assert '## Coverage' in v and 'leaves out entirely' in v and 'leaves out entirely' in wiki.REVIEW
    how = editing.HOW.read_text()
    assert 'edit_page' in a and 'edit_page' in how and 'Do not write the page out' in how and 'complete corrected Markdown page' not in a


def test_every_change_of_an_existing_page_uses_the_same_instructions_and_tool(monkeypatch, client):
    """A source page, a topic page and a topic whose source is gone: one editor. What a model says at the end is never the page."""
    from studio.library import topics
    page, seen = '# T\n\n- One fact.\n- Other fact.', []

    def chat_tools(messages, tools, run_tool, role='assistant', **kw):
        seen.append(messages[0]['content'])
        assert [t['function']['name'] for t in tools].count('edit_page') == 1
        run_tool('edit_page', {'old_text': '- One fact.', 'new_text': '- One better fact.'})
        return '# T\n\nall else forgotten', 1
    monkeypatch.setattr(llm, 'chat_tools', chat_tools)
    cid, want = '0' * 8 + '-0000-0000-0000-' + '0' * 12, page.replace('One fact', 'One better fact')
    cand = {'title': 'T', 'slug': 't', 'topic_type': 'Topic', 'summary': '', 'aliases': [], 'claims': [], 'links': []}
    assert wiki.amend(lambda n, a: '{}', page, [{'wiki_text': 'One fact.'}]) == want
    assert topics.write_topic_markdown(cid, None, cand, 'One better fact.', page) == want
    assert topics.surgical_rewrite(cid, page, [{'text': 'One fact.'}]) == want
    assert all(x.endswith(editing.HOW.read_text()) for x in seen) and '{{' not in seen[1]


def test_a_page_read_while_it_is_changed_shows_the_edits_so_far(monkeypatch):
    read = []

    def chat_tools(messages, tools, run_tool, role='assistant', **kw):
        run_tool('edit_page', {'old_text': 'One fact.', 'new_text': 'One better fact.'})
        read.extend(json.loads(run_tool('get_topic', {'slug': s})) for s in ('t', 'other'))
        return 'done', 3
    monkeypatch.setattr(llm, 'chat_tools', chat_tools)
    stored = {'t': '# T\n\nOne fact.', 'other': '# Other\n\nOne fact.'}
    editing.edit(stored['t'], 'task', 'user', [], lambda name, args: json.dumps({'slug': args['slug'], 'markdown': stored[args['slug']], 'facts': [1]}), 'topic_writer')
    assert read[0]['markdown'] == '# T\n\nOne better fact.' and 'facts' not in read[0]
    assert read[1]['markdown'] == stored['other'] and read[1]['facts'] == [1]
