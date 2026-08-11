# Compaction and context limits

A conversation that runs long enough eventually stops fitting into the model's context window. Because the full agent memory is re-sent to the provider on every turn, input size grows with every message until the provider rejects the request outright — and without intervention the conversation is dead permanently, not just for one turn. Compaction is the rescue path: it rewrites the old history into a shorter equivalent so the conversation can continue.

## The trigger: reactive, never proactive

The framework triggers compaction only when the provider actually rejects a request as over the context limit. There is no token counting, no threshold watching, no background shrinking. (The Claude Agent SDK's built-in autocompact is the exception: it follows the SDK's own policy, outside the framework's control.) The reasoning: history that still works should never be touched — every compaction is lossy by nature, so the system performs one only when the alternative is a dead conversation. Proactive compaction (a consumer-owned token threshold, following the same mechanism-not-policy pattern as retention) was deferred rather than rejected — it is recorded as a possible future option, not shipped.

Detection is deliberately narrow. Only the provider's own context-length rejection counts, recognized by its error code or message text (`context_length_exceeded`, "prompt is too long", and similar provider wordings). How much of the rejection each adapter gets to inspect differs: the OpenAI adapter sees the real exception and requires an HTTP 400 with a matching code, while the Pydantic AI adapters can only match the message text — Pydantic AI's event stream swallows run exceptions into a `RUN_ERROR` event carrying `str(error)` instead of raising. Either way, a generic failure never triggers compaction: rewriting memory after a request that failed for some other reason would silently lose history without helping.

## Per-SDK strategy

Each SDK adapter uses that SDK's native mechanism rather than a shared one.

| SDK | Mechanism | Notes |
| --- | --- | --- |
| Pydantic AI | Client-side summarizer using the agent's own model (overridable via `compaction_model`) | Old history is folded into a running summary in bounded chunks — the failing turn just proved the full history does not fit in one request, so a single-shot "summarize everything" call would hit the same limit. Recent messages are kept verbatim, aligned to a user-turn boundary so no tool call/return pair is ever split. |
| OpenAI Agents | Server-side `client.responses.compact` | OpenAI does the summarizing; the adapter sends the stored items and receives a replayable replacement list (a `compaction` item plus retained recent items). Requires an OpenAI model. |
| Claude Agent SDK | The SDK's own built-in autocompact | Nothing for the framework to do. |

Compaction itself spends tokens, and that spend is accounted for: the Pydantic AI summarizer's per-chunk model calls land in `llm_calls` tagged `agent_id="compaction"`, so cost views stay accurate on exactly the conversations long enough to trigger it. OpenAI's server-side `responses.compact` is log-only — its usage may not be available off-box.

## The retry flow

When a run dies on the context rejection, the adapter compacts memory and retries the run **once**, invisibly — the client sees a single normal turn (the retry's duplicate lifecycle events are dropped). If even the compacted history is rejected, the SDK's error flows through: one rescue per turn.

The silent retry has hard limits:

- **Content already streamed.** If the rejection arrives mid-reply, the turn is never re-run — the user has already seen partial output. Memory is still compacted, and the turn raises `ContextWindowExceededError`.
- **Compaction disabled or failed.** Autocompact can be turned off per adapter (`autocompact=False`); the error then passes through untouched.
- **Registered agent functions are never silently re-run.** Consumer code may have side effects that already happened, so a function-shaped agent gets the memory-only rescue: memory is compacted and persisted, the turn fails with `context_limit`, and the user's next message runs against the shortened history. The rescue needs a summarizer model, sniffed off the stored history (Pydantic AI) or the run's own stream (OpenAI Agents) — a rejection with nothing to sniff, such as a failure on the very first turn, falls through to the ordinary error path with no compaction.

`ContextWindowExceededError` maps to a `RUN_ERROR` event with `code="context_limit"` and a message written for the end user (for example, asking them to send the message again), not for the operator. Crucially, the app persists memory even for error turns: an adapter that compacted before raising leaves the compacted bytes behind, so the user's **next** message runs against the shortened history and succeeds.

## Compaction and the memory journal

Under the journal persistence model (see [Persist and resume conversations](persist-and-resume.md)), a normal turn appends only its delta as an entry row. A compacted history breaks that contract: the old journal rows no longer form a prefix of the rewritten history, so appending is impossible. A turn whose history was rewritten therefore lands as a **checkpoint row** — the full materialized state — and the next load starts from that checkpoint. Compaction is the archetypal in-band producer of checkpoints during serving (concurrent-turn head races and history-rewriting agent functions produce them too).

## Decisions behind this

- **ADR 0015 (memory).** Frames the provider token ceiling (not storage cost) as the user-visible failure of unbounded memory, and names reactive compaction-and-retry with a graceful `context_limit` failure as the floor. Its "whole snapshots until compaction demands a journal" stance is outdated — the journal shipped as the only memory store (see [Persist and resume conversations](persist-and-resume.md)).
