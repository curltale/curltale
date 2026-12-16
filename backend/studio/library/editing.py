"""The one way a page that exists is changed: exact edits, applied here. The model never writes the page out again, so what it does not touch
cannot be lost or reworded. Source pages (wiki.amend), topic pages (topics.write_topic_markdown, topics.surgical_rewrite) and the corrections on
other topics (crosscheck.apply_edits) all go through it. Only a new page is written whole."""
import json
import re
from pathlib import Path

from .. import llm

HOW = Path(__file__).parent / 'prompts' / 'editing.md'
MARK = re.compile(r'\s*`?\[source:[^\]]*\]`?')                                         # a citation, with the space before it
TOOL = {'type': 'function', 'function': {
    'name': 'edit_page',
    'description': 'Change the page: replace old_text, which must appear exactly once on the current page, with new_text. An empty new_text deletes old_text. '
                   'To add text, quote the text it should follow as old_text and repeat it at the start of new_text. One call per change; nothing else on the page changes.',
    'parameters': {'type': 'object', 'properties': {'old_text': {'type': 'string', 'description': 'Exact text of the current page, copied with its Markdown; long enough to appear only once.'},
                                                    'new_text': {'type': 'string', 'description': 'The text that replaces it; empty to delete it.'}},
                   'required': ['old_text', 'new_text']}}}


def locate(page, old):
    """Where a quoted text stands on a page: exactly, else the same words with other spacing or line breaks -> [(start, end)]"""
    if not old.strip():
        return []
    return [m.span() for m in re.finditer(re.escape(old), page)] or [m.span() for m in re.finditer(r'\s+'.join(re.escape(w) for w in old.split()), page)]


def locate_unmarked(page, old):
    """The text of a page, on one line, that says `old` when its bold and its citations are left out -> the text as it stands on the page, or None."""
    words = MARK.sub(' ', old).replace('**', ' ').split()
    m = words and re.search(r'(?:\*\*)?' + r'(?:\s|\*\*|`?\[source:[^\]]*\]`?)+'.join(re.escape(w) for w in words) + r'(?:\*\*)?', page)
    return m.group(0) if m and '\n' not in m.group(0) and m.group(0).count('**') % 2 == 0 else None


class PageEditor:
    """A page being changed by a model, one exact edit at a time (the edit_page tool)."""

    def __init__(self, markdown):
        self.markdown, self.applied = markdown, 0

    def __call__(self, args):
        old, new = str(args.get('old_text') or ''), str(args.get('new_text') or '')
        if not old.strip():
            return json.dumps({'error': 'old_text is empty: quote the exact text of the page to change.'})
        found = locate(self.markdown, old)
        if len(found) > 1:
            return json.dumps({'error': f'old_text appears {len(found)} times on the page: quote more of the text around it, so it appears only once.'})
        if not found:
            return json.dumps({'error': 'old_text is not on the page: copy it exactly from the current page, with its Markdown, or quote a shorter part of it.'})
        start, end = found[0]
        self.markdown = self.markdown[:start] + new + self.markdown[end:]
        self.applied += 1
        return json.dumps({'ok': True, 'edits_applied': self.applied})


def edit(page, task, user, tools, run_tool, role, **kw):
    """Have a model change a page: `task` (what to change and why) and the shared instructions (editing.md) are its instructions, `tools` and
    `run_tool` what it may look things up with. -> the changed page; the same page when it made no edit. What it says at the end is not used."""
    editor = PageEditor(page)

    def look(name, args):
        out = run_tool(name, args)
        if name == 'get_topic':                                                        # the page being changed: as it is now, not as it is stored
            found = json.loads(out)
            if (found.get('markdown') or '').split('\n')[0] == page.split('\n')[0]:
                return json.dumps({**{k: v for k, v in found.items() if k != 'facts'}, 'markdown': editor.markdown, 'note': 'The page you are changing, with your edits so far.'})
        return out
    llm.chat_tools([{'role': 'system', 'content': f'{task.rstrip()}\n\n{HOW.read_text()}'}, {'role': 'user', 'content': user}], [*tools, TOOL],
                   lambda name, args: editor(args) if name == 'edit_page' else look(name, args), role=role, **{'max_rounds': 20, 'max_tokens': 6000, **kw})
    return editor.markdown
