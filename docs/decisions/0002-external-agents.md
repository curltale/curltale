# 0002. Agents serving external users are scoped from root entities

Status: accepted (December 2026). Not implemented yet: this record fixes the direction for the releases that build it.

## Context

[0001](0001-data-access.md) covers internal users: people in the company's identity provider, whose own identity reaches the data platform, which
decides what they see. Some agents serve people outside the company instead: the users of a portal, a partner extranet, a support chat. They are not
in the company's identity provider, have no account on the data platform, and must each see only their own slice of the data, whatever they type
into the conversation. A language model can be talked into almost anything, so the limit cannot come from the conversation or from the agent: it
has to come from the company's own system and be applied to every query mechanically.

Curltale does not know what that slice is called in each company (an account, a tenant, a supplier, a patient, a franchise), and must not assume a
"customer" exists in the model.

## Decision

1. **Every MCP token has a type, set when an administrator creates it**, and the type tells Curltale what each call must bring. Agents are
   governed like people before they touch any data: a token has a name, entitlements, collection grants, limits, an activity log, and can be
   revoked. The MCP endpoint is the same for all; the token decides the rules, never the agent.

   | Token type | Each call must bring | Data access |
   |---|---|---|
   | **Service** | nothing more | the service identity set on the token, on the platform or the shared account |
   | **Internal** | nothing more for structure, documents and shared connections; for per-person data, a person signed in with the company's identity provider | as that person, under 0001 |
   | **External** | a valid signed statement with the scope | scoped from the roots, under this record |

   An internal token is shared by any number of internal users: when per-person data is needed, each one signs in from their agent with the company's identity provider, and each session belongs to the person who
   signed in. Sessions are listed for the person and for administrators, per token, with the client that holds them, when they were last used and
   how much they are used, and anyone can remove a session without touching the token. A session can be kept for as long as the person's work needs
   it (an agent working in the background for them); a maximum session age can be set per token where a company's policy requires it, off by
   default. An agent that serves several people uses an external or a service token, not someone's internal session: the token creation screen says
   which type fits which agent. Tokens created before this record become service tokens and keep their behaviour.
2. **External users come through an external channel** (a customer portal, a supplier extranet, a support chat), set up once by an administrator
   and used by any number of external users. An external token is bound to exactly one channel; a channel never falls back to the internal rules.
   Its queries run with the connection's technical identity, or with the token's own identity for that connection when the administrator gives it
   one (decisions 6 and 7 of [0001](0001-data-access.md)); an identity with read access to the exposed tables only is a second safety net.
3. **A channel is rooted in one or more entities of the model.** The administrator chooses the root entities, any entities, and for each the claim
   that carries its identifiers. A conversation's scope is one identifier or a set of them per root (a user who may see several accounts, for
   example). Each exposed entity names the root or roots that scope it; when several do, all their conditions apply (the rows must belong to the
   user's supplier and to one of the user's sites), which can only narrow. Widening across roots is not offered. If a conversation's statement
   lacks the identifiers of a root an entity needs, that entity is refused for the conversation.
4. **The scope comes from a signed statement, never from the conversation.** The company's application authenticates its external user and, for
   each conversation, sends Curltale a short-lived statement signed with the company's key: the channel, the identifiers per root, the external
   user's identifier (for audit), an expiry, and Curltale as the audience. Nothing else: how the agent answers (language, tone, what the user may be
   told) belongs to the agent and the channel's implementation, not to Curltale. Curltale verifies the signature against the key registered for the
   channel (or its published key set), the expiry and the audience. The statement travels with the connection, never in tool arguments, so the model
   can neither see nor change it. A token bound to a channel without a valid statement gets no data. The identifiers are validated and always
   passed to the database as query parameters, never written into the SQL text; keys are rotated through the channel's published key set.
5. **Only what the roots reach, everything they reach by default.** An entity can be exposed only if it is reachable from its roots through
   relationships of the model, and only through links marked *confirmed*: an optional or unreliable link could leak rows or drop them, so it cannot
   carry a scope. By default every entity its roots reach is exposed and scoped; the administrator can remove any of them.
6. **The model chooses the paths.** Each exposed entity is scoped along the path the model itself chooses for joins (confirmed links only, the best
   path by the model's own rules, chosen the same way every time). The channel editor shows the path of each entity, and the administrator may pin
   a different one but never has to. Whatever the path, the condition ties every row to the root identifiers: a path changes which of a root's rows
   count, never lets in another root's.
7. **A channel follows the model until the administrator governs it.** A new channel is *automatic*: each publication of the model updates it,
   exposing newly reachable entities and adopting the model's new paths. As soon as the administrator changes anything (removes an entity, pins a
   path, marks an entity shared), the channel becomes *governed*: publications no longer change it by themselves; a newly reachable entity is shown
   as new and not exposed until the administrator adds it, and a changed or broken path withdraws its entity until the administrator confirms it.
   The administrator can switch a channel between automatic and governed at any time. Every channel keeps a history of what each publication
   added or changed.
8. **Shared reference data is explicit.** Entities owned by no root (a country list, a public catalogue) can be exposed unscoped only when the
   administrator marks them *shared*. Anything exposed and not marked shared is scoped.
9. **Every query is rewritten with the scope, and fails closed.** Curltale already parses and rebuilds each statement. For a scoped caller it adds
   the condition that ties each table reference to the root identifiers along its path (in subqueries and common table expressions too),
   as a filter that can only narrow: a path through a many-to-many relationship returns the rows linked to the root, never more. A table that is not
   exposed, or whose scope cannot be applied, is refused, never run unscoped. Tests prove both, on every release.
10. **Every query is tagged with the channel and the external user**, using the platform's own means (query tags, labels, the application name or a
   comment), so the platform's logs show who outside the company was behind each query. This needs no change to the customer's database.
11. **An external channel sees only its part of the model.** `describe`, `search`, `plan_query` and every hint about related documents show only
   the exposed and shared entities, with their fields as the token's entitlements allow, and only topics from collections tagged *public*. Internal
   entity names, descriptions, examples and topics are not visible to it.
12. **The rest of an external channel uses existing controls.** The token's entitlements limit columns (typically no confidential or restricted
   fields, masking as usual); documents come only from collections tagged *public*, with *Show sources* off; answers have a row cap; rate limits
   apply per scope identifier as well as per token; every question is logged with the channel, the external user and the scope identifiers.

## Simple by default

A small company should get a working external channel with almost no configuration. The required steps are: create an external token, choose the
root entity and the claim, review what it exposes, activate. Everything else has a safe default: all reachable entities exposed and scoped along the
model's own paths, the channel following each publication of the model until the administrator governs it, the external token's entitlements without confidential or restricted fields and with personal fields masked,
documents only from public collections, and the usual limits. Every default can be narrowed later; nothing is widened without the administrator.

## Why Curltale enforces this itself

0001 leaves row-level rules to the data platform because internal rules differ from company to company. External scoping is the opposite: a few roots,
fixed keys, one shape of condition along the model's own paths, which Curltale can enforce deterministically, and which the platform cannot do alone because it
does not know who the external user is. Keeping it narrow (roots, confirmed paths only, every row tied to the root identifiers, shared entities marked explicitly) is what
keeps it safe.

## Not part of this decision

- **How the agent answers.** Curltale provides data and documents through MCP, scoped as above. The user's language, tone, personalisation and what
  the agent may say belong to the agent and the channel's implementation.
- **Enforcement inside the customer's database.** Passing the scope to the database's own row rules would need the customer to write those rules
  in their database, and Curltale does not ask for changes to the customer's database. Curltale's scoping stands on its own, with its tests.

## Consequences

- **Token creation asks for the type**, and an external token for its channel; existing tokens become service tokens.
- **Administrators get a channel editor**: the root entities and their claims, the signing key, whether the channel is automatic or governed, the
  exposed entities with their paths (new ones flagged on governed channels), the shared entities, the entitlements and collections, the limits and
  the history. It shows, for each entity, why it is exposed and through which path, and removing one is a single action.
- **Model publication updates channels**: automatic channels follow it and record what changed; on governed channels a broken or changed path
  withdraws the entity and says so.
- **The company integrates once**: its application signs a statement per conversation. Curltale documents the format (a standard signed token)
  and provides an example.
- **The query rewriter grows a scope step**, with tests that try to escape it (other identifiers in the question, joins to unexposed tables,
  subqueries, unions, set operations, identifiers crafted to break the SQL) and must all be refused or narrowed.
- **The model tools grow a channel view**, with tests that an external token never sees an unexposed entity or an internal topic.

## Not decided yet

- Documents belonging to an external user (their own contracts or tickets): collections stay public-only until document scoping by root is decided.

- The exact format of the signed statement and how the company's application obtains it (an example integration is part of the work).
