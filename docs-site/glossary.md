# Glossary

The shared vocabulary for how a served conversation is recorded, remembered, stored, and deleted. Each term ends with one invariant — the rule that must never be broken.

## Conversation shape

### Conversation

The whole exchange between one user and one agent, identified within a tenant. On the wire it is named by a *thread id*, but the domain word is always "conversation", never "thread". Its state is a pure fold of its event log.

**A conversation is pinned for life to the agent SDK that started it** (the SDK, not the model provider — providers may change mid-conversation).

### Turn

One user message and everything the agent does in response: the streamed events, usage, model calls, and the updated agent memory. It is the unit of persistence and of retry — a failed or cancelled turn is still a recorded turn, though a cancelled one does not advance agent memory.

**A turn's events, usage, and memory land together or not at all.**

### Run

One agent execution on the wire, opened and closed by lifecycle events. Normally a turn is one run, but multi-agent setups (a planner, parallel reviewers, a synthesizer) serve one turn as several runs — usage accumulates across them and memory is the final run's. (The interrupt-and-resume flow — a tool confirmation, an escalation answered in the next run — exists today only in the frontend's fold; the server has no resume path yet and records each such run as its own turn.)

**When the user stops a run, the work behind it actually stops — closing the stream is never enough.**

## The two histories

### Event log

The ordered, append-only record of everything the user saw in a conversation: streamed wire events plus what the client appends itself (its own message, a confirmation answer, a cancellation). It is what history replay, tests, and scenarios all reconstruct the conversation from.

**The event log is the sole source of truth for what the user saw, and it changes only by appending.**

### Local entry

A log entry the client appends itself instead of receiving over the stream: the user's own message, a confirmation answer, a cancellation marker. Local entries interleave with the streamed wire events into the one flat log the fold consumes; on the server side, the user's message is preserved for replay as the log-only `ragbits.user_message` event.

**A local entry is part of the log like any other entry — replay must reproduce it, not re-derive it.**

### Fold

The pure, deterministic reduction of an event log into rendered conversation state: same log in, same conversation out. The fold turns log entries into visible timeline items — during live streaming and during replay alike, through the same code.

**Nothing outside the fold may invent conversation state.**

### Timeline item

One visible unit of the rendered conversation — a message, a tool-call card, an error banner — produced by the fold from log entries. Timeline items are derived state: they exist only as the fold's output and are recomputed identically on every replay.

**Timeline items are never stored — only the log is, and the fold recreates them.**

### Agent memory

The SDK-native record the agent reasons over: system prompts, tool internals, thinking, provider metadata — stored opaquely per conversation. The event log and agent memory are the conversation's two histories; they diverge freely and on purpose.

**Agent memory is never derived from the event log, and it is never shown to the user.**

## Memory mechanics

### Memory journal

The append-only store where agent memory lives, written one turn at a time inside the same transaction as the rest of the turn. Each row carries an opaque payload in the conversation's SDK wire format, stamped with the SDK and version that produced it; reading memory back (*materializing*) starts at the newest checkpoint and concatenates everything after it. The Claude Agent SDK is the one exception in mechanism, not in idea: it authors its own native session journal, mirrored durably to the `claude_sessions` table.

**The journal is a conversation's only agent-memory store — there is no snapshot blob to fall back to.**

### Entry

One journal row carrying only the turn's *delta*: the items added since the state the journal already holds. (Distinct from an event-log entry — this Entry is a memory-journal row.) An entry is written only when the new memory state structurally extends the stored one — the normal, append-only turn.

**An entry only ever adds; the moment history is rewritten, a checkpoint is written instead.**

### Checkpoint

One journal row carrying the *full* memory state up to its sequence number, written whenever the new state no longer extends the stored one. Reads restart from the newest checkpoint, but earlier rows are deliberately kept as the rewind and audit trail — materializing at an earlier sequence reproduces the memory as it stood then.

**A checkpoint restarts reading but never deletes the rows before it — only retention or erasure prunes the journal.**

### Compaction

The condensing rewrite of agent memory when a conversation outgrows the model's context window: old messages are folded into a shorter equivalent so the conversation can continue. The framework performs it reactively — only when the provider rejects a request as too long, never preemptively (the Claude Agent SDK's built-in autocompact follows its own policy). In storage, a compacted history lands as a checkpoint, because the old journal rows no longer prefix it; other history rewrites (a handoff filtering messages, consumer code editing what it was handed) land the same way.

**Compaction may rewrite agent memory, but it never touches the event log.**

## Lifecycle & storage

### Blob

Bytes (images, files) kept outside the event log under a content-addressed reference — the hash of the bytes. Content is *hydrated* to real bytes before the model sees it and *dehydrated* back to a reference before storage; identical bytes are deduplicated within a tenant, never across.

**Knowing a blob's id grants nothing — access flows only through a conversation that recorded the reference.**

### Attachment

A file the user uploads *to* the agent, riding native AG-UI multimodal content on the user message. The model sees the inline bytes; the stored event log keeps only the dehydrated blob reference.

**The event log never stores attachment bytes — only the reference.**

### Artifact

A file the agent produces *for* the user: a report, an export, a generated document. AG-UI carries multimodal content only as input, so an artifact rides the `ragbits.artifact` custom event and is stored as a tenant blob, downloadable by its reference.

**An artifact is stored as a blob and downloaded by reference — never inlined into the log.**

### Tenant

The outer isolation boundary for everything stored: conversations, events, memory, blobs, annotations. A tenant is an organization or a host app's whole user base — not one person; who sees what *within* a tenant is the owner boundary, not this one.

**Nothing is ever shared or deduplicated across tenants.**

### Annotation

A write-time label attached to a conversation by an opt-in annotator — always a value from the annotator's declared closed label set, never free text quoting the user. That closed-set rule is what lets annotations outlive a retention purge of the content without leaking anything; erasure still removes them, and a gravestone is never re-annotated.

**An annotation is always a value from a closed label set — never a quote of what the user said.**

### Owner

The user within a tenant that a conversation belongs to — the boundary deciding who can list, read, continue, rename, and delete it, and download the blobs it references. Two owners routinely share a tenant and never see each other's conversations unless one explicitly shares a conversation — a share grant widens *read* access and nothing else.

**An owner is set once, the moment the conversation is created, and never reassigned — sharing grants reads, never ownership.**

### Retention

Aging conversation content out by time-to-live, measured from the conversation's last activity — never from creation. The framework ships the mechanism, the consumer sets the policy; replay (what the user saw) and memory (what the agent needs to continue) age independently, while usage, billing, and the conversation row deliberately survive so statistics keep working.

**Nothing expires by default — every TTL is opt-in, and retention never touches usage or billing.**

### Erasure

The deliberate, user-initiated deletion of one conversation: both histories, annotations, referenced attachments (unless another conversation still references the same content-addressed bytes), and every identifying field of the registry row go; billing rows are tombstoned under an anonymous key or deleted, per consumer policy. What remains is a *gravestone* — a marker row that stops a run caught mid-stream from recreating the conversation when it persists late. One deliberate exception: a bug report filed against the conversation survives, scrubbed of every field that links it back or identifies its filer.

**An erased conversation never comes back to life.**
