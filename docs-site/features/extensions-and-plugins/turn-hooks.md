# Turn hooks

`TurnHooks` is the one deep seam a [serve extension](serve-extensions.md) gets into the turn
lifecycle. Subclass it and override only the phases you need — every default is a no-op, so an
extension pays only for what it uses. Hooks run in extension-id order; scopes exit in reverse.

The phases have **deliberately different failure semantics**. The type signatures don't show
this, so the table is normative (it mirrors the docstrings in
`packages/ragbits/src/rb2/serve/extensions.py`):

| Hook | When | On exception |
| --- | --- | --- |
| `before_turn(ctx, conn)` | After authorization, before the agent streams. Stash per-turn state on `ctx.extras[<ext id>]`. | logged & swallowed — enrichment must never fail the turn |
| `turn_scope(ctx)` | Context manager entered around the adapter stream; usage/model outputs are filled by exit time. For tracing spans etc. | context-manager rules |
| `on_turn_error(ctx, exc)` | When the agent run raises, before `RUN_ERROR` is emitted. | logged & swallowed |
| `in_commit(ctx, conn, turn_index)` | Synchronously **inside** the turn's persist transaction, after core rows, before commit. | **aborts the turn's persistence** — only raise to refuse the turn |
| `after_commit(ctx, turn_index, emit)` | Post-commit on the still-open stream, for committed, non-cancelled turns; `emit(event)` appends AG-UI events to the response. | logged & swallowed; shares the bounded [epilogue budget](../serving-agents/turn-epilogue.md) |
| `augment_conversation_list(principal, conn, payload)` | Before a conversation-list response closes; returns the (modified) payload. | propagates — fails the request |
| `augment_conversation(principal, conn, payload)` | Before a conversation-detail (replay) response closes. How feedback re-lights stored thumbs on reload. | propagates — fails the request |

## Rules that hold across phases

- **Cancelled and errored turns never run `after_commit`.** A cancelled turn is still a recorded
  turn, but it gets no epilogue.
- **`in_commit` shares the turn's atomicity.** Whatever it writes lands with the turn's events,
  usage, and memory — or not at all. This is where a feature that must be exactly as durable as
  the turn belongs (e.g. annotations rows).
- **No free-floating tasks.** All async pre/post work stays tied to the request or the bounded
  application lifecycle. Background work goes through the app's tracked task set, not a bare
  `create_task`.
- **`ctx.extras[<ext id>]` is the hand-off channel** between an extension's own phases within a
  turn; key it by your extension id so extensions can't collide.
