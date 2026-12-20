---
title: The conversation record
eyebrow: Guide
lede: How a run request becomes a recorded turn, what the record holds after a failure or a Stop, and the limits and error codes a client or a channel has to handle.
---

## From request to recorded turn

A **turn** is one user message and everything the agent does in reply. A client starts one by posting an AG-UI `RunAgentInput` to `POST /agui` and reads the answer as a stream of server-sent AG-UI events. A channel that is not HTTP starts the same turn through the runtime it is handed (see [Write a channel](channels.html#write-a-channel)).

1. **Admit.** The caller must be allowed to write to the conversation named by `threadId` (a fresh id is made when it is empty), and no other turn may be running in it.
2. **Read the input.** Only the last entry of `messages` counts, and only if it is a user message. Earlier messages a client re-posts are ignored: the agent's memory comes from the record. A request carrying `resume` entries, which answers a confirmation the previous run stopped on, brings no new input.
3. **Register.** On a first turn the conversation's row and a title taken from the message are written before anything streams.
4. **Run.** Extensions' `before_turn` hooks run, then the agent. Its events go to the client and into a buffer in memory.
5. **Commit.** When the run ends, the turn is written in one transaction.
6. **Follow up.** After a clean commit, `after_commit` hooks and epilogue producers may add events to the still-open stream (see [App hooks](app-hooks.html)).

## Which agent answers

The agent for a turn is the first of these that applies:

1. The agent the conversation is pinned to.
2. `forwardedProps.agent` in the request.
3. The `AGUI_AGENT` environment variable.
4. The first agent registered on the app.

A conversation is **pinned** on its first turn to the registration name of the agent that answered, for its lifetime: one SDK's memory cannot be read by another. A later request naming a different agent is answered by the pinned one. A pinned or requested agent this server does not serve is refused with `unknown_agent`. On a first turn the [experiments](ext-experiments.html) extension may assign the conversation to another registered agent; it never moves an existing one.

## One turn at a time

A second request for a conversation whose reply is still streaming is refused, never queued: its stream holds one `RUN_ERROR` with code `conversation_busy`, and nothing is recorded. Two requests carrying the same fresh `threadId`, such as a double submit, are treated the same way.

There is one exception. Once the client has received `RUN_FINISHED`, the previous turn is only saving. A turn arriving then waits for that save, up to 75 seconds, and its stream opens with a `CUSTOM` event named `ragbits.turn_waiting`. Only one turn waits; a third is refused as busy.

## What is committed, and when

Events are buffered while the run streams and written when it ends, in **one transaction**: the event log, the agent's new memory, the turn's usage and per-model-call rows, the links that authorise downloading the turn's files, the conversation's status, and whatever each extension writes in its `in_commit` hook. All of it lands or none of it does. An `in_commit` hook that raises aborts the whole turn.

Every recorded turn carries a status, and the conversation carries the status of its latest turn:

| Outcome | Turn status | Conversation status | Events kept | Memory advanced |
| --- | --- | --- | --- | --- |
| Reply completed | `ok` | `active` | All | Yes |
| Run failed | `error` | `error` | All, ending in `RUN_ERROR` | Only if the adapter left memory behind, such as a compacted history |
| Stopped mid-reply | `cancelled` | `cancelled` | The delivered prefix | No reply is stored |
| Agent function never yielded its result | `unharvested` | `active` | All | No |

A failed turn stores only the exception's class name; the full text goes to the server log and to the client's `RUN_ERROR`. `unharvested` marks a turn whose reply was delivered but whose agent function did not hand back its result handle (see [Per SDK](agents.html#per-sdk)), so neither memory nor usage could be read from it.

## Failure, Stop and disconnects

**A failed turn is a recorded turn.** Its `RUN_ERROR` is in the log, so a reload shows the failure where the person saw it.

**Stop is a disconnect.** The web chat's Stop button aborts its request, and the server treats any disconnect before `RUN_FINISHED` the same way: the agent run is torn down at once, the SDK's own cleanup included, and the turn is recorded as `cancelled`. It keeps the **delivered prefix**: the user message plus the events the client had taken when it left. Events produced but not delivered are dropped, so a replay never shows text past the point where the person stopped. The reply is not stored in the agent's memory, so the next message is new input.

**A disconnect after the reply detaches.** Once the client has taken `RUN_FINISHED`, leaving cancels nothing. The turn commits as completed with nobody watching, and only follow-up work that speaks to the stream is skipped.

**Shutdown cancels.** On `SIGTERM` the server stops every turn in flight and records each as `cancelled`. A turn that is only saving is given time to finish.

<div class="note warn"><span class="glyph">!</span><p>Because a disconnect cancels the run, a proxy or load balancer that closes an idle connection stops the agent. The server writes an SSE comment (<code>: keep-alive</code>) while a turn is silent so that they see traffic. Leave the heartbeat on in a deployment.</p></div>

## When a turn is not recorded

- **It was refused before it ran.** The refusals in the error table below, down to `read_only`, write nothing.
- **It was stopped during setup.** A disconnect before the agent starts running records no turn. On a first turn the conversation's row may already exist, and so may its title unless the title is deferred (see below).
- **The process died mid-run.** The buffered events are lost with it. Earlier turns are untouched.
- **The conversation was erased, or the writer's access revoked, while the agent was replying.** Writing late would bring an erased conversation back, so the turn is dropped.
- **Your persistence policy refused it.** A policy passed as `rb2.ServeOptions(persistence_policy=...)` or `app.fastapi(persistence_policy=...)` (an `rb2.PersistencePolicy`, whose `prepare` receives and returns an `rb2.TurnRecord`) that raises while preparing the turn's content drops the turn.

In the last two cases the person has already read the reply, so the server says so: a `RUN_ERROR` with code `turn_not_saved` arrives *after* `RUN_FINISHED`. Read `RUN_FINISHED` as "the reply is complete", not "the turn is saved". If the writer had already left, their next turn in that conversation carries a `CUSTOM` event named `ragbits.turn_not_saved` with a message.

**When the title is written.** Without a persistence policy, a new conversation's title, its first message, is written with its row before the reply streams, so the sidebar lists it even if the run dies. With a policy, the title waits for the turn's final save and is the one the policy prepared, so the raw first message is never stored. `app.fastapi(defer_title=...)` overrides either default: pass `False` to keep the early title under a policy that only redacts events, or `True` to defer it without one.

## Turns with several runs

One turn may span several agent runs, for example a planner, parallel workers and a final answer. Usage and model calls accumulate across all of them. Memory is the last run's history, so stream the run that defines the conversation's continuation last: anything a later turn must refer to has to be in it. To delegate to an agent written in another SDK, see [Sub-agents](subagents.html).

## Replay

Opening an old conversation does not call the model. `GET /api/conversations/replay?conversation_id=…` returns the event log grouped by turn, and the chat folds it with the same code that rendered the live stream:

```json
{
  "conversation_id": "…",
  "title": "…",
  "sdk": "helpdesk",
  "channel": "web",
  "status": "active",
  "owned": true,
  "permission": "write",
  "turns": [{ "turn_index": 0, "user": { … }, "events": [ … ] }]
}
```

- `user` is the turn's input. The live stream never echoes the user's message, so the log keeps it apart.
- A replay requested right after a reply waits, up to 75 seconds, for a turn still being saved, so a reload does not miss it.
- A conversation the caller may not read is a `404`, the same as a wrong id.
- Extensions add keys, such as `feedback`, `conversation_rating` and `files`. The server's OpenAPI document describes the payload as `ConversationReplay` and leaves room for them.

**What does not replay:** events added after the commit. Epilogue cards, after-reply suggestions and anything an `after_commit` hook emits are live only and gone on reload. State that must survive belongs in an extension's own tables.

## Limits and knobs

| Limit | Default | Set with | When exceeded |
| --- | --- | --- | --- |
| Upload, per file | 10 MB | `app.set_uploads(max_bytes=…)` | `RUN_ERROR` `attachment_too_large` |
| Uploads, per message | 25 MB | `app.set_uploads(max_total_bytes=…)` | `RUN_ERROR` `attachments_too_large` |
| Uploads, count per message | 10 | `app.set_uploads(max_count=…)` | `RUN_ERROR` `too_many_attachments` |
| Upload types | any | `app.set_uploads(allowed_mime_types=[…])` | `RUN_ERROR` `attachment_type_not_allowed` |
| Request body | 40 MB | `RAGBITS_MAX_REQUEST_BYTES` | HTTP `413` |
| Turns one user may start per hour | 120 | `RAGBITS_TURNS_PER_HOUR` (`0` disables) | HTTP `429` with `Retry-After` |
| SSE heartbeat | 5 s | `RAGBITS_SSE_HEARTBEAT_S` (`0` disables) | — |
| Follow-up budget: `after_commit` hooks and epilogue producers together | 15 s | `app.set_epilogue(…, budget_s=…)` | Remaining follow-up is dropped; the turn stays committed |

- The upload limits have no environment variable: they are set in code, and the web chat's composer reads them so it refuses the same file first. `app.set_uploads(True)` makes the web chat offer the attach button; the server applies the limits to every request, whichever client sent it. A file must ride the message as a `data` source: a `url` source longer than 2,048 characters, or one holding a `data:` URI, is refused as `attachment_invalid`.
- A malformed request body is a `422` that lists the validation errors and never echoes the payload.
- The turn cap counts requests, not tokens, per tenant and user. It is kept in the server process's memory, so it resets on restart and each process counts separately: a cost bound, not a quota.

## Error codes

A turn that is refused, or that fails, ends its stream with one `RUN_ERROR` event carrying a `code` and a `message`. Both arrive the same way, so a client needs one rendering path.

| Code | When | What the person is told |
| --- | --- | --- |
| `not_found` | The caller may not write to this conversation: it is someone else's, or shared with them read-only. | "conversation not found" |
| `conversation_busy` | Another turn is running in this conversation. | "someone else is replying in this conversation — try again in a moment" |
| `server_closing` | The server is shutting down and admits no new turn. | "The server is restarting — please send your message again." |
| `too_many_attachments`, `attachment_too_large`, `attachments_too_large`, `attachment_type_not_allowed`, `attachment_invalid` | An upload breaks a limit, is not valid base64, or is a kind the agent's adapter cannot take. | The file's name and the limit it broke, or the kinds the agent accepts. |
| `unknown_agent` | The pinned or requested agent is not served here. | "unknown agent adapter: …" |
| `adapter_mismatch` | A channel supplied its own adapter for a conversation pinned to another agent. | "conversation adapter mismatch" |
| `read_only` | The conversation belongs to a kind an extension reserves, such as a bug report's excerpt. No agent may continue it. | "this conversation is read-only" |
| `context_limit` | The conversation no longer fits the model's context window and could not be rescued within this turn. See [Context limits](context-limits.html). | The adapter's advice: send the message again, shorten it, or start a new conversation. |
| `rate_limited` | The model provider answered `429`, or raised a rate-limit error. | "The model is rate-limited right now — please retry shortly." |
| `timeout` | The model provider answered `408` or `504`, or raised a timeout error. | "The model request timed out — please try again." |
| `agent_error` | Any other exception from the agent run. | The exception's class and message, cut at 2,000 characters. |
| `<application>.<name>` | Your agent raised a `RunFailure`. | Your message, verbatim. |
| `internal_error` | A failure outside the agent run: setup, or the commit. | "internal error while running the turn". The exception is never quoted. |
| `turn_not_saved` | The turn ran but was not recorded. Sent after `RUN_FINISHED`. | "This turn wasn't saved — the conversation changed while the agent was replying." |

- A `RUN_ERROR` may have **no code**. The Pydantic AI SDK reports a failed run with an event of its own that carries only a message. The turn is still recorded as failed.
- `agent_error` shows exception text to the person. To fail a turn in words you chose, raise `RunFailure`. Its code must be namespaced, so it cannot collide with a code in this table:

```python
from rb2.adapter import RunFailure

raise RunFailure("Your team has used this month's budget.", code="helpdesk.budget")
```

**What the web chat does.** For `conversation_busy` and the upload refusals it takes the message back out of the transcript and returns the text to the composer, and likewise when the request is refused with `413`, `415` or `422`. For `turn_not_saved` it shows a notice and offers a reload. Every other code renders as an error block. A client of your own should do at least the first: nothing was stored, so the draft is the only copy.

## Two histories, handled differently {#two-histories-handled-differently}

A conversation keeps two records, written together and never derived from each other: the **event log**, what the person saw, and the **agent's memory**, what the model reads back on the next turn.

|  | Event log | Agent's memory |
| --- | --- | --- |
| Read by | Replay, sharing, search, analytics, evaluation | The adapter, on the next turn |
| After a failed turn | Has the events and the `RUN_ERROR` | Unchanged, unless the adapter compacted it |
| After a Stop | Has the delivered prefix | No reply stored |
| Uploaded files | References only; the bytes live in the blob store | As the SDK keeps them |
| Credentials | Redacted as the log is written | Not redacted |
| Compaction | Never | When the conversation outgrows the model |

Memory is replayed to the model on every later turn, so it is left as the model was given it; tool results are screened before the model sees them. See [Credential screening](credential-screening.html), [Context limits](context-limits.html) and, for what is kept and how to remove it, [Retention and erasure](retention.html).

## Where the record lives

By default the record is one embedded database file per server, created on first run: `RAGBITS_DB_PATH` if set, else `ragbits.redb` in the launcher's state directory (`RAGBITS_STATE_DIR`), else `.ragbits/ragbits.redb` under the working directory. One process owns the file; a second opener is refused. SQLite and PostgreSQL backends also exist: see [Configure a deployment](operate-configure.html).

<div class="next">
  <a href="subagents.html"><small>Previous</small>Sub-agents</a>
  <a class="fwd" href="context-limits.html"><small>Next</small>Context limits →</a>
</div>
