---
name: follow-connections
description: "Use when the question asks for everything about one named thing (a customer, product, plan or process), or how two things relate: what depends on, affects, replaces or is part of what. Not for a question one search answers."
needs: any
---
# Follow connections

The organisation's memory is linked four ways:
- topic to topic: `library_traverse`, optionally only some `relations` (`library_context` already returns `related`);
- topic to data: a topic's `model` list names its entities;
- entity to entity: `join_path` (without a target: every direct link);
- topic to documents: `library_topic_sources`.

1. Start from the thing itself: `describe` it, and `library_context` for what the documents say.
2. Go one hop at a time, only along links the question needs. Two hops are usually enough.
3. The records around one named thing: its entity as the grain with every related entity in ONE `plan_query`, then ONE `query_data` filtered by the name.
4. A link marked optional or unreliable can be empty: an empty result there does not prove nothing exists. Say so.

Show the path in the answer: the topics and entities you went through and how they connect. Report, without resolving it, a document that contradicts the ontology or another document.
