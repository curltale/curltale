# Design notes

How Curltale AI is put together and why. The README is the user-facing reference; this note records the design decisions behind it.

The [roadmap](roadmap.md) lists the directions planned for future releases.

## 1. Goal

One product with two halves that share one login, one settings page, one activity log, one MCP endpoint and one assistant:

- **Ontology**: the centrally governed description of what the data means. Drafted, reviewed, published, versioned.
- **Knowledge**: documents turned into verified pages and topics by subject, organised in **collections**, each with its own access.
- **The bridge** between them: a topic can point at entities and fields of the ontology; the ontology never points at collection content.

MIT licence for the whole product. Nothing shipped contains a particular customer's use case.

## 2. Principles

1. **Collections are the unit of isolation.** Every row derived from a document carries its `collection_id`. Nothing derived (passages, source pages, topics, claims, links, vocabulary, jobs) crosses a collection.
2. **The ontology stays clean.** Nothing in it references collection content. Links live inside the collection (topic to entity or field), so no access means no link, never a broken one.
3. **Configuration lives in Settings.** Environment variables are for bootstrap (database URL, secret key, first admin, port, data directory) and defaults. Everything else (AI endpoint, AI models, storage, embeddings, reranker, fetcher, limits) is a setting, stored encrypted where secret, audited, with the precedence page > environment > default.
4. **No unscoped query path.** Every Library function takes an explicit scope or collection handle. A missing scope is a programming error, not an empty result.
5. **Agents only see what the caller may see**: token or user entitlements for the ontology and the data, collection grants for documents.
6. **Verify before serving.** Documents are rewritten as verified pages before anything is built from them, and only approved and published content is ever searched by agents.
7. **Certainty decides.** What is certain is published; what is not waits for a person, whichever page it is on. An AI model says what differs; the documents' dates, compared in code, say which value is current.
8. **Change only what changed.** A page that exists is changed with edits to exact pieces of it, never written again, so nothing else on it can be lost.

## 3. Roles and access

Users hold a **set of roles**: viewer (everyone signed in), modeller (edit the ontology draft), publisher (publish it; includes modeller), editor (ingest, edit and approve documents where granted write), admin (everything).

Roles say **what kind of work**; collection grants say **where**. Grants are subject (user or API token) x collection x level:

| Level | Can |
|---|---|
| read | search, read topics and sources, cite |
| write | ingest, edit, resolve reviews (users also need the editor role) |
| manage | grant and revoke, change collection settings, export, delete |

Admins create collections and appoint a manager. An admin does not automatically read content: they can grant themselves access, and that is audited.

## 4. The knowledge model

| Layer | What it is | Indexed as |
|---|---|---|
| Original text | The extracted text of a document, with its places (page, slide, sheet) and its figures described where they sit. | Passages: vectors and words |
| Source page | A standalone page written from one document, verified claim by claim against it; every version kept. | Every version cut into passages: vectors and words |
| Topic | A page by subject, written from the full verified pages of every source about it, following its type's template. | Every version cut into passages; the topic itself embedded with its title, aliases and summary |
| Claim | One atomic fact with its verbatim quote, the source, the source page version and passage. Superseded, never deleted. | Embedded |
| Relationship | A typed link between two topics with why they relate. | Embedded with its context |

**Search** is always inside one collection. It combines meaning (vectors) and words (BM25 in plain SQL, in the collection's language) by reciprocal rank fusion. For a question, a reranker then reads the best passages, and its score, with how many of the question's words the collection contains, decides whether the documents cover it (`answerable`). Agents only ever search the approved version of a source page and the published version of an active topic.

**Pipeline.**

1. Extract the text and cut it into passages (no AI model needed).
2. Write the source page. Exact content (code, formulas, ordered steps, tables of values) is copied as it is.
3. Check it: the verifier compares it with the document claim by claim and looks for parts left out (whole text when it fits, tools otherwise; a failure that names no problem is checked again, never amended blindly), and the number check compares every number, date and code in code. The writer corrects what they find with edits, up to a set number of rounds.
4. Approve it, or hold it for a person. Then read the date the document states for itself.
5. Analyze: which topics to create, update or complement (up to 12), with claims whose quotes must be on the source page, and which existing facts they state differently.
6. Compare the new facts with the other topics of the collection (below).
7. Write each new topic whole and change each existing one with edits, with tools to read related topics and other approved source pages.
8. Check the topic page in code: it still states every fact another document supports, states no number its evidence lacks, and no longer states a value a newer document replaced. One more attempt, then it is held.
9. Store the claims with their source page version, and link the topics to the ontology.

**The same fact on other topics.** A fact can stand on several topics, so each new fact, and each fact it replaces, is compared with the closest passages of the whole collection. A first quick call suspects too much on purpose; a second one reads each suspected page whole, confirms, rejects or says it cannot tell, and gives the edits. A confirmed correction from a newer document is published when every edit could be made and the page passes its checks; anything less is held.

**Change.** A source read again supersedes the claims only it supported; a topic it no longer mentions gets a surgical rewrite that checks each withdrawn claim against the remaining sources. A topic it still covers gets the same clean-up for what the new version no longer says: each statement of the previous version is first judged against the new one (the sentence that still says it must be found there), only those that are gone or changed are taken out, and the page is looked at once more. When documents state a fact differently, the newer document's value is current and the older one becomes history, returned only on request (`include_history`). A deleted source keeps its quotes (its id becomes empty) so the lint pass can audit what the topic used to rest on, but its facts are never shown as history. A topic with no source left is archived.

**Review gate.** Four kinds of change are written but held until a person decides: a contradiction the dates do not settle or a correction that is not certain; a new topic that is probably an existing one (very similar, or most of its facts already stated there); a version that leaves out verified facts; and a version that states numbers its documents do not. Readers and agents keep the published page meanwhile.

## 5. Vocabulary and the bridge

Each collection has its **own topic and relation vocabulary**, seeded from a starter vocabulary (topic types with descriptions and page templates; relation types with inverses). New kinds proposed by the analyzer wait for the collection manager. The ontology is never touched by a collection's vocabulary.

Example: a document describes a mobile product called *Business Mobile*. The Library creates a topic *Business Mobile* in that collection and links it to the entity *Product*. The ontology gets no new entity and no new relationship. Only people (and tokens) with access to that collection see *Business Mobile* as linked to *Product*.

Links from topics to the ontology are `instance_of / about / governs / uses` with a confidence: 0.7 and above are confirmed automatically, lower ones are suggestions a writer confirms. On read, each link is resolved against the caller's entitlements; links to hidden or restricted entities and fields are dropped for that caller. The reverse view ("documents about this entity") is computed at query time from the caller's grants.

## 6. Platform

| Area | Decision |
|---|---|
| Database | PostgreSQL 18 with pgvector, no other extension. Library tables in their own Postgres schema `library`, applied idempotently at startup |
| Embeddings | One embedding model per instance; the vector size follows it. HNSW index where pgvector allows it (vector up to 2000 dimensions, halfvec up to 4000, exact search beyond). A change of embedding model, size or passage prefix is detected at startup and every vector is computed again in the background. A local model is the default |
| Languages | Word search follows each collection's language; meaning depends on the embedding model, and the passage size follows its input limit |
| LLM | One OpenAI-compatible endpoint (OpenRouter, LiteLLM, Ollama, vLLM). An AI model per role (writer, verifier, analyzer, topic writer, assistant, interviewer, reading images) |
| Reranker | A small local one, built in and on by default; an external `/rerank` endpoint can replace it |
| Storage | Driver interface: `local` by default, `s3` with endpoint, bucket and keys. Deleting a source deletes every stored version |
| Jobs | A Postgres queue; an optional worker container of the same image; the Library can be switched off |
| Fetching | Web capture with SSRF protection; an optional, isolated browser container for pages that need JavaScript |
| Browser requests | Requests that change something are accepted from a browser only when they come from the app's own pages |
| PDF | `pypdfium2` (permissive licence) |

## 7. The ontology holds definitions only

Rules, terms, processes and notes are not part of the ontology: they are Library content, retrieved when needed (`plan_query` lists the relevant topics briefly, capped at 25 with a note when there are more). It keeps its definitions and an **Examples** sheet of example queries and filters.

## 8. Usage tag: public or internal

Each collection carries one tag, set by its manager: **public** (may be shared with customers) or **internal** (for the agent's own understanding; never quoted or referred to when talking to customers).

- The tag belongs to the collection only, so a collection never mixes the two.
- It is **guidance, not access control**. Real protection is collection grants and token entitlements; a customer-facing agent gets a token with grants on public collections only.
- The MCP carries the rule itself, in three layers generated by the server: the instructions sent at connection, one sentence in every document tool's description, and a `usage` field with its instruction on every result. Tests make sure no document tool returns a result without it.

## 9. Agents

- One MCP endpoint. Document tools appear only when the credential can read a collection; `library_context` is the primary one (the matching topics with their best passages, outline and linked topics, `answerable` and `confidence`).
- The instructions teach an agent to read a question: understand the words through the ontology, route to the documents, the data or both, answer with evidence. Every tool description stands on its own for clients that never show the instructions, and every result carries a `next` hint.
- The instructions are short and state the caller's access. Longer methods are **skills**, loaded with `load_skill` only when a question needs one.
- Results are grouped per collection, never merged, each with its usage tag.
- Alfred uses the same tools under the signed-in user's access.

## 10. Isolation tests

Two collections A and B with a unique marker in each. For every entry point (REST, MCP, Alfred, graph, search, export, activity log, job payloads), as a user or token with a grant only on A, the marker of B must never appear in results, errors or counts. The suite fails on any leak.
