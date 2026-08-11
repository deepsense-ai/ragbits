# Replay conversation history

Opening an old conversation does not load a rendered transcript from anywhere — it **replays the event log** through the same code that rendered the live stream. This page explains why that works and where its edges are.

## The fold: one code path for live and replay

The frontend renders a conversation as a pure fold: `foldLog(entries)` reduces the ordered event log into timeline items, deterministically — same log in, same conversation out. During live streaming the fold consumes events as they arrive; during replay it consumes the stored log. There is no second rendering path to drift out of sync, and a pre-recorded event log (a *scenario*) renders exactly like a real conversation — which is also how the frontend is tested.

The server side honors the same principle: the event log (`agui_events`) stores every wire event in order, plus a log-only `ragbits.user_message` event for each turn that carries new user input (the stream never echoes the user's input back, but replay needs it; a turn without new trailing input — see below — gets none). `GET /api/conversations/{id}` returns the turn-grouped log for the fold to consume.

## Trailing-only input reduction

Server-side state is the source of truth, so the message history the frontend re-posts on each request is mostly noise. The rule: **a user message counts as the turn's new input only if it is the last entry** of the run input's messages. A payload that does not end with a user message carries no new input: no user-message event is appended to the log, no title is derived, and the agent runs on stored memory alone. The turn itself — its streamed events, usage, and the reply's memory delta — is still recorded, but the re-posted message cannot be duplicated into either history: its "newest" user message is an already-answered one sitting in a non-trailing slot.

## Errors and cancellations replay too

A failed turn is a recorded turn: `status='error'`, with the `RUN_ERROR` event in the log, so replay shows the failure exactly where the user saw it. A cancelled turn is recorded with `status='cancelled'` and only the events delivered up to the stop point. History never has silent holes where something went wrong.

## Known limitation: epilogue events are live-only

After a turn commits, the server can run **epilogue producers** that append follow-up events to the same response stream — for example the annotations card. These arrive after the turn's events have already been committed, so they are **not in the event log** and do not replay on reload: a user who saw the labels card sees it gone the next day. This is a known, accepted hole in the "replaying the log reconstructs the conversation exactly" contract; persisting epilogue events is an open task.

## Decisions behind this

- **ADR 0002 — Two histories per conversation.** The event log is the sole source of truth for what the user saw.
- **ADR 0005 — Run-input reduction is trailing-only.** Only a trailing user message is new input, so re-posted history cannot duplicate messages.
