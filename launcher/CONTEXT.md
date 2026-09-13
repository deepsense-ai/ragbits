# Serving & Ops

The launcher, execution providers and deployment, the served instance's operational face, and
replication at both ends: the instance writes the outbox, the launcher hosts the aggregate. Home
of `launcher/`; also speaks for the replication modules under `core/rb2/src/rb2/history/`,
`contract/`, `infra/` and `docker/`.

## Language

### The launcher

**Launcher**:
The resident Rust process for one project. It supervises that project through one execution
provider, fronts its requests, authenticates operators and hosts its aggregate. Configuration and
state are project-local by default. The optional `extensions/ragbits-hub` executable registers
independent server addresses and centrally manages them through authenticated remote APIs.
_Avoid_: server, orchestrator, control plane, daemon (bare)

**Agent**:
The unit the launcher registers, runs and routes: one registration, one URL prefix, one
database file per instance. Conversation's *agent* — a registered name inside it — is a
different word.
_Avoid_: project, app, service, endpoint, workload

**Agent image**:
An OCI image that satisfies the agent-image contract — the agent's code, dependencies, built
frontend and HTTP server, with no launcher inside.
_Avoid_: project image, build

**Registration**:
The launcher's record of one agent, created by a submission and held in the registry.
_Avoid_: declaration, deploy, install

**Declaration**:
An `[agents.<name>]` table in `config.toml`, create-only: consumed and withdrawn at `up`, never
overwriting a registration, its absence never deleting one.
_Avoid_: config entry, registration

**Submission**:
What `ragbits add` and `ragbits submit` send — the JSON spec an agent is registered from.
_Avoid_: push, build request, deploy

**Registry**:
The launcher's durable record of registered agents — spec, revisions, ports and env — in
`registry.redb`.
_Avoid_: image registry, database, config

**Image registry**:
The OCI registry an agent image is pushed to and pulled from.
_Avoid_: registry (bare), repository

**Revision**:
One named image (or path) of an agent with a routing weight; today the table is fixed at
registration.
_Avoid_: version, release, deployment

**Instance**:
One running process of an agent, named `{agent}--{revision}-{replica}` and identified by
`RAGBITS_INSTANCE_ID` as the launcher set it; the lease owner in replication.
_Avoid_: workload, pod, process, replica (bare)

**Replica**:
One of the N instances a revision runs; the ordinal in an instance name.
_Avoid_: copy, node

**Cohort**:
The routing key a request carries — cookie, session id, authorization header, or one the proxy
mints — hashed into a weighted revision bucket and a replica so one user keeps landing on one
instance.
_Avoid_: session, sticky session, affinity

**Agent URL**:
The public origin of an agent, `{public_url}/{agent}/` or its `domain` override.
_Avoid_: `chat_url` (the code name), endpoint address

**Deployment**:
One launcher installation with its one execution provider, fixed at boot.
_Avoid_: environment, cluster, redeploy (the home menu's stop-and-start), deploy (placing an
image)

**Remote**:
A named launcher a developer's CLI addresses over the network in place of the local one; the
remote's edge decides who may act.
_Avoid_: remote execution provider, remote server

**Console**:
The launcher's operator UI — one project's standing, analytics, conversations, reports and
workflows, its configuration, and the launcher's own users and roles — served by the launcher and
gated by the administrator. It is about one project at a time: the root project, else the only one,
else the operator's pick (ADR 0108).
_Avoid_: admin panel, dashboard (Analytics' word for a layout), admin UI, fleet view

**Signed token**:
The short-lived, scoped, Ed25519-signed token every call the launcher makes into an agent
carries; it answers "did this come from the launcher", never "who is asking".
_Avoid_: launcher token, bearer (bare), API key

**Project token**:
The long-lived, project-scoped, Ed25519-signed token an instance presents *to* the launcher to read
its own project's configuration; it answers "which project is asking", never "who". Beside the
aggregate token in shape and direction, and separate from it so that whether a deployment
replicates has no bearing on whether an operator can configure it.
_Avoid_: signed token (that one goes the other way), project credential, config token

### Execution providers

**Execution provider**:
What answers *where* an agent's instances run — asked by the launcher, never described by it;
one per deployment, chosen by `[provider] kind`.
_Avoid_: provider (bare), runtime, backend, environment

**Local execution provider**:
The built-in execution provider that runs instances as child processes on the launcher's host.
_Avoid_: local mode, dev provider

**Remote execution provider**:
An execution provider reached over the execution-provider contract; `kubernetes` is what one
reports about itself, never a launcher-side kind.
_Avoid_: remote (a named launcher), kubernetes provider (as a kind)

**Kubernetes provider**:
The shipped remote execution provider, which materialises instances as StatefulSets.
_Avoid_: k8s backend, cluster provider

**Contract**:
A versioned, fixture-backed document both sides test against — the execution-provider contract
and the agent-image contract; a behaviour outside it is not promised.
_Avoid_: spec (bare), API, interface

**Shutdown budget**:
How long an instance has between SIGTERM and being killed, *as the instance is told it* — stated
by whoever runs it, because only they know. The same duration seen from the other side is the
grace period the environment grants; the budget is what the instance sizes its teardown against.
_Avoid_: grace period (the granting side of the same duration), timeout, shutdown window, drain
(the replication one)

### Replication

**Write-ahead store**:
What an instance's local redb file is under replication: the only write path and the
authoritative copy of everything the aggregate has not yet acknowledged.
_Avoid_: cache, local copy, buffer

**Replication outbox**:
The per-instance queue of committed envelopes of every kind, one row per journaled transaction,
written inside that transaction.
_Avoid_: queue (bare), turn queue, pending turns

**Drain**:
The instance's shipping of outbox envelopes to the aggregate, in outbox order, after commit;
it takes and renews leases and never touches the append path.
_Avoid_: sync, flush, upload

**Envelope**:
The unit of replication: its kind, ids, tenant and conversation, lease generation, instance,
seq, rows and blob refs. Applied idempotently, one transaction each.
_Avoid_: batch (a delivery unit only), message, event

**Envelope kind**:
One of three: a **turn envelope** (a committed turn; fenced), a **change envelope** (any other
journaled write; unfenced) or an **erase envelope** (a scope deletion; unfenced, no rows).
_Avoid_: type, operation

**Conversation lease**:
The aggregate's record of which instance replicates a conversation — owner, generation, expiry,
last replicated seq — taken and renewed by the drain at ship time, never before the append.
_Avoid_: lock, ownership, claim

**Lease generation**:
A counter incremented on every takeover of a conversation lease.
_Avoid_: epoch, version

**Pre-lease generation**:
Generation 0: what an envelope carries for a conversation never leased, or for no conversation
at all.
_Avoid_: null generation, initial epoch

**Fencing**:
The aggregate refusing a turn envelope whose generation is not the lease's current one; change
and erase envelopes are never fenced.
_Avoid_: rejection (bare), conflict, stale write

**Contest**:
A lease held by another live, renewing instance; the drain waits up to 300 s before shipping to
be fenced.
_Avoid_: split brain, race

**Loss window**:
The span of committed writes an instance holds that the aggregate has not acknowledged: one
round-trip when nothing is held, up to the contest wait for a contested conversation, one
backoff while an envelope in the batch is held.
_Avoid_: lag, durability gap

**Eviction**:
Deleting the replay class — events, messages, blob links — of an acknowledged, idle conversation
from the local file; never the conversation row, memory or blob bytes.
_Avoid_: retention, compaction, purge, cleanup

**Backfill**:
The one-time reconstruction of an instance's existing rows into envelopes through the outbox,
under the pre-lease generation.
_Avoid_: bundle, migration, import, export

**Replicating table**:
A table whose rows ride envelopes — every table unless it opts out; only derived indexes and
nonces do.
_Avoid_: synced table, mirrored table

**Tombstone**:
The row an erase leaves on the aggregate so a later envelope for the scope is refused.
_Avoid_: gravestone (the instance's, Conversation), marker

### The aggregate

**Aggregate**:
The launcher-hosted durable, agent-scoped copy of what every instance recorded; optional, and
never on the write path.
_Avoid_: the rollup (`rb2.history.aggregate`, a Python module), central database, cache,
warehouse

**Aggregate store**:
The seam through which the aggregate is written and read.
_Avoid_: aggregate API, storage layer

**Aggregate engine**:
The storage behind the aggregate store — SQLite on the launcher's disk.
_Avoid_: backend, database (bare)

**Blob store**:
The seam for replicated blob bytes — a directory on the launcher's disk.
_Avoid_: bucket, object store, file store

**Aggregate token**:
A per-agent, long-lived credential the launcher mints so an agent's instances can reach the
aggregate API and nothing else; the one credential that crosses the execution-provider seam.
_Avoid_: launcher secret, service token
