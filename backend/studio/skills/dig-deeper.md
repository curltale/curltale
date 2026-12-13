---
name: dig-deeper
description: "Use when a document search came back weak (answerable false, confidence low, or passages on the subject that do not state the fact), before you answer that the documents do not say it."
needs: documents
---
# Dig deeper

A weak first result often means the documents use other words, or keep the fact below the topic page. Look properly once, then say exactly how far the documents go. Never fill the gap from your own knowledge.

1. **Their words.** `describe(word)` for a product, plan, abbreviation or code in the question gives its other names. Ask `library_context` again with them; for a question in several parts, one call per part.
2. **The right section.** Pick the heading in a topic's `outline` that should hold the fact and read it: `library_topic` with `section`.
3. **The documents.** A detail no topic carries: `library_source_search`, then `library_source` with `query`. A chart or screenshot: `library_figure`. A past value or a change: `include_history=true`.

Stop as soon as a passage states the fact, or after these steps. Never repeat a search with the same words.

Then answer in the form the user asked for, if any (including a set reply for "not found"):
- found: the fact, citing the topic (and the document for a detail);
- not stated: the documents do not give it. Mention what they do say only if it helps, and never turn absence into a no: "not listed" is not "we do not".
