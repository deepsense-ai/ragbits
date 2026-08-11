# Persist and resume conversations

A conversation served through ragbits survives restarts, redeploys, and weeks of inactivity: the user's next message simply resumes where the last one ended. This page explains the machinery — the **memory journal** — and what it buys you.

## Why a journal

The snapshot-shaped SDKs (OpenAI Agents, Pydantic AI) hand back the *whole* history after every run, and the original design persisted it exactly that way: one opaque blob per conversation, rewritten in full every turn. Latency was fine, but total bytes written grew quadratically with conversation length — a 1000-turn conversation rewrote roughly 0.65–1 GB of data to store what is, in the end, a ~2 MB history, with matching WAL churn behind it.

The replacement is the **memory journal**: an append-only table of per-conversation rows. Each turn appends only its delta; the full state is written only when the history was genuinely rewritten. The SDKs still speak whole-in/whole-out — the journal is purely the storage boundary, invisible to them. It is also the **only** memory store: there is no snapshot/journal switch, and memory blobs are gone entirely.

## The `memory_journal` table

| Column | Meaning |
| --- | --- |
| `tenant_id`, `conversation_id`, `seq` | Ordering key; `seq` is unique per conversation, allocated as MAX+1 under the conversation's turn lock |
| `kind` | `entry` (this turn's delta) or `checkpoint` (the full history up to this seq) |
| `sdk`, `sdk_version` | The wire-format family (`openai_agents` / `pydantic_ai`) and the exact SDK dist version, stamped per row. Both columns are nullable by design: a third-party adapter that doesn't stamp leaves an honest NULL rather than failing the turn |
| `payload` | Opaque bytes: one serialized JSON array chunk in the conversation's SDK wire format |

A conversation is pinned to one SDK, so its journal is homogeneous — pinned to the SDK, not the model provider: switching providers mid-conversation within one SDK (e.g. an OpenAI model to an Anthropic one under Pydantic AI) continues the same journal uninterrupted. A partial index on checkpoint rows keeps the read path cheap.

The version stamping is load-bearing, not decorative. Snapshots quietly self-migrated: every turn rewrote the whole memory in the *current* SDK format, so an SDK upgrade never met an old row. Journal rows freeze the format they were written in — an upgraded SDK must be able to read rows written by its older versions, and the per-row `sdk_version` says exactly which version produced what.

## Reads: materialize

Materializing assembles the memory: find the newest checkpoint, then concatenate every JSON array chunk from that checkpoint forward, in `seq` order. No interpretation beyond "each payload is a JSON array" — decrypt, parse, concatenate, re-encode.

Rows *behind* a checkpoint are deliberately kept: they are the rewind/audit trail, and materializing with an upper bound (`up_to_seq`) can reach past a checkpoint to reproduce the memory as it stood at any earlier turn — including states before a compaction. Pruning superseded rows is a deliberate open follow-up (a filed task), not an accident.

## Writes: cutting the delta

The write side has one core primitive, `journal_delta(prior, full)`: if the prior history is an exact structural prefix of the new one, the delta is an **entry** (just the new items); if the prefix diverged — history was rewritten by compaction, a handoff input filter, or consumer code editing what it was handed — the full state is stored as a **checkpoint** and reads restart there. This fallback makes the journal correct for *any* producer; only the write amplification varies.

Who does the cut depends on the agent shape:

- **Object adapters** (a ready SDK agent object handed to the framework) cut the delta themselves — they drive the SDK run and know when compaction fired.
- **Registered agent functions** (`init_agent` / `@app.agent`) hand back only the full final state, since consumer code may edit the history it was handed. The serve layer does the same prefix cut server-side at persist time, and logs `entry`/`checkpoint` per turn — a conversation logging `checkpoint` every turn is paying full-state writes and should be looked at.
- **Head race**: memory is loaded before the turn lock, so if another turn advanced the journal head in the meantime, appending would concatenate against the wrong base. The persist re-checks the head under the lock and falls back to a full-state checkpoint — last-wins, like the snapshot overwrite it replaced.

Journal writes ride the existing per-turn transaction; a cancelled turn does not advance memory — its run never finalized, so there is nothing to write. (One deliberate exception: if a compaction had already fired mid-turn before the cancel, the compacted state is still persisted, exactly as on an error turn — the next message should run against the shortened history.)

Two observability guards watch the write path: the serve layer logs `entry`/`checkpoint` per function-agent turn (an always-checkpoint conversation is paying full-state writes), and a tripwire warning fires if an object adapter starts producing checkpoints outside compaction — the failure mode being an SDK update that normalizes echoed items, which would silently degrade every turn to a full-state write and otherwise show up only on the disk bill.

## Claude Agent SDK: no journal rows of ours

The Claude Agent SDK never touches `memory_journal`. It authors its own native session journal, which is mirrored durably into the `claude_sessions` table, and conversations resume by session id. The design symmetry is intentional: `claude_sessions` already *is* an append-only journal — the memory journal brings the snapshot-shaped SDKs to the same idea.

## Encryption-readiness

Every payload passes through a cipher seam (`PayloadCipher`, no-op by default) that scopes keys to the (tenant, conversation) pair. Because the payload is opaque bytes, at-rest encryption with per-conversation keys plugs in without any schema or store change; `kind`/`seq`/scope stay plaintext so the store can still sort and find checkpoints. The honest limit: true client-held-key end-to-end encryption is out of reach for agent memory in *any* storage shape, because the server must hand the model plaintext during every run. At-rest per-conversation encryption is the realistic target.

## What the journal buys

- **Rewind and fork**: reproduce the memory at any `seq`, even past a compaction — impossible with blobs, which only ever held the latest state.
- **Audit trail**: every state the conversation ever had is recorded.
- **Measured performance** (1000-turn synthetic conversations, measured on the then-Postgres backend — before @nb/adr/0025; `benchmarks/memory_journal_bench.py`): roughly **500× less data written** (1.0 GB → 2.1 MB for Pydantic AI), **~36× less WAL**, **~9× faster per-turn writes** (6.4 ms → 0.7 ms median). Reads stay comparable — materializing costs about 2× a blob get, still single-digit to low-double-digit milliseconds at realistic depths. Even with a checkpoint every 50 turns, written data stays ~50× lower.

## Paths not taken

Approaches that were evaluated and rejected before the journal shipped — recorded so they are not rediscovered:

- **Patching the snapshot blob in place** — impossible in Postgres: TOAST storage rewrites all of a large value's chunks on any update, so an "in-place" patch costs a full rewrite anyway.
- **Diffing snapshot blobs** (JSON-Patch, binary VCDIFF/bsdiff, the "Docker layer delta" idea) — right intuition, wrong mechanism. For an append-only message list, the natural delta already *is* the turn's new messages; byte-level diffs add fragile machinery on top and cannot work over encrypted payloads, which the cipher seam is reserved for.
- **Postgres Large Objects** — same encryption incompatibility, plus extra operational surface (separate API, separate vacuum behavior).
- **A snapshot/journal switch per adapter** — planned at one point, dropped before shipping: one storage model for every agent shape keeps load, persist, and retention single-path, at the cost of full-state checkpoint writes for consumers that rewrite history every turn (observable via the per-turn log above).
- **Doing nothing** — the snapshot model's writes were quadratic in conversation length; an earlier iteration even orphaned every superseded blob (fixed first, but the write amplification itself remained).

## Decisions behind this

- **ADR 0015 — Agent memory persists as whole snapshots until compaction demands a journal.** Designed the journal's exact shape (entry rows + checkpoints, opaque payload) but deferred building it; the "snapshots until" stance is now outdated — the journal shipped as the only store and the ADR is due an update.
- **ADR 0002 — Two histories per conversation.** The frame this all sits in — agent memory is opaque and separate from the user-displayed event log.
