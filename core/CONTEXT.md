# Conversation

The turn record and everything derived from it: how a served conversation is run, recorded,
remembered, replayed and deleted. Home of `core/rb2` and `core/rb2-db`; also speaks for the
fold in `channels/web/packages/agui*` and the adapters under `adapters/rb2-adapters-*`.

## Language

### The conversation

**Conversation**:
The whole exchange between one user and one agent, identified within a tenant and pinned for
life to the agent that started it.
_Avoid_: thread (on the wire it is `thread_id`), chat, session

**Parent conversation**:
The conversation another one was started from, recorded on the child's row when its first turn
creates it and never changed after.
Only the writer's own live conversation can be a parent; any other id the client names is ignored.
Erasing a parent leaves its children unless the owner chooses to take them along.
_Avoid_: source conversation, origin, thread parent

**Child conversation**:
A conversation that names a parent. It is an ordinary conversation in every other way, with its own
memory, turns and shares. The sidebar lists it under its parent while both are in the same list, and
top-level otherwise.
_Avoid_: sub-conversation, nested conversation, sub-agent run (that is a run inside a turn)

**Turn**:
One user message and everything the agent does in response — its events, usage, model calls,
memory and extension state — recorded as one unit or not at all.
_Avoid_: exchange, request, step

**Turn status**:
The one persisted outcome of a turn that reached the record: `active`, `error`, `cancelled` or
`deleted`.
_Avoid_: state, result

**Run**:
One agent execution on the wire, opened and closed by lifecycle events. A turn is normally one
run; a resume run is a recorded turn that carries no new user input.
_Avoid_: invocation, call, request

**Conversation claim**:
Admission for one producer, held until its task finishes. The database rejects a competing
claim for the same tenant and conversation. PostgreSQL also validates ownership before
record writes, so a replaced claimant cannot commit stale history.
_Avoid_: write transaction (a claim spans the run; a write transaction never does)

**Delivered prefix**:
The events the client had received when a turn was cancelled; what a cancelled turn records.
_Avoid_: buffer, partial response

**Interrupt**:
A run finishing early because the agent needs the user — a confirmation or an escalation —
answered by a resume on the next run.
_Avoid_: pause, human-in-the-loop stop

**Resume**:
The client's answer to the interrupts of the run that just ended, carried on the next run's
input; the user decided something, they did not type something.
_Avoid_: continue, retry

**Confirmation**:
The user's approval gate on a tool call, pending until confirmed or declined.
_Avoid_: approval, consent

**Escalation**:
The hand-off of a conversation out of the agent to a human; the agent's part of the exchange
ends there.
_Avoid_: handover, transfer

### The wire

**Wire event**:
An AG-UI protocol event streamed from server to client during a run and stored verbatim in the
event log.
_Avoid_: message, frame, packet

**Custom event**:
A `ragbits.*` CUSTOM wire event, reserved only where AG-UI has no native shape. The reserved
names are `reference`, `usage`, `followup_messages`, `conversation_summary`, `image`,
`artifact`, `document_source`, `annotations` and `subagent`; the namespace stays `ragbits` on the wire
whatever the product is called.
_Avoid_: app event, signal

**Turn event**:
A CUSTOM wire event agent code adds to the turn it runs in with `rb2.emit_event`, named after
the emitting extension's id (`connections.required`), never `ragbits.*`. The runtime
streams and logs it as soon as it is emitted — while the tool that emitted it is still running
— and always ahead of the adapter's next event, so it lands before `RUN_FINISHED` and
replays like any streamed event.
Not a custom event (those are core's reserved names), and not an `after_commit` emit, which is
live only.
_Avoid_: side event, notification, artifact (that carries bytes)

**Log-only record**:
A CUSTOM entry the runtime stores at the head of a turn and never streams: `ragbits.user_message`
(what the user sent — with its `author` when a write grantee wrote it, and its `speaker` when the
turn runs as a location) and `ragbits.resume_decisions` (which interrupts a resume answered, and how —
an answered question is `answered`, never a decline). Not a custom event: no adapter emits one, the runtime drops one an agent yields, and
replay folds them by name. A cancelled turn keeps them ahead of its delivered prefix.
_Avoid_: hidden event, metadata event

**Local entry**:
A log entry the client appends itself rather than receives: the user's message, a confirmation
response, a cancellation.
_Avoid_: client event, synthetic event

**Event log**:
The ordered record of a conversation's entries — what the user saw — and the only source its
state is folded from.
_Avoid_: transcript, history (bare), message list

**Redaction**:
Replacing a credential in an event with a labelled placeholder as the event log is written, so
the stored and replicated record never holds it. Applies to the event log alone — agent memory is
what replays into the model, and is never rewritten. Not erasure, which deletes a
scope on request.
_Avoid_: scrubbing, masking, sanitisation, anonymisation, erasure (a different decision)

**Fold**:
The pure, deterministic reduction of an event log into conversation state, the same during
live streaming and replay. Nothing outside the fold invents state.
_Avoid_: mapper, translation layer (`reducer` is the file name, not the term)

**Timeline item**:
One visible block of the rendered conversation produced by the fold — a message, a tool call, a
plan, a card. Many events collapse into one item; none is stored.
_Avoid_: message (for a block), component

**Subagent card**:
The timeline item that makes a multi-agent fan-out visible, one row per subagent, folded from
the activity events an agent emits about its own sub-runs. A status board the application writes
by hand; a declared sub-agent's run is a *sub-agent item* instead.
_Avoid_: agent tree, task list

**Sub-agent**:
An agent written in its own SDK and declared to ragbits (`app.subagent`, `rb2.declare_subagent`)
with a name, a description, a typed input and the SDK agent's structured output, so another agent
can call it — usually as a tool — and the console can list and run it. Not the
Conversation *agent*: a sub-agent has no conversation, memory or roster of its own.
_Avoid_: child agent, worker, delegate (as a noun), subagent (in prose)

**Sub-agent run**:
One execution of a sub-agent inside a turn: a full AG-UI run, `RUN_STARTED` (naming the turn's run
as `parentRunId`) to `RUN_FINISHED` with the structured output as `result`, each event wrapped in a
`ragbits.subagent` envelope that names the run, the sub-agent and, on its start, the input and the
delegating tool call. Folded into a *sub-agent item* that holds the run's own conversation. Its
model calls bill the turn as `purpose="subagent"`. A **console run** is one an operator starts from
the console, outside any turn: its events stream to the console unwrapped, then its result,
and it bills nothing.
_Avoid_: nested turn (it records nothing of its own), sub-turn, child run; test run (for a console run)

**Sub-agent driver**:
An adapter's way to run its SDK's agent as a sub-agent: its events as AG-UI, then the structured
output and the model calls it made. Exposed as `subagent_driver` by the adapter module.
A driver can take the validated input model directly through `stream_input`. An explicit
application prompt always goes through `stream`.
_Avoid_: runner (that is the history path's), sub-agent adapter

**Document source**:
A document used to produce a particular assistant answer, cited beneath that answer and opened
for reading on demand. Distinct from an artifact, which the agent produced.
_Avoid_: attachment, generated file

**Scenario**:
A pre-recorded event log replayable through the fold without a server; the executable examples
of the protocol.
_Avoid_: fixture, recording

### The two histories

**Agent memory**:
The SDK-native, opaque record the agent reasons over, kept per conversation, never derived
from the event log and never shown to the user.
_Avoid_: context, state, transcript, history (bare)

**Memory journal**:
The storage model for agent memory: an append-only sequence of entries and checkpoints per
conversation, one seq per turn, whatever SDK produced it.
_Avoid_: memory blob, snapshot store, journal-shaped SDK (the shape is the SDK's, the journal is
ours)

**Memory stamp**:
The native format and SDK version on a journal entry or checkpoint. The format
(`MemoryStamp.sdk`) matches the adapter’s `framework`. The adapter’s `sdk` is the
serving name pinned to the conversation. Several names can use the same format.

**Memory snapshot**:
The shape in which an SDK hands memory over whole after every turn; stored as a delta against
the state that was loaded.
_Avoid_: snapshot (for a checkpoint), dump

**Entry**:
A native per-turn memory delta appended after the newest checkpoint.
_Avoid_: row, delta (bare), event (an event-log entry is a different thing)

**Checkpoint**:
A full rewrite of a conversation's memory at a seq, written by an adapter after compaction or by
the runtime after a head race; reads restart from the newest one and earlier rows are kept as the
conversation's rewind depth.
_Avoid_: snapshot, save point

**Compaction**:
An adapter shrinking the SDK's context after a context-limit error, then writing a checkpoint;
it never touches the event log.
_Avoid_: summarisation, compaction

**Session mirror**:
The durable mirror of an SDK-native transcript that an adapter opts into beside the journal; the
core sees an opaque append/load contract, not the SDK.
_Avoid_: session store (the auth one is Identity's), Claude sessions (the table name)

**Staged checkpoint**:
Mid-run SDK state a runtime writes through the host's `checkpoint` operation, held under that
run's `(run_id, generation)` fence until a commit promotes it into the session mirror or the run's
end discards it. Never history, and never reachable from another run.
_Avoid_: checkpoint (bare — that is the memory journal's), draft turn, pending write, uncommitted
turn

**Memory policy**:
An adapter's declaration of who persists its agent memory — journalled by the core (the default)
or self-managed by the SDK through the session mirror; read before the run, never per turn.
_Avoid_: needs_session_store, capability flag

**Memory outcome**:
What one turn did with its agent memory, as one discriminated value: an app-cut or adapter-cut
delta, a rewrite, self-managed, or no memory with its reason.
_Avoid_: new_memory, checkpoint field, memory output fields

**Unharvested turn**:
A turn whose agent function never yielded the result handle its memory and usage live on; the
reply was delivered, nothing was recorded, and the turn is stamped rather than counted as a free
success.
_Avoid_: failed turn, free turn, lost turn (bare)

### Adapters and agents

**Adapter**:
The seam that makes one agent SDK servable: a run request plus stored memory in, wire events
plus new memory and usage out. It may end a run with a terminal `RUN_ERROR`, hands over produced
artifacts before `RUN_FINISHED`, and reports usage per model.
_Avoid_: framework, integration, driver, connector

**SDK**:
The agent framework family an adapter serves — Claude Agent SDK, OpenAI Agents, Pydantic AI,
LangGraph, Pi or ragbits v1. The SDK determines the shape of memory.
_Avoid_: provider, framework (the code field `framework` names the adapter)

**Agent**:
The registration name an adapter answers to — registered by `app.add_agent`, `app.agent` or
`app.add_adapter`. The name identifies the roster and stays pinned to each conversation.
The launcher's *agent* is a different word (Serving & Ops).
_Avoid_: `sdk` (the column name), project, model, bot

**Agent function**:
A handler that returns an async iterator of SDK events. With `app.agent` the author declares
the turn inputs the handler uses by name. With `app.add_agent` the SDK adapter supplies the
handler for a reusable object or a per-turn factory; a reusable object registered without
`framework` takes the one installed adapter whose `agent_runner` accepts it. The adapter can call either function with
`user_input`, `agui_history`, `agent_history`, `user_context` and `settings`. Adapters always pass
`settings` as a dict; a handler that annotates it with a pydantic model class receives that model, validated
by the wrapper registration puts around the handler.

**Reserved sdk**:
An `sdk` an extension declares (`Extension.reserved_sdks`, spelled under `ragbits.`) for conversations
no agent may continue, such as a report excerpt. Inspection and server construction reject agents
registered under a reserved name before opening storage. The runtime refuses a turn on one
(`read_only`) before looking up an adapter. Every read reports such a conversation as `read`,
its owner's included.
_Avoid_: read-only agent, disabled agent, archived conversation

**Model provider**:
The LLM vendor behind an SDK for one call; it may change mid-conversation without changing the
agent.
_Avoid_: provider (bare), backend

**Usage**:
The tokens and model calls a turn reports per model, emitted by the adapter as `ragbits.usage`
and accumulated across a turn's runs.
_Avoid_: cost (Analytics' spend), metrics

**Turn epilogue**:
The post-commit phase of a turn — epilogue producers and after-commit hooks — appended to the
live stream and never persisted.
_Avoid_: follow-up, post-processing

**Epilogue budget**:
The one wall-clock allowance the post-commit phase, producers and hooks together, runs under.
_Avoid_: timeout

**Commit** (of a turn):
Everything after a delivered `RUN_FINISHED` — persistence policy, persist, after-commit hooks, the
turn epilogue. A consumer leaving during it detaches rather than cancels; the conversation's next
turn waits for it.
_Avoid_: save (bare), post-processing

**After-reply producer**:
An app-registered producer started as soon as a run ends cleanly, beside the commit, whose events
ride the still-open stream; the turn's optional part, stopped by a detach or the next turn.
_Avoid_: follow-up, epilogue producer (that one runs after the commit)

**Detach**:
What a consumer leaving after the reply does to its turn: stops the after-reply producers and the
stream, never the commit.
_Avoid_: cancel (that is leaving before the reply)

**Test client**:
`rb2.testing.TestClient`: an application's turns run in-process for a test, as one fixed
principal, through the same runtime seam a channel uses, on a temporary database. It starts no
HTTP host, sign-in, channel task, extension lifespan or background task.
_Avoid_: test server, fake app, mock runtime

### Files

**Blob**:
Bytes kept outside the event log under a content-addressed, per-tenant reference; access follows
links the server wrote, never transcript text.
_Avoid_: file (bare), attachment (a kind of blob), upload

**Attachment**:
A file the user uploads *to* the agent, riding native AG-UI multimodal content; the log keeps
only the blob reference.
_Avoid_: upload, input file

**Artifact**:
A file the agent produces *for* the user, riding the `ragbits.artifact` custom event and stored
as a blob.
_Avoid_: output file, `ragbits.artifact` (the wire name is `ragbits.artifact`)

**File storage**:
The owner-addressed byte seam (`rb2.core.files.FileStorage`): `put(tenant, owner, key, bytes)`
answers a `FileRef`, `get`/`delete`/`list` take it back. Beside the blob store, not behind it — a
file an extension owns is stored by whose and which, never by hash.
_Avoid_: blob store (that is the content-addressed one), bucket (an implementation), file system

**Attachment kinds**:
The AG-UI part types (`image`, `audio`, `video`, `document`) an adapter declares it can hand its
SDK; a new message carrying another kind is refused before its bytes become a blob. Undeclared
means every kind.
_Avoid_: supported formats, file types (those are MIME types, which upload limits judge)

**Upload limits**:
The per-message caps on attachments — bytes per file, files, bytes in total, accepted declared
types — that the application sets, the request gate enforces and `ui.upload_limits` publishes;
uploads are off until enabled. Enabling them without custom limits uses the core defaults.
_Avoid_: composer cap (the browser's copy is advisory), size limit (bare)

### Lifecycle

**Retention**:
Ageing conversation content out by an opt-in time-to-live from last activity; replay and memory
age independently, and usage, billing and the conversation row survive.
_Avoid_: expiry, purge, cleanup

**Rewind depth**:
How far back a conversation's memory can still be reproduced — the oldest checkpoint its journal
kept, since `materialize(up_to_seq=…)` reaches no further. Retention's journal prune trades it for
disk and shortens it permanently.
_Avoid_: time machine, history depth, journal retention (the knob is retention's, the depth is the
conversation's)

**Erasure**:
The deliberate deletion of one conversation or one tenant scope — both histories, blobs,
extension state and shares — leaving a gravestone behind. An extension's own rows are reached
through its `on_erase` (conversation) or `on_tenant_erase` (tenant) hook, inside the same
transaction; core never deletes another namespace's rows directly. An extension may also name the
conversations it **derived** from one (`Extension.dependents`), and core names a conversation's
**child conversations** the same way; the owner chooses per delete whether the erase
takes them along, in the same transaction.
_Avoid_: delete (soft), purge, wipe

**Access policy**:
The single core-space slot core asks about a conversation the caller does not own — may they reach
it, and may they download its artifacts. At most one installed extension contributes one; with none
installed, core's default is owner-only. It answers in the permission vocabulary core owns
(`Permission`, `parse_permission`, `highest`) while the grants it reads belong to whichever
extension implements sharing.
_Avoid_: permission checker, authz backend, ACL

**Gravestone**:
The `deleted` status left on an erased conversation so a late persist is refused.
_Avoid_: tombstone, marker row

**Removal marker**:
`replay_removed_at` and `replay_removal_reason` on the conversation row, saying a retention purge
took the replay and under what reason — what tells a reader of an empty conversation apart from a
reader of a swept one. Retention's own; an eviction and an erasure write none.
_Avoid_: purge flag, tombstone, deleted_at

**Mount**:
An ASGI sub-application or static site the application serves under a path next to its agents —
an MCP server, a documentation site — declared on the app and placed, kept reachable and kept
alive by the framework. A mount is a namespace, never a route.
_Avoid_: sub-app (bare), static route, custom endpoint (that is a router's route)

**Background task**:
Work the application declares on the app to run alongside the server — a sync, a fill, a warm-up —
started once extensions are up and never awaited by startup. Its handle reports a state
and a readiness that latches for the run; a request that needs the result awaits readiness itself.
_Avoid_: job (that is a scheduled run in workflows), worker, daemon, startup task

**Hourly cap**:
How many times one caller may do something in an hour before the route answers `429` — one
fixed window per caller, held in this process, every cap env-driven with `0` disabling it.
A cap bounds cost; it does not decide who may do the thing.
_Avoid_: rate limit (as a noun for the knob), quota (that is exact and project-wide), throttle
(reserved for the failed-login windows in `extensions/rb2-auth/`)

### The host and its runtimes

Terms of the host-owned storage migration; they describe the new
serving authority and coexist with the instance vocabulary until the legacy path retires.

**Host**:
The trusted application process that authenticates, admits, claims, places, commits and serves
every read API, and the only holder of record-database and file-storage credentials.
_Avoid_: server (bare), instance (that is the legacy per-agent process)

**Agent runtime**:
The disposable process a turn executes in — a pooled worker, a per-conversation or a per-user
process — holding a conversation session and no credential.
_Avoid_: worker (bare), instance (for a runtime)

**Conversation session**:
The capability the host issues per admitted run, bound to project, tenant, principal,
conversation, run, generation and revision; the whole storage surface a runtime has, and one
that no caller-supplied identifier can widen.
_Avoid_: database handle, connection, session (bare — the identity layer's word)

**Capability scope**:
The tuple a conversation session is bound to. Every operation is revalidated against it: the run
still holds its claim, the generation is current, the principal still may, the conversation is
not erased.
_Avoid_: permissions (that is the sharing vocabulary), grant

**Commit status**:
The durable outcome of one `(run_id, commit_id)`: `unknown` (never decided), `committed`,
`refused` (policy or content) or `failed` (store). The `committed` row lands in the turn's own
transaction; a lost acknowledgement is resolved by a status lookup before any retry.
_Avoid_: persist result, ack

**Runtime generation**:
The fence on a dedicated runtime's identity `(project, tenant, scope, revision, generation)`: a
replaced runtime's runs lose their capability. Grants no database scope.
_Avoid_: lease generation (the retired replication word), epoch

**Assigned revision**:
The revision written on a conversation at creation from the host-derived canary key and kept for
every later turn, device and participant; moved only by an explicit, compatibility-checked
revision transition.
_Avoid_: cohort, sticky revision
