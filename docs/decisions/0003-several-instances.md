# 0003. Curltale runs as several instances (Kubernetes and OpenShift ready)

Status: proposed (December 2026). The direction is agreed; decisions 12 to 18 and the implementation notes are first drafts, to be reviewed in
depth before anything is built.

## Context

Curltale runs today as one Docker Compose stack: one app process (web, MCP and, by default, the background jobs), optionally a worker container,
PostgreSQL, and optional sidecars (the browser service, the document converter, an S3 store). Companies that put it on their data platform
([0001](0001-data-access.md), [0002](0002-external-agents.md)) will run it on Kubernetes or OpenShift, with several instances for load and
availability, rolling upgrades, and their platform's own controls.

Some state is already shared through PostgreSQL and works with several instances: browser sessions, the background job queue (jobs are claimed with
`FOR UPDATE SKIP LOCKED`), settings (each process re-reads them within a few seconds), the activity log, and the Library's files when they are kept
in an S3 bucket. Other state lives inside one process and does not:

- rate limits and the sign-in lockout (token buckets in memory);
- the MCP server instructions, refreshed only in the process that published a new model version;
- start-up work (schema update, embedding back-fill) and the hourly purge, run by every process that starts;
- the Library's files and the file databases (SQLite, DuckDB) when they are kept in the local data folder;
- the local embedding model, loaded in each process;
- the new state of 0001 and 0002: personal tokens and their refresh tokens, connections per identity, limits per person and per scope identifier.

## Decision

1. **App instances are stateless.** Every instance can serve any request: web, API or MCP. Anything that must be the same across instances lives in
   PostgreSQL; nothing depends on a request reaching the instance that served the previous one.
2. **PostgreSQL is the shared store; Redis is not required.** Rate limits, the sign-in lockout, limits per person and per scope identifier move to
   PostgreSQL (counters in a small table, updated atomically). Redis may be added later as an option for very high request rates, never as a
   requirement.
3. **Web and jobs scale separately.** The web deployment runs with jobs off (`SERVICE_ROLE=api`); the worker deployment runs the job queue and scales
   on its own. The single-process mode stays the default for Docker Compose.
4. **Work that must happen once happens once.** The schema update at start-up runs under a PostgreSQL advisory lock, so two instances starting
   together do not run it twice. Periodic tasks (the activity purge, the embedding back-fill, the checks of 0001 on personal credentials) run in the
   worker deployment, each under its own advisory lock.
5. **Published changes reach every instance.** The MCP instructions and other caches tied to the published model are read with the version they
   belong to: an instance that sees a newer published version reloads them on the next request. No instance serves a model version older than the
   published one for more than a few seconds.
6. **Files go to object storage.** With more than one instance, the Library's files are kept in an S3-compatible bucket (the cluster's own object
   store or the cloud's); the local data folder is supported for one instance only. File databases (SQLite, DuckDB) are for single-instance and demo
   use and are refused when the app runs with several instances.
7. **Embeddings can leave the app.** Each instance can still load the local embedding model (memory permitting), or the instances can share an
   embedding service (an OpenAI-compatible endpoint or a model server in the cluster). The choice is a setting, as today.
8. **Sidecars become their own deployments.** The browser service and the document converter run as separate deployments, reachable only from the
   app and the worker through network policies (the Kubernetes counterpart of the internal networks of the Compose files), with no access to the
   database and, for the converter, no way out of the cluster.
9. **The images run under the platform's rules.** They run as any non-root user ID with group 0 (as OpenShift assigns), on a read-only root file
   system with writable temporary space, with no capabilities, and expose separate liveness and readiness probes (readiness waits for the database
   and the schema update).
10. **Configuration and secrets come from the platform.** Settings that live in `.env` today come from ConfigMaps and Secrets (or an external
   secret store through the platform's own operator). The master key of 0001 is one of them.
11. **Packaged as a Helm chart**, with values for the app, the worker, the sidecars, object storage, an external PostgreSQL (the cluster's own or a
   managed one) and ingress or OpenShift routes. Docker Compose remains the simple path.
12. **Schema changes are compatible across one release.** During a rolling upgrade, old and new instances share the database. A release only adds
   to the schema (new tables, new nullable columns, new indexes); removing or renaming happens in a later release, once no instance of the old one
   can be running. The start-up update stays idempotent, as today.
13. **Locks and connections work behind a connection pooler.** Clusters often put PgBouncer (in transaction mode) in front of PostgreSQL. Curltale
   therefore uses transaction-level advisory locks only, keeps every `SET LOCAL` inside the transaction that needs it, and does not rely on
   server-side prepared statements across transactions. Each instance has a configured cap on its connections, so the instances together stay below
   PostgreSQL's limit, including the per-identity connections of 0001 (which go to the customer's platform, not to Curltale's database).
14. **Rate limits are one atomic update per check.** A small table holds one row per limit key (client address, user, token, person, scope
   identifier) with its tokens and last refill time; a check is a single `UPDATE ... RETURNING` that refills and takes a token. Old keys are removed
   by the periodic purge. Limits keep their meaning whatever the number of instances; splitting them per instance is not done.
15. **Model backups go with the Library files.** The model backups kept today in the data folder are written to the same object storage as the
   Library's files when the app runs with several instances.
16. **Sign-in state is shared.** The temporary state of the identity-provider sign-in of 0001 (the `state` value, PKCE verifiers, authorization
   codes issued to agents) is stored in PostgreSQL with a short expiry, because the return from the provider may reach another instance.
17. **The browser service needs a stated security context on OpenShift.** Its Chromium sandbox needs user namespaces and the seccomp profile of the
   Compose file, which OpenShift's default security policy does not allow. The chart ships a dedicated security context constraint that an
   administrator grants to that deployment only; without it, the browser service is not deployed (web pages are then fetched without JavaScript,
   as when the service is off). Running Chromium without its sandbox is not offered by default.
18. **A returned job resumes by stage** (moved from [0000](0000-retrieval-quality.md), decision 18). Ingesting a document runs extraction, wiki
   writing, verification, analysis and topic writing; each stage records its result, and a job that returns to the queue (a worker killed in a
   rolling upgrade or scaled down) continues from the last finished stage instead of starting over and paying for the model calls again. With one
   process it matters only after a crash; with several workers it happens at every upgrade.

## Implementation notes (first draft)

- **Probes**: `/api/health/live` answers as long as the process runs; `/api/health/ready` also checks the database, a finished schema update and,
  where configured, object storage. The current `/api/health` stays for Docker Compose.
- **Graceful shutdown**: on termination, a web instance stops accepting requests and finishes the current ones within the grace period; a worker
  stops taking jobs and finishes or releases the running ones (jobs already hold a lease renewed by a heartbeat, so a killed worker's job returns to
  the queue when the lease runs out, and resumes from its last finished stage: decision 18).
- **Logs and metrics**: logs go to standard output as JSON lines (time, level, request, caller, duration, no secrets, no row content); a Prometheus
  endpoint exposes requests, latencies, queue length and age, job outcomes, query times and errors per connection, and model calls.
- **Resources**: chart defaults per deployment (the app with the local embedding model needs about 2 GB of memory; with a shared embedding service
  much less), with requests and limits the administrator can change.
- **Tests**: a Kubernetes test cluster in CI (kind), running the multi-instance tests: shared rate limits, one schema update when instances start
  together, a published version reaching every instance, a sign-in completed on another instance, an instance killed during a question, a rolling
  upgrade across a schema change.

## Simple by default

Docker Compose with one app process stays the default and keeps working as today: everything in this record is needed only when Curltale runs as
several instances. The changes that move state to PostgreSQL (rate limits, start-up lock, model-version reload) apply to both and change nothing
visible for a single instance.

## Consequences

- **Rate limits and lockouts move to PostgreSQL**, with tests that two instances share them.
- **Start-up and periodic work take advisory locks**, with tests that two instances starting together update the schema once.
- **The images change**: no fixed user ID, group-writable paths, read-only root file system, probes. Docker Compose keeps working with them.
- **A Helm chart** and an installation guide for Kubernetes and OpenShift join the documentation; the limits page loses "one app process".
- **Load and failure tests**: several instances behind a load balancer, one killed during a question, a rolling upgrade during work.

## Not decided yet

- Every decision from 12 on and the implementation notes: first drafts, to be reviewed in depth.

- Whether an operator (beyond the Helm chart) is worth providing for OpenShift.
- Horizontal autoscaling rules for the web and worker deployments (by CPU, by queue length).
