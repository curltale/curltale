# Changelog

All notable changes are listed here. The project follows semantic versioning; before 1.0, minor versions may change behaviour.

## [Unreleased]

## [0.7.1] - 2026-12-16

When a new version of a document drops a statement, the topic pages drop it too.

### Fixed
- **Statements a new version of a document no longer makes** now leave the topic pages that still cover the subject, not only the list of facts. Each statement of the previous version is first compared with the new one; the clean-up already used when a document is removed then takes out those that are gone, and looks at the page once more before it is published. If the AI model cannot do this, the update waits in **Review**.
- **A page read while it is being changed** shows the edits made so far, so the writer no longer takes its own edits for failed ones.
- **A document's own date** is also read from the beginning of the document itself, for when the page written from it leaves that line out. The date decides which of two documents is current.
- **Fewer updates held without need.** Two versions of the same document are no longer reported as a disagreement between sources, and a value that a corrected sentence keeps is less often taken for an outdated one.

## [0.7.0] - 2026-12-16

When a new document changes a fact, every topic that states it follows, not only the topic the document is about, and pages are changed with edits instead of being written again.

### Added
- **The same fact on other topics.** Before a document's topics are written, each new fact, and each fact it replaces, is compared with what the other topics of the collection say. A quick look finds the pages that may state it differently, a second reading of each page confirms it and gives the exact edits, and the documents' dates decide which value is current. A correction that is certain is published and cites the new document; one that is not waits in **Review** with both statements. Facts that name a setting, a product number or another code are compared with the other passages that name it.
- **`devtools/topicbench.py`** measures whether documents end up on the right topics and whether replaced facts leave every page, on a small fictional company (`evals/fernhollow`).

### Changed
- **Topic pages are changed with edits**, like source pages since 0.6.1: an update replaces, removes or adds after an exact piece of the page, and everything else stays exactly as it was. The same goes for the clean-up after a document is removed. Only a new topic is written whole.
- **The analyzer searches topics as agents do**, by what their pages say and not only by name, so a document finds the topic it belongs to under another title. A document that gathers several subjects, such as an FAQ or a handbook, updates the topic of each subject instead of becoming a topic itself.
- **A replaced value must leave the page.** A third check, without an AI model, looks for values a newer document replaced that a new version still states. The writer gets one more attempt, then the change waits in Review.
- **Probable duplicates** are also found by content: a new topic waits for a person when an existing topic already states at least three quarters of its facts.
- **Related topics** are described without copying their values, so there is one place to keep current.
- **Word search follows at once in small collections.** A page is found by its words as soon as it is published in collections of up to 500 passages; larger ones follow within seconds, as before.
- **PostgreSQL 18.** `docker-compose.example.yml` now pins pgvector 0.8.7 on PostgreSQL 18 (it was 16), and its volume is mounted at `/var/lib/postgresql`, where the PostgreSQL 18 images keep their data. The test suite and the PostgreSQL demo database run on 18 too.

### Security
- **Requests that change something** are accepted from a browser only when they come from the app's own pages. Scripts, agents and the MCP server are not affected.
- **Change history:** everyone who signs in sees the history of the ontology; grants, connectors, settings, accounts and the list of questions nobody could answer are shown to administrators only.

### Fixed
- **Rebuild search index** (Settings > Maintenance) updates the status shown on the page when it finishes.

### Upgrade
- **Topics:** existing pages change only when a document that concerns them is added or read again. Each document now takes one more small AI model call, and one for each page that may need a correction. Expect somewhat more changes in Review.
- **Move your database to PostgreSQL 18**, following [Moving to PostgreSQL 18](https://kb.curltale.com/admin/operations/#moving-to-postgresql-18): a dump and a restore into a new volume, with Curltale stopped meanwhile. Releases are no longer tested on PostgreSQL 16.
- **Do not change only the image.** PostgreSQL 18 does not read the files of 16: the database refuses to start, and your data is left untouched (put the old image and volume line back).
- **Demo databases**, if you use them: the PostgreSQL one does not start on its old volume. Delete that volume (`<project>_sampledb_data`) and load the sample data again.

## [0.6.1] - 2026-12-13

Source pages are corrected with targeted edits, so a correction can no longer lose part of a page, and the checker also makes sure nothing in the document was left out.

### Changed
- **Corrections are edits.** When the checker finds problems on a source page, the writer now corrects it with edits: each one replaces, removes or adds after an exact piece of the page, and everything else stays exactly as it was. Before, the writer wrote the whole page again to fix one sentence, and on long documents that rewrite sometimes dropped sections it was never asked to change, such as the older entries of a changelog, the notes of a first release or a page's opening, and the shortened page could still pass. A round in which the writer makes no edit saves no new version: the same page is checked again. Corrections also write much less text, so long documents are corrected faster for the same cost.
- **The checker also checks coverage.** Besides checking each claim against the document, the checker now reports a part of the document that the page leaves out entirely (a section, an entry, a list, a table, a procedure), with the place on the page where it belongs, and the writer adds it. A page that is still incomplete after the last correction round waits for review instead of being approved.

### Fixed
- **Alfred is no longer offered `library_figure`.** The tool returns a picture, which cannot come back to Alfred through a chat API; Alfred reads the figure descriptions on the source page instead. Agents connected through MCP still get it.

### Upgrade
- Nothing to do. Source pages written or corrected after the upgrade use edits and the coverage check; existing pages keep their text until their document is read again. Expect a few more source pages in review when a page leaves out part of its document.

## [0.6.0] - 2026-12-13

Agents get shorter instructions and load a longer method, a skill, only when a question needs one.

### Added
- **Skills.** The instructions every agent and Alfred receive are now shorter, and end with a list of skills, each with one line saying when to use it. An agent loads a skill's full method with the new `load_skill` tool, once per conversation, only when its situation applies: *dig-deeper* (a weak document search, before saying the documents do not answer), *follow-connections* (everything about one thing, or how two things relate) and *rule-meets-data* (which records, or how many, a documented rule applies to). A weak document result names *dig-deeper* in its `next` hint. Each agent sees only the skills its access can use. It works with any MCP client and any AI model, because `load_skill` is an ordinary tool.

### Changed
- **Prompts.** The prompts *Knowledge base: answer a question* and *Knowledge base and data: apply a rule to the data* are replaced by one prompt per skill: *Investigate a question in depth*, *Everything about a customer, product or process* and *Apply a documented rule to the data*. *Ontology: explain a subject* and *Data: answer with one query* stay.
- **Continuous integration** uses the current major versions of the GitHub actions (checkout, setup-python, setup-node), which run on Node 24.

### Upgrade
- Nothing to do. Agents see one more tool, `load_skill`, and get the new instructions when they next connect. Clients that saved the two retired prompts should use *Investigate a question in depth* and *Apply a documented rule to the data* instead.

## [0.5.5] - 2026-12-12

Code, configuration, formulas, ordered steps and tables of values stay exactly as the document gives them, and agents get one clear name for each part of the server.

### Changed
- **Exact content stays exact.** Content that means what it says only in its exact form is now kept as the document gives it, whatever the subject: code, commands, configuration, API endpoints and examples, formulas and calculations, identifiers, procedures whose order matters (installation steps, recipes, laboratory or chemical sequences, safety procedures) and tables of values. The source page copies it whole (a code block, every step in its order, every row of a table) instead of paraphrasing, shortening, reformatting or correcting it, also for text read from a scan. The checker treats a change to such content as a problem of its own (*exact text was changed*), corrections copy it from the document, and topic pages copy it whole or point to the source page that holds it.
- **Clearer names for agents and for the people approving their tools.** What agents read now uses one word for each part: *ontology* for the definitions of the data (never "the model", which an AI model can take for itself), *knowledge base* for the documents, and *verified document page* for the page written from each document. The instructions and `describe` also say that an entity is a kind of business record (Customer, Invoice), not one record, and that records are read with `plan_query` and `query_data`: an agent asked about one customer now goes to the data instead of searching the documents for it. Tool and prompt titles, which clients show when you approve a tool, now name the part each one reads: *Ontology: explain a business term*, *Data: run a read-only query*, *Knowledge base: get passages for a question*... Tool names do not change.

### Upgrade
- Nothing to do. Exact content is kept on pages written after the upgrade; existing source pages keep their text until their document is read again. Clients may show the MCP tools under their new titles; tool names do not change.

## [0.5.4] - 2026-12-11

A held topic change can be written again, approving a change no longer drops facts other documents state, and nothing sent to the embedding model is longer than it reads.

### Added
- **Write again, for a change the checks held.** A topic change held because it leaves out verified facts (*Leaves out verified facts*) or states numbers no document contains (*States numbers its documents do not*) has a **Write again** button in Review. The AI model writes the page from the change's document, on top of the page readers see now, whatever documents built it, with every fact another document supports named as one it must state. A page that passes both checks is published and the change closes as `rewritten`; one that still fails replaces the held version and stays in Review with what it still lacks, to approve, reject or write again. It runs in the background (job `topic.rewrite`) and needs an AI model for the collection. API: `POST /api/library/collections/{ref}/conflicts/{kid}/rewrite`; the conflict shows its progress as `rewrite` and the inbox marks it `rewriting`. A contradiction or a probable duplicate stays a person's decision.

### Fixed
- **Approving a held change keeps the facts other documents state.** Publishing a held update withdrew every fact its document had a quote on, including the facts it states again and facts other documents also support, so a topic built from several documents could lose them. Now only what that document alone stated before, and no longer states, is withdrawn; a fact another document supports stays and only loses this document's earlier quote.
- **Every text sent to the embedding model fits it.** Passages already did; a topic's identity could be far longer, which a model cut silently and some remote ones refused (BGE through an API). Every text is now cut to `EMBEDDING_MAX_TOKENS`, at a word, the way passages are counted.

### Changed
- **A topic's identity is its title, aliases and summary.** The vector that finds which topic a new document is about, and which existing topic a new one duplicates, was built from the page's claims too, up to 3,000 words, of which the model read only the start. The claims are found through the topic's passages, as before.

### Upgrade
- The first start makes every topic's identity vector again, once, in the background. Nothing else to do: the database gains the conflict status `rewritten` by itself.

## [0.5.3] - 2026-12-11

Agents get more of the answer to a question in several parts, and start answering one round sooner.

### Changed
- **`library_context` returns every best passage of a question, within its topic page.** The reranker now reads a pool of passages (*Passages the reranker reads per question*, `LIBRARY_RERANK_POOL`) and the best of them (*Best passages given to the agent*, `LIBRARY_RERANK_TOP`) reach the agent grouped under their topic: each topic carries `passages`, a list of `{section, text, relevance}` in page order, each with the text just before and after it; passages next to each other are joined. One topic may bring several passages, so a question whose parts are on one page gets them all, and a question whose parts are on several pages gets each page. Passages that score far below the best one (under a quarter of it, or under the floor) are left out. The other matching topics still come as cards (summary and outline), up to `top_n`. `matched_section` and `passage` are replaced by `passages`. Both settings are on Settings > AI; `0` (the default) is automatic: 30 passages read and 10 given with the built-in reranker, 100 and 10 with an external one.
- **The server instructions state each caller's access.** An agent no longer needs a `get_access` round before its first answer: the instructions sent when it connects state its credential's information classes, whether it may query data and the collections it may read. The sections a credential cannot use (data questions, documents) are left out, and `plan_query` and `query_data` are not listed to a token without data. `get_access` stays, for the detail and for clients that do not read server instructions.
- **`plan_query` keeps the company's meaning of the grain.** When a definition applies to the entity being counted or listed ("open complaint" when counting complaints), the SQL skeleton puts it in its `WHERE`, and `definitions_applied` lists every definition used, so the agent keeps them in its statement.
- **A new embedding model is detected at any size.** The app records which model and passage prefix made its vectors; when either changes, every vector is made again in the background, as it already was for a change of vector size. Before, another model of the same size kept the old vectors, which do not compare with new ones.

### Added
- **`EMBEDDING_PASSAGE_PREFIX`**, the text put before every stored text (passages, pages, claims) when it is embedded, for models that expect one: E5 models (`intfloat/e5-large-v2`) want `passage: ` here and `query: ` as `EMBEDDING_QUERY_PREFIX`. Empty by default.
- **Benchmark tools against what teams build themselves.** `devtools/ragbaseline.py` answers the docseval questions with plain retrieval (the raw documents cut into passages, the same embedding model and reranker, the best 5 passages). `devtools/docanswer.py` has the same AI model answer the same document questions twice, through Curltale and through plain retrieval, graded without an AI judge. `devtools/dataeval.py` does the same for data questions, against the database schema in the prompt and a read-only SQL tool; the fictional company in `evals/` now has a database and data questions with hand-written SQL.

### Upgrade
- The first start records the embedding model in use. To change model, upgrade first, then change it: the next start makes the vectors again.
- Nothing else to do. Agents that read `passage` or `matched_section` from `library_context` read `passages` instead. Replies carry more passages, so they are somewhat longer and, with the built-in reranker, take about a second longer; *Best passages given to the agent* set to 5 keeps them as short as before.

## [0.5.2] - 2026-12-10

### Fixed
- **The number check no longer reads source ids as numbers.** A source id in a citation (`5e6d312e-920c-…`) has digit groups that were read as numbers, so about one id in fourteen could make a page's invented figure (a *5*, a *40*) look supported by its documents. Ids are now left out before numbers and codes are read, so such a figure is caught: a topic version is written once more, and held as *States numbers its documents do not* if it still has it. Pages published before are not checked again.

## [0.5.1] - 2026-12-10

### Security
- **filelock 4.4.2** (was 4.2.4, through huggingface-hub, which uses it when the image downloads its models): fixes its published vulnerabilities. No other change.

## [0.5.0] - 2026-12-10

Answers from documents are found more reliably, say honestly when the documents do not cover a question, and pages no longer state numbers or out-of-date facts their documents do not support.

### Added
- **A reranker, built in and on by default.** A small cross-encoder (jina-reranker-v1-turbo-en, int8, Apache-2.0, baked into the image: about 40 MB) reads the best passages of a question whole and scores how well each answers it. Topics are ordered by that score. *Use the built-in reranker* (`RERANK_LOCAL`) turns it off. An external Cohere-style `/rerank` endpoint replaces it (`RERANK_URL`, `RERANK_MODEL`, `RERANK_API_KEY` on Settings > AI). If it fails, search goes on without reranking. The built-in model is trained on English: for other languages use a multilingual external one.
- **`answerable` and `confidence` on every answer from the documents.** A collection's documents cover a question only when its best reranker score reaches *Smallest reranker score for an answer* (`LIBRARY_MIN_RELEVANCE`, 0.09; 0.08 for Cohere rerank-5-fast) and enough of its words occur in the collection (`LIBRARY_MIN_WORDS`, 2). Otherwise agents get only the closest topics, with `best_relevance` and `words_found`, and are told to say the documents do not cover it. `confidence` is `high`, `low` or `none`; `not_in_documents` names the names and codes of the question that no page contains.
- **Word search is BM25 in each collection's language.** Computed in plain SQL on PostgreSQL's text search, with no extension: common words are ignored, words are reduced to their stem, rare words weigh more. Codes the parser would split (`RC-03`, `SERVICE_ROLE`) are also kept whole. `LIBRARY_LANGUAGE` (`english`) sets the default and each collection can set its own; the choices are the text search languages of the database (28 in PostgreSQL 16) plus `simple` for several languages. `GET /api/library/collections` returns them as `languages`.
- **The number check.** Every number, amount, percentage, date and code on a source page or topic page must be in the text it was written from, compared as values: "thirty days" and "30 days", "1,250" and "1 250", "01.03.2026" and "1 March 2026", "18:00" and "6 pm" agree, with month names and number words of 56 languages (generated from Unicode CLDR and num2words by `devtools/numwords_build.py`; neither is a runtime dependency). A source page with such a number is corrected by its writer, and waits as *needs review* if it is still there (*NUMBER* objections). A topic version is written once more with the numbers named, and then held: *States numbers its documents do not* (`unsupported_numbers`).
- **Earlier facts, on request.** A fact is superseded only when a new version of its document no longer states it, when its document is deleted, or when a newer document states it differently. Pages state what is current; earlier facts are kept with their quotes, and `library_context`, `library_search`, `library_topic`, `library_topic_claims` and `library_traverse` take `include_history` to return them (at most 20 per topic).
- **A document's own date.** When its source page is approved, one small model call reads the date the document states for itself (an effective, version or issue date). It decides, in code, which of two different statements is current, in whatever order the documents were added; when a document states none, the day its current version was added counts. A new edition updates its subject's topic whether it is newer or older.
- **Topic pages keep their verified facts.** A new version must still state every verified fact another document supports; it is written once more with the missing facts named, and then held: *Leaves out verified facts* (`missing_facts`). An approval that would lose facts or add unsupported numbers publishes nothing and says why. Health lists verified facts their page no longer states.
- **The miss log.** Questions the documents did not cover, or that named something they never mention, are kept per collection for `LIBRARY_MISS_DAYS` days: `GET /api/library/collections/{ref}/misses`.
- **Measuring answers from documents.** `devtools/docseval.py` builds a test collection from a folder of documents and asks a case file of questions through MCP, as an agent would: recall at 1, 5 and 10, whether the answer is in the response, replaced values, unrelated and near questions marked answerable, answerable questions refused, size and time, each with its count and 95% range. `calibrate` sets the reranker's floor from saved runs. The repository includes a fictional company to test against (`evals/`), with its ontology and about 190 questions, and 150 shared unrelated questions. `devtools/planted.py` plants wrong numbers in source pages and checks what catches them.

### Changed
- **Passages: one size, one cutter.** Source text, source pages and topic pages are cut into passages of three quarters of `EMBEDDING_MAX_TOKENS` (now 300, was 512), each repeating the last eighth of the one before and embedded with its page title and section in front. A changed size or cutting rule cuts every collection again at start-up.
- **`library_context` returns a map and the evidence.** For each matching topic: its summary, outline and the matched passage with the ones before and after, plus the graph of related topics. `full_pages=true` returns whole pages; `library_topic` reads one section by its heading.
- **A disagreement needs two statements that cannot both be true.** Different cases (another plan, another country) and values for different dates are kept side by side, not held. A contradiction is held only when the documents' dates and words do not settle it.
- **Writers write in the language of the document.**
- The fact check of topic pages compares numbers as values and words by their stem in the collection's language.

### Upgrade
- The first start cuts every collection's passages again and fills their embeddings in the background (about 1.7 passages a second on a small server; 6,500 take about an hour). Word search works at once; search by meaning finds less until it finishes.
- Existing collections use `LIBRARY_LANGUAGE`; set the language of a collection that is not in English.
- Existing topic pages and documents keep how they were written: documents get their own date, and pages drop earlier values told as prose, when they are added, replaced or refreshed. To rewrite a collection at once, export it, then delete and upload its documents again.
- The new defaults are `EMBEDDING_MAX_TOKENS=300` and `LIBRARY_MIN_RELEVANCE=0.09`. A `.env` copied from an earlier `.env.example` sets `EMBEDDING_MAX_TOKENS=512`: change it to 300 (as accurate, about 35% faster), or remove it. After changing the reranker, set its floor (`docseval.py calibrate`).
- Changing the embedding model for another of the same size is not detected; see the Limits page.

## [0.4.3] - 2026-11-19

### Changed
- **A replaced document is dated by its new version.** *Replace with a new version*, and a *Refresh* that finds a web page changed, now set the source's date to that moment. The Sources list shows it (*replaced 19 Nov 2026, 14:20 by ann*, the first upload in a tooltip) and sorts by it, and the topic writer and the revision pass date the document's evidence by it. A replaced document's statements therefore count as the newest, so they win over what its previous version said instead of being held for review as a disagreement the dates do not settle. Documents replaced before this version are dated by when their new version was written. Reading a document again no longer forgets who replaced it.

## [0.4.2] - 2026-11-19

### Fixed
- **Opening a review item, a source, a topic or an interview no longer crashes the page** (*rememberCollection is not defined*). Since 0.4.0 the app's frame remembers the collection for every Knowledge page, and these pages still called the helper they no longer imported.

## [0.4.1] - 2026-11-19

### Changed
- **Web pages are read as Markdown.** A captured web page or an uploaded HTML file keeps its structure: headings, bulleted and numbered lists (nested ones indented), code blocks with their spacing, bold, italics and quotes. A link keeps its words, not its address, and nothing is escaped (*snake_case* stays as written). New dependency `markdownify` (MIT).
- **Web page tables keep their columns.** A data table now reads like a Word or PowerPoint table: each row lists its values next to their column names (*Row 2: Plan: Plus; Price: 12; Billing: monthly*), so a row still reads correctly when it is quoted or cut from its header. A cell merged across columns names each of them in the header, empty cells move nothing, and a caption comes first. Tables that only arrange the page (marked as presentation, holding other tables, or with several paragraphs in a cell) stay plain text.
- **Heading anchors are dropped.** The small `#`, `¶` or `§` links many sites put next to headings no longer end up in the text.
- Pages already in a collection keep their text until they are read again.

## [0.4.0] - 2026-11-19

### Added
- **Figures in documents.** Screenshots, diagrams, charts and pictures are now read where they sit, in PDF, Word, PowerPoint and web pages.
  - With an AI model that reads images, each figure that carries information is described for someone who cannot see it, using the text around it for names and context. The description goes into the document's text where the figure sits, marked as the model's words: `[Figure 3, page 4, described by AI: …]`. The source page, topics and claims then use it like any other text.
  - Charts in Word and PowerPoint are read from the values stored in the file, with no AI: `[Chart 1, slide 5: Revenue]` followed by their rows.
  - Without AI, or over the limit, a figure keeps its caption or alt text (placeholders such as *image1.png* are ignored).
  - Logos, icons, dividers, pictures marked decorative and images repeated on many pages are skipped before any model call. A screenshot used twice is described once, and the model can answer that a picture carries nothing.
  - Figures with a caption, or that the text points to, are described first. *Most figures described per document* (`FIGURES_MAX`, 30) caps the cost; *Describe figures with the AI model* (`FIGURES_DESCRIBE`, on) turns it off.
  - The source says what happened, for example *14 figure(s): 9 described by AI, 5 skipped as decorative, repeated or too small*.
- **Scanned pages describe their figures too.** The image model returns the page's exact text and, apart from it, what its photos, diagrams, signatures or stamps show. The text stays exactly as read. Local OCR still reads text only.
- **Figures are kept with their source.** The images (except scanned pages, which cannot be cut up reliably) are stored with the document. They are listed on its page with what the text says about each, so a description can be checked against the picture. They are deleted with the source and replaced with a new version.
- **`library_figure` for agents.** `library_source` lists a document's figures, each with the passage it sits in. The new `library_figure` tool returns one figure's details and its image as an MCP image block, for agents that read images; the others use the description in the text. Both are only for credentials that may see sources.
- **Optional document converter** (`docker-compose.converter.yml`: LibreOffice in the Gotenberg image, on an internal network with no internet access). It draws PowerPoint slides whose diagram is built from shapes, and EMF or WMF pictures. Without it those figures are counted as *need the document converter*. New settings: *Document converter address* (`CONVERTER_URL`) and *password* (`CONVERTER_TOKEN`), with a test button on Settings > Library.
- A captured web page's own images are downloaded when it is read, through the same address guard as web capture (at most 60, 10 MB each). An uploaded HTML file's linked images are not fetched.
- SVG drawings are drawn on the server with resvg (new dependency `resvg-py`, MIT), after removing every reference to other files or addresses.
- **Pictures that carry nothing never reach the model.** Empty pictures, flat colours and gradient banners are dropped before any call, and so are a web page's small icons. A light drawing on a transparent background (a white icon) is shown on dark grey so it is visible, and inline SVG drawings get the colours the page defines for them (CSS custom properties) and a font the server has.
- **Descriptions are checked against the picture.** Before a description is kept, the picture is read on the server with Tesseract. A description that quotes labels the picture does not show was made up from the text around it, and is left out with a note (*N left out: their description named things the picture does not show*). The image model is also told to describe only what it can see and to answer NONE for icons and empty pictures.
- **The collection stays chosen.** One *Collection* selector sits at the top of every Knowledge page, as *Ontology version* does for the model. The choice is remembered in the browser and used by every page; a link that names a collection (`?c=`) still opens it. Switching collection on a single item goes to that section's list in the new collection. Review and Interview say plainly when the chosen collection does not allow them.
- **Review counts per collection.** The *Review* badge counts what waits in the collection you are working in. The selector shows each collection's count, and the Review page lists the other collections with items waiting. `/api/status` gains `library_review_by` (collection id -> count).

### Changed
- *Model that reads images and scanned pages (OCR)* is now *Model that reads images, scanned pages and figures*.
- Documents already in a collection get their figures when they are replaced with a new version or uploaded again.
- A captured web page downloads each image address once (pages repeat the same picture in every card).

### Fixed
- **The test suite no longer touches the app's data roles.** Login roles belong to the whole PostgreSQL server: tests run against the same server reset the passwords of the app's read-only data roles (`sd_…`) with the test key, and the app then could not read its data (*couldn't get a connection*). Tests now use their own roles (`SYNTH_ROLE_PREFIX`, `sdtest_` in the suite). If it happened to you, building the demo data again sets the passwords back.

## [0.3.2] - 2026-11-18

### Added
- **Replace a document with a new version.** *Replace with a new version* on a source's page (and `POST /api/library/collections/{ref}/sources/{id}/replace`) uploads a newer version of an uploaded file. It stays the same source: it is read again, and the topics it feeds are updated in place, keeping their names and links. Newer evidence wins, what the new version no longer says is withdrawn, and a topic it no longer covers is revised, archived only if no other source supports it. The topic analyzer is told which topics the previous version fed, so it updates them rather than creating new ones. Deleting the source and uploading the new file still works, but then the topics are written again from scratch. Refused, with the reason, for a web page (use *Refresh*), an interview, a document still being read, the same file again, or a file already in the collection. The previous file is removed from storage; an S3 bucket with versioning keeps it.

## [0.3.1] - 2026-11-18

### Fixed
- **An approved change now always reaches readers.** When a topic page was updated while a change waited for review, approving the change published it into the older version, so readers kept seeing the newer page without it. The approved change is now written on top of the page readers see and published as a new version; the held version stays as the record of what was reviewed.
- **A failed approval changes nothing.** The page is written before any statement changes, and everything is then saved at once. If the AI model fails, the change stays open with the reason, instead of the page becoming a plain list of facts.

### Changed
- **Approvals that need the AI model run in the background**, with feedback. The review page says when the page changed since the change was held, the buttons show what they are doing, the change is marked *approving…* in the queue while the page is written, and the page confirms when it is published or says why it failed. Approvals that need no model are published at once, with a confirmation. Without an AI model for the collection, such an approval is refused with the reason.

## [0.3.0] - 2026-11-18

### Added
- **Local OCR.** Scanned pages and images that no AI model reads (none is set, the collection does not allow AI, or the model fails on a page) are now read by Tesseract, included in the image. It runs on the server and sends nothing anywhere. Pages it reads are marked *local OCR*, and the source says how many. A page read with too little confidence is left out with a note instead of becoming a source, because a misread figure would otherwise pass the check against the document. New settings: *Local OCR when no AI model reads a page* (`OCR_LOCAL`, on), *Languages for local OCR* (`OCR_LOCAL_LANGUAGES`, `eng`), *Least confidence for a page read by local OCR* (`OCR_LOCAL_MIN_CONFIDENCE`, 70%). Other languages are added at build time with `--build-arg OCR_LANGS="ita fra"`.

### Changed
- **Word and PowerPoint tables are read in place.** A table now appears where it is in the document, not after all the text, and each row keeps its values with their column names (*Row 2: Tier: Tier 2; Audit: Every 24 months*), as spreadsheets already did. An empty cell no longer shifts the values after it into the wrong column, and a header merged across columns names each of them. Documents already in a collection keep their text until they are uploaded or refreshed again.
- A note now says when a scanned page gave no text when read.

## [0.2.5] - 2026-11-16

### Changed
- **Newer evidence wins on topic pages.** The topic writer now knows when each source was added. When sources disagree about something that changes over time (a version, a price, a limit, a date, a policy), the page states the value from the most recently added source as current and keeps an older one only as history, instead of describing the evidence as conflicting.
- **Disagreements the dates do not settle wait for a person.** When the writer or the revision pass finds sources that disagree and the newer one does not simply replace the older, the change is held on **Knowledge > Review** with the disagreeing statements, like other contradictions. A new topic in that case waits as a draft. A held change's summary and source link are recorded only when it is approved.

### Security
- Dependencies updated: `opentelemetry-api` 1.45.2.

## [0.2.4] - 2026-11-11

### Fixed
- Topic pages no longer keep statements from a document that has been removed or replaced by a newer upload. When a page still cites such a document, the revision pass reviews every withdrawn statement it may rest on, not only the most recent ones, and the writer is told which cited documents no longer exist. *Revise* on a topic now also cleans up pages in this state.

## [0.2.3] - 2026-11-11

### Fixed
- A topic page is revised even when the AI model writes a short note before the page. Such revisions used to fail with "the writer did not return a page", leaving the topic on its previous version and flagged for revision.

## [0.2.2] - 2026-11-11

### Added
- **Account administration, with no email service.** On **Users & access > Users** an administrator can **reset a password** (give one, or have a strong temporary one generated; it is shown once, the user's sessions end and they choose their own at the next sign-in), **disable** and re-enable an account (it cannot sign in, its grants and history stay), and **delete** a disabled account (refused while the user is the only manager of a collection). The last administrator who can sign in cannot be disabled, deleted or demoted.
- **`python -m studio.passwd`**, to run in the app container (`docker compose exec app python -m studio.passwd <username>`): a way back in when nobody can sign in. It prints a new temporary password and enables the account if it was disabled; `--list` shows the users. Each use is written to the audit log.
- The audit log records user administration (create, reset, disable, enable, delete) and the deletion of a token. Passwords are never recorded.

### Changed
- Adding a user whose name already exists is refused (HTTP 409) instead of silently replacing that account. The button reads *Add user*.

## [0.2.1] - 2026-11-10

### Security
This release hardens several parts of the platform. Upgrading is recommended for every installation, and in particular for those that connect to their own database or run the browser service.
- **Data queries:** stricter checks on what a query may contain. Every column must be named, and only standard functions that compute from their arguments can be called. Add your own safe database functions with `SQL_ALLOWED_FUNCTIONS` in `.env`.
- **Masked columns:** tighter rules. A masked column joins only to another masked column, and ordering by one orders by its hash.
- **Request size:** requests to `/api` and `/mcp` have a size limit (`MAX_BODY_MB`, default 4; uploads and Excel models keep their own limits), and larger requests are accepted only from a signed-in caller or a valid token.
- **Secrets:** the app does not start with a missing, placeholder or short (under 32 characters) `SECRET_KEY`, nor with the placeholder passwords of `.env.example`.
- **Browser service:** a current browser (Playwright 1.64.1) that runs inside its own sandbox. The container needs the seccomp profile and settings of the new `docker-compose.fetcher.yml`: rebuild it with `--build`. On a host without user namespaces, set `FETCH_NO_SANDBOX=1`.

### Changed
- A query that joins a masked column to a readable column, or calls a database function that is not a standard one, is now refused with an explanation.

### Added
- **Show sources**, a fifth entitlement on tokens and users. Off, the document tools return the content without the trail: no `[s1]` citation markers, no `sources` list, no links into the app, no collection ids, claims as their exact quotes, and `library_topic_sources` is not offered. The tool descriptions follow, so an agent is not told about what it cannot get. On by default, so nothing changes for existing credentials; Alfred uses the signed-in user's switch. Set it on **Users & access**.

## [0.2.0] - 2026-11-09

First public release.

### Ontology and data
- Governed semantic model: entities, fields, calculated fields, relationships, named filters, checks, query examples, custom properties; drafts, review, versioned publishing with an audit trail and optional four-eyes rule.
- Start from the Excel template or generate a first draft from a database (PostgreSQL, MySQL, MariaDB, ClickHouse, SQLite, DuckDB).
- Model check against the data, synthetic demo database, read-only SQL console.
- Access control by sensitivity class (confidential, personal, restricted) for users and API tokens; personal columns hashed, restricted ones never returned; every statement parsed, checked and rebuilt under the caller's entitlements.

### Knowledge base
- Collections with grants, a public or internal usage tag, and switches for AI and agent access.
- Files, web pages (with an optional browser service) and expert interviews.
- Verified source wiki per document (written, checked claim by claim, amended, reviewed when doubtful), topics written from the full wikis, claims with verbatim quotes and their wiki version, typed relationships, surgical revision when sources change.
- Every layer chunked, embedded and searchable by meaning and words.
- Review queue for contradictions, probable duplicates, doubtful pages, model links and vocabulary proposals; health checks; collection export.
- Bridge from topics to the entities of the model.

### Agents
- MCP endpoint with sixteen read-only tools, self-explaining instructions, `next` hints and ready prompts; Alfred, the built-in assistant.
- Agents read less for the same answer: compact tool results, short source references, leaner tool definitions, and prompt caching for the assistant and for the source checker.
- MCP instructions teach agents to read a question in three steps (understand the words, route to documents, data or both, answer with evidence); every tool description stands on its own and every result carries a `next` hint.

### Interface
- A web app with the brand typeface and the logo's teal accent, in light and dark themes.

### Operations
- Docker images (non-root, health checks), optional worker, browser service and S3 storage overlays, any OpenAI-compatible AI endpoint, local embeddings by default, activity log with tokens and cost.
