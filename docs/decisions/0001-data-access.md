# 0001. Data access is decided by the customer's data platform

Status: accepted (December 2026). Not implemented yet: this record fixes the direction for the releases that build it.

## Context

Curltale AI decides today, by itself, what a caller may see in the data: each field has a sensitivity class, each credential has entitlements, and
the server masks or withholds columns accordingly. It does not filter rows per caller, and it has no notion of who a person is beyond its own
accounts.

Companies that put agents on their data already decide who sees which rows somewhere else: in their database or warehouse (row-level security,
row access and masking policies, catalog rules), often managed by a data security platform, and keyed to groups and attributes held by their
identity provider. These rules differ from company to company and are rarely as simple as "the owner sees their own rows": a planning team may
see a whole segment, a region manager every account in a region. Rewriting them in Curltale would create a second copy that drifts from the first.

## Decision

0. **One source of truth.** Curltale models and queries one governed source: the company's warehouse or lakehouse, a virtualisation layer
   (Denodo, Trino or Starburst, Dremio) or a replicated database. It does not consolidate scattered sources itself; building that layer is the
   company's data-platform work (or a service around Curltale, not the product). One connection is active at a time, as today; the demo database
   used for trying things out stays shared. The modes below are a property of the active connection.

1. **The data platform decides data access.** Curltale runs each query as the caller's own user on the platform; the platform applies the grants,
   roles, row policies and masking attached to that user. Curltale does not evaluate row-level rules itself.
2. **Three modes, set on the connection**, shown on the connector and in every answer's notes so nobody mistakes a shared connection for a filtered one:

   | Mode | Platforms | The database sees |
   |---|---|---|
   | Person's token | Snowflake, Databricks, BigQuery, Microsoft Fabric and Azure SQL, Amazon Redshift; the virtualisation layers Denodo, Trino and Starburst, Dremio | the person |
   | Person's own database account | PostgreSQL (any version, self-hosted or managed), MySQL, MariaDB, ClickHouse, SQL Server | the person |
   | Shared read-only account | any; always for SQLite and DuckDB | Curltale's technical account, column rules only |

3. **Person's token.** Curltale obtains a token for the platform that belongs to the person and runs the query as that person. It exchanges the
   person's identity-provider token (see *Who needs a Curltale account*) for a platform token without asking anything; where
   the platform requires the person's consent first, the person gives it once per connection on a Curltale page. The customer's users, roles and policies stay as they are; the only setup is the one-time trust between the platform and the company's
   identity provider, the same step single sign-on from BI tools needs. Curltale is only the client: it is configured with standard terms (the
   issuer, the audience or scope to request) and depends on nothing the platform runs to check tokens. PostgreSQL's own token sign-in (version 18)
   is not used for now: the Python driver does not expose it yet, and the managed PostgreSQL services differ too much.
4. **Person's own database account.** For databases without token sign-in, each person enters their own database username and password once per
   connection, on a page of Curltale (never in a chat). Curltale tests them by signing in, then stores them encrypted, each with its own key wrapped
   by Curltale's master key. They are never shown again, to anyone including administrators, never logged, and never given to Alfred or agents.
   A person or an administrator can remove them. When a sign-in fails (changed or expired password), the credential stops being used at once, with
   no retry that could lock the account, and the person is asked to enter it again. This mode needs people to have their own database accounts;
   where they do not, the connection stays shared. Curltale never asks a database to let it act as other users: no impersonation, no group-role
   mapping, no change to the customer's database for Curltale.
5. **No fallback to the shared account for people.** On a per-person connection, a person (or an agent acting for them) without a token or
   credential for it gets structure only, never the technical account's view.
6. **Tokens without a person use a technical identity.** Service and external tokens have no person behind them. On any connection they query with
   the connection's own technical identity by default (the one Curltale already stores to read the structure). An administrator can give a token
   its own identity for a given connection instead (a report bot, a portal bot, with narrower access on the platform); Curltale then uses that one.
   External tokens are always scoped by [0002](0002-external-agents.md) on top of it.
7. **Technical identities are machine credentials suited to each platform**, stored like personal credentials (encrypted, never shown, never
   logged): a key pair or an OAuth client for Snowflake, a service principal for Databricks and for Fabric and Azure SQL, a service account for
   BigQuery, IAM credentials or an assumed role for Redshift, a database user and password for self-hosted databases. With OAuth clients, Curltale
   requests a short-lived access token whenever it needs one (the client-credentials flow) and keeps no refresh token. Where Curltale runs in the
   same cloud, workload identity federation (the cloud trusting Curltale's own server identity) is preferred: then no long-lived secret is stored.
8. **Every session is read-only on the database too.** A person's own token or account may be allowed to write. Curltale already accepts only single
   read statements; it also opens every session read-only at the database level where the platform offers it (a read-only transaction in
   PostgreSQL, for example), a setting on Curltale's side, not a change to the customer's database. Where it does not (Snowflake has no read-only
   session setting), the statement checker and the identity's own grants are the barriers, and the documentation says so.
9. **Changing a connection's mode is a privileged, audited action.** Moving a connection from per person to shared widens what everyone using it
   sees: only an administrator can do it, with a warning that says so, recorded in the audit log, and with the four-eyes rule when it is on.
10. **A refusal by the platform reads as withheld.** When the platform refuses a table or column to a person, the answer says it is withheld by
   their data permissions, never that it is empty, zero or missing, and never fails without saying why.
11. **Curltale's roles manage Curltale only**: who edits and publishes the model, manages collections, reviews, changes settings. They do not grant
   access to data.
12. **Column sensitivity and masking stay** as a second line of defence, applied after the platform's own rules. They are no longer the main control.
13. **Documents keep collection grants.** Collections are Curltale's own content and stay governed by Curltale.
14. **No external policy engine.** Policy as code for data lives where the data lives (the warehouse, or the platform the customer uses to manage it).
   Curltale does not call OPA, Cedar or similar to decide data access.
15. **Agents use one of three token types** ([0002](0002-external-agents.md) describes them). With an **internal** token the agent works for a
   signed-in person: each session belongs to the person who signed in, and its queries run as that person under this record. A **service** token
   runs with a technical identity (decision 6). An **external** token follows 0002.
16. **No row content in Curltale's logs for per-person and external queries.** The activity log records who asked, the statement, the number of
   rows and the time, never the rows themselves: otherwise an administrator could read in Curltale what the platform does not let them see, and
   external users' data would be kept in Curltale. Shared connections keep today's behaviour (`ACTIVITY_RESULT_CHARS`).
17. **Rows reach an AI model only where the connection allows it.** The connection has a switch, *Rows may be sent to the AI model*, like the one
   collections have for documents. Off, Alfred does not use the connection's rows (it answers from the model and the documents), and Curltale's own
   model calls never receive them. Agents outside Curltale run on the company's own models, which is the company's choice for that agent.
18. **Tokens Curltale keeps are secrets.** To let an agent keep working without the person present, Curltale keeps each session's refresh token and
   the platform tokens obtained for it: encrypted, never shown, never logged, revoked when the person signs out, removes the session or is removed
   from the identity provider. Curltale never passes the agent's own token on to a platform: it always exchanges it for a token issued for that
   platform. Personal database credentials have no expiry of their own: they are also dropped when the person's identity-provider sign-in can no
   longer be refreshed (the person left or was disabled), checked at least daily, or at once when the identity provider signals it (SCIM).
19. **Stored secrets survive key rotation.** All of them (personal credentials, refresh tokens, technical identities) are encrypted under a dedicated
   master key, separate from the application's signing key and rotatable without losing them (each secret is re-encrypted with the new key).
   Rotating the signing key no longer forces anyone to reconnect.
20. **Technical work runs on a technical account**: reading the structure for the draft model, the model check, synthetic data. Browsing data and
   agent questions always run as the caller.
21. **Answers say they are filtered.** Curltale cannot know how many rows the platform withheld: results are presented as "based on the data you may
    see", never as complete totals.

## Simple by default

A small company keeps today's experience: one shared read-only connection, Curltale's own local accounts for the app, service tokens for agents,
and nothing else to configure. Internal tokens, the per-person modes and the warehouse connectors are added when a company needs them; every token type works out of the box with safe default entitlements. Each step up is opt-in and reversible (moving a connection back to
shared being the audited administrator action of decision 9), and none of them is a prerequisite for starting.

## Who needs a Curltale account

Nothing changes in how the app works today unless an administrator turns single sign-on on: people sign in with Curltale's local accounts, and
existing MCP tokens keep working as service tokens. For agents:

1. **The agent connects with its Curltale token**, as today. The token identifies the agent and carries Curltale's rules. Structure, documents and
   shared connections work with the token alone: nobody signs in.
2. **A person signs in only when per-person data is needed, with the company's identity provider.** At the first question on a per-person
   connection, Curltale answers that a person is needed (MCP's step-up response). The agent opens the sign-in in the browser; Curltale passes the
   person to the company's identity provider (Microsoft Entra ID, Okta, Google, or any OpenID Connect provider) and back, without a login form of
   its own and without ever seeing a password, and issues the agent a personal token tied to both the agent's Curltale token (its client
   credential) and the person. The agent sends that personal token on every later call, so each call says who the person is (Curltale's MCP
   endpoint keeps no session). Local accounts cannot be used for this sign-in; tokens expire and are refreshed as usual.
3. **The token decides, the sign-in only says who.** Column entitlements and collection grants come from the agent's Curltale token, the same for
   everyone using it; the rows come from the platform, from the person's own identity. People who need different documents or column protection through
   MCP use different internal tokens (one per group), or the app.
4. **The same identity reaches the platforms.** Curltale exchanges the provider token for platform tokens (decision 3) using the provider's own
   exchange (on-behalf-of in Entra ID, token exchange in Okta), and the connection pages (*My connections*, consent, entering a database account)
   use the same sign-in in the browser, so the person on those pages is the person behind the agent.
5. **Curltale keeps a minimal record per person**, created automatically on first sign-in, without roles: it holds their platform tokens or database
   credentials, lists their sessions on *My connections*, and names them in the activity log. No account is created in advance.
6. **A Curltale user with roles** is needed only to use the app itself (browsing, Alfred, with per-user column entitlements and collection grants)
   and to manage Curltale (modelling, editing, reviewing, administration).
7. **External users need neither** an identity-provider sign-in nor a Curltale account: the signed statement of [0002](0002-external-agents.md)
   identifies them. **Service tokens** need no person at all.
8. **A company without an identity provider** keeps everything else: the app with local accounts, and agents on structure, documents and shared
   connections. Only per-person data, which exists to carry a company identity to the platforms, is not available to it.

## Single sign-on for the app (optional)

An administrator can turn on sign-in with the company's identity provider for the app itself (*Sign in with Microsoft / Okta / Google*, or any
OpenID Connect provider), reusing the same brokering as for agents. It is off by default: a company without an identity provider, or a small team
happy with local accounts, changes nothing.

- **Turning it on** takes the provider's details (issuer, client id and secret) on the Settings page and a test sign-in before it is saved.
- **Accounts are created at first sign-in** with a default role chosen by the administrator. Roles can also follow the provider's groups (a group
  mapped to a Curltale role); otherwise the administrator grants them as today.
- **Local accounts stay** alongside, at least for the administrators (so a misconfigured provider never locks everyone out), and can be limited to
  them.
- **What it brings**: no passwords in Curltale for those users, the company's multi-factor and access rules, leavers cut off when they are disabled
  in the directory, one identity for per-person data with no separate linking step, and the sign-in most companies require of a business tool.

## Reading a warehouse to draft the model

Cloud warehouses bill per query (data read, or compute time), and their catalogs hold far more than the curated tables an ontology needs.

- **Values read from data are data.** On a per-person connection the technical account sees more than any one person, so anything it reads from
  table data (allowed values, examples) would reach everyone who can read the model. Exploration therefore defaults to *structure only* on
  per-person connections too, and whatever is taken from data is marked as such and reviewed before it is published.
- **Scope first**: the connector asks which catalog and schemas (or project and datasets) to read; nothing outside the scope is read.
- **Structure only by default** for the warehouses and the virtualisation layers: tables, columns, types, comments, tags, declared keys, sizes and
  partitions from the catalog, and the descriptions and tests of a dbt project when there is one. No query reads table data. Allowed values come
  from comments, dbt `accepted_values` tests or the modeller; relationships from declared keys and column names, all marked for review.
- **Sample data** stays the default for the databases Curltale reads today (PostgreSQL, MySQL, MariaDB, ClickHouse, SQLite, DuckDB). One setting
  per connector, *Exploration*, switches between the two.
- **The model check is opt-in** on a warehouse, check by check, with its estimated cost shown first.
- **Every query Curltale sends carries a hard limit** (data read, time), set with the platform's own controls; the activity log records its cost.

## How a person connects (agents and the app)

- **Connecting an agent**: the agent is configured with Curltale's MCP address and its Curltale token, as today. The first time a question needs
  per-person data, it opens the company's sign-in in the browser; the person signs in as they do for any company application. No password passes
  through the chat or through Curltale, and from then on the agent's calls carry that person.
- **A data question on a per-person connection** without a token or credential yet returns an action instead of data: a link to a Curltale page,
  where the person (signed in with the same identity provider) consents to the platform (token mode) or enters their database account
  (personal-account mode), then asks again. Clients that support MCP URL elicitation show it as an "open to continue" prompt; others show the link
  as text. Credentials are never requested through the chat or an in-chat form.
- **`get_access`** lists each connection with its state for this person (connected by token, needs your database account, shared), and every data
  answer names who ran the query ("queried as alice@corp.com on Finance DB; rows limited by your database permissions").
- **Expiry and revocation** produce the same link the next time the connection is used.
- **In the app and Alfred**: people keep signing in to the app with local accounts. To use a per-person connection there, a person links their
  company identity once on *My connections* (the same identity-provider sign-in as for agents, brokered by Curltale); browsing and Alfred then
  query as that identity. The page lists each connection, its state, and *Remove*, and the linked identity can be unlinked. Where the app itself uses
  single sign-on, the identity is already there.

## Consequences

- **Curltale brokers the sign-in to the company's identity provider instead of running one**: it redirects to the provider, validates what comes
  back (OpenID Connect), issues the agent's personal token and uses the provider's token exchange for the platforms. There is no Curltale login
  form and no password for agents. The person behind an agent, on the
  connection pages and on the platform is the same identity, so Curltale's log and the platform's log name the same person.
- **Connections are per identity**, never shared between callers; query results are never cached across callers. Today's small pools per
  entitlement level become connections per identity with an idle timeout and a cap per person and per connection, so many people (and their
  agents) do not hold many open sessions, which on a warehouse can also keep compute running.
- **New connectors**: the warehouses chosen from a coverage study (identity providers and platforms that cover most prospective customers), each
  with its identity method, dialect and metadata reader.
- **Positioning moves up a tier**: from team and department deployments over operational databases to company data platforms, always over one
  governed source of truth. Building that source (consolidating scattered data, a semantic layer) stays outside the product, as the company's own
  work or a service around Curltale. The whitepaper and
  the limits page change when this ships.
- **The audit trail** names the person in the platform for per-person connections; on shared connections the database sees Curltale's account.
  Curltale's activity log always names the person.
- **Row-level access needs either a token-capable platform or personal database accounts.** Otherwise the connection is shared and column rules
  are the only protection.
- **Curltale holds people's database passwords** in personal-account mode: a valuable target, hence the separate keys, no display, no logging and
  immediate revocation. Companies that forbid it keep the connection shared.

## Build order

1. Token types (service, internal, external); existing tokens become service tokens.
2. Sign-in brokering for internal tokens: MCP step-up, redirect to the company's identity provider, the personal token, the minimal record per
   person, *My connections* (including linking a company identity for app users), the dedicated master key for stored secrets.
3. Per-person connections: connections per identity, the personal-credential vault, technical identities per connection and per token, the
   connection-mode setting with its audit.
4. Warehouse and virtualisation connectors (Snowflake first, then Databricks and BigQuery, then Fabric and Azure SQL, Denodo, Trino and Starburst,
   Dremio, Redshift): token exchange, machine credentials, catalog-only reading, cost caps.
5. External channels ([0002](0002-external-agents.md)): the channel editor, signed-statement checking, the scope step in the query rewriter with
   its escape tests, the reduced model view.
6. Single sign-on for the app, enabled by an administrator (optional, off by default).
7. Documentation, whitepaper and limits page, when each step ships.

## Running several instances

Shared state for rate limits, sessions, tokens and limits per person, and running on Kubernetes or OpenShift, are decided in
[0003](0003-several-instances.md).

## Coverage study (December 2026)

- Identity providers: Microsoft Entra ID leads, Okta second, Google Workspace third, in every source consulted, though shares differ with what is
  measured. Entra ID, Okta and Google, plus generic OpenID Connect and SAML, cover the large majority.
- Platforms: Snowflake, Databricks, BigQuery, Amazon Redshift and Microsoft Fabric are the five every source names; shares vary too much to rank
  them. All five accept a person's token (Snowflake External OAuth with Entra and Okta; Databricks OAuth on behalf of the user; BigQuery workforce
  identity federation; Redshift through AWS IAM Identity Center; Fabric and Azure SQL with Entra).
- Virtualisation layers: Denodo, Trino (with Starburst, its commercial distribution) and Dremio are the most common single sources over
  scattered data, and they are supported as connectors. Trino and Starburst accept OAuth and JWT tokens, Dremio accepts OAuth tokens through token
  exchange, and Denodo supports OAuth (as well as Kerberos and SAML): all use the person's-token mode. Where an installation has token sign-in turned
  off, they fall back to the person's own account. The exact client support of each is verified when its connector is built.
- PostgreSQL: the bundled libpq (18) supports OAuth, but psycopg 3.3 does not expose it; a draft for psycopg 3.4 adds one process-wide hook. Managed
  services differ (Cloud SQL and Azure accept tokens in place of a password; Amazon RDS tokens are tied to AWS identities, not directly to a person).
- Suggested order: Snowflake, then Databricks and BigQuery, then Fabric and Azure SQL, then the virtualisation layers (Denodo, Trino and
  Starburst, Dremio), with personal database accounts for the self-hosted databases; identity-provider sign-in for internal tokens (Entra, Okta, Google, any OpenID Connect provider) comes first, as
  every per-person mode depends on it.

## Not decided yet


- The final order of platforms (the study suggests one; customer conversations settle it).
- Whether PostgreSQL token sign-in is added once psycopg ships it.
- Whether Kerberos delegation (password-free, for Active Directory shops on PostgreSQL and SQL Server) is offered later.
- Which MCP clients support a sign-in requested in the middle of a session (MCP's step-up response) with a pre-registered client credential, and
  the setup guide for each.
