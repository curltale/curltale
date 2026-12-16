---

## How to edit

The page exists. You change it only through `edit_page`, and only where the task
needs it: everything else stays exactly as it is. Make each change with one call:

- `old_text`: text copied exactly from the current page, with its Markdown, long
  enough to appear only once on the page. A sentence or a line is usually enough.
- `new_text`: the text that replaces it.
- To correct a statement, quote it and give the corrected wording. Change only the
  part that is wrong: every other fact, condition and value of the sentence stays.
- To remove content, quote it and give an empty `new_text`. A whole section is
  removed the same way: quote its heading and text.
- To add something, quote the text it belongs after and repeat that text at the
  start of `new_text`, followed by the addition. Look for the section where a
  reader would expect it; add a section only when none fits.
- When the same statement stands in several places (an overview, a table, a list),
  change each of them.
- Several changes: several calls. You may make them in one turn.
- If `edit_page` returns an error, follow it and try again.

When everything is done, reply with one word: done. If nothing needs to change,
make no edit and reply: done. Do not write the page out, list the changes or
explain them.
