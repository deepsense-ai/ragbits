# Event logs and agent memory

Every served conversation produces two truthful records, and they are deliberately not the same thing. Understanding this split — the **two histories** — is the key to everything else on these pages.

## The two histories

**The event log** is what the user saw. Every AG-UI event streamed to the client is stored, in order, in wire format, in the `agui_events` table — plus one log-only `ragbits.user_message` event per turn, because the stream never echoes the user's input back. The log is the only source of truth for the user-visible conversation: replaying it through the frontend's pure fold reconstructs the conversation exactly as it looked. This is what the history sidebar and the replay endpoint serve.

**Agent memory** is what the agent reasons over: the SDK-native transcript, with system prompts, tool internals, thinking signatures, and provider metadata. It is opaque to the serving layer, never shown to the user, and — crucially — never derived from the event log. The two records diverge by design (compaction, retries, sub-agents), and neither can be rebuilt from the other. Because memory is SDK-native, a conversation is pinned for its lifetime to the SDK that started it (the SDK, not the model provider — providers may change mid-conversation).

The two histories are linked only by `(tenant_id, conversation_id)`. The mental model to hold: **one log for the user, one memory for the agent, written together, derived from each other never.**

The fold principle follows from this: conversation state changes only by appending to the log, and `foldLog(entries)` is deterministic — same log in, same conversation out. That is what lets history reload, tests, and pre-recorded scenarios all share one code path. See [Replay conversation history](replay.md) for the details.

## How a turn is written

A **turn** is one user message and everything the agent does in response. It is the unit of persistence and of retry:

1. **Load** — the server loads the conversation's state and stored agent memory for the chosen adapter.
2. **Stream** — the adapter streams AG-UI events to the client over SSE. Events are buffered in memory during the run.
3. **Commit** — at the end of the turn, everything lands in **one transaction under the conversation row lock**: the buffered events, usage, per-call `llm_calls` rows, blob links, and the new agent memory. All of it commits together or not at all. (One exception by construction: the Claude Agent SDK mirrors its session transcript *during* the run, on a dedicated connection outside the turn transaction — so when a turn's persistence is dropped, the mirrored session rows are deleted explicitly rather than rolled back.)

Failure does not skip the record. A **failed** turn is still persisted, with `status='error'` and the `RUN_ERROR` event in the log. A **cancelled** turn (the user pressed stop, which the server sees as a client disconnect) is persisted with `status='cancelled'` and only the events delivered up to the stop point — but it does **not** advance agent memory. Stop means stop: the server-side run is actually torn down, and a half-run must never corrupt the memory the next turn resumes from.

There is exactly one case where a turn is not recorded at all: the conversation was erased while the run was streaming (or turned out to belong to another user by the time persistence ran). Persisting late would resurrect a gravestone or append into someone else's conversation, so the whole turn's persistence is deliberately dropped — for an erase, losing the in-flight turn is the intended outcome.

## A turn may span multiple runs

Multi-agent setups (e.g. a planner, N parallel reviewers, a synthesizer) serve one turn as several agent runs. Two rules keep the accounting honest:

- **Usage accumulates.** Every run's token spend — including silent fan-out sub-runs — lands in `turns`/`llm_calls`, so cost is never under-reported for the visible stream alone.
- **Memory is the final run's history.** Continuation memory stays one coherent transcript, not a concatenation of throwaway sub-agent transcripts. This is deliberately lossy for scaffolding: anything a later turn must reference has to be present in the final run's own conversation.

## Where memory physically lives

Agent memory comes in one storage shape: the append-only **memory journal** (with the Claude Agent SDK's native sessions as a mirror of the same idea). How it works — entries, checkpoints, resume, encryption-readiness — is covered in [Persist and resume conversations](persist-and-resume.md).

## Decisions behind this

- **ADR 0002 — Two histories per conversation: AG-UI event log + opaque agent memory.** Store exactly two records per conversation, neither derived from the other; drop per-message native rows on the serve path.
- **ADR 0008 — A turn may span multiple agent runs.** Usage accumulates across a turn's runs; agent memory is the final run's history.
- **ADR 0013 — Client disconnect cancels the server-side agent run.** Stop tears down the run deterministically; the turn is recorded as cancelled and does not advance memory.
