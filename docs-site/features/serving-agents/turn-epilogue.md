# Turn epilogue

Once a turn has committed, the server can run app-registered **epilogue producers** and append
the AG-UI events they return to the *same* response stream, right after the reply — "the turn
wants to say one more thing once it's done." The first shipped producer renders the turn's
write-time classification as a card; usage summaries, suggested replies, or moderation notices
are just more producers. Opt-in: an app that registers none keeps the persist path unchanged.

```python
from rb2 import annotations_card

app.set_epilogue(annotations_card, classify_inline=True)
```

## The producer contract

An `EpilogueProducer` is an async callable `(Epilogue) -> list[BaseEvent] | None`. It receives
the committed turn's context:

| Field | Meaning |
| --- | --- |
| `tenant_id`, `conversation_id`, `turn_index` | Where the turn landed |
| `user_text`, `assistant_text` | The turn's two sides |
| `annotations` | This turn's applied labels `{dimension: [label, ...]}` — `{}` unless annotators are configured *and* the epilogue opted into inline classification |
| `previous_annotations` | The conversation's stored labels before this turn, same shape (`None` when there were none) — so a producer can diff without touching storage internals |
| `status` | The recorded turn status. Today always `"active"`: the epilogue only runs for a committed turn that neither errored nor was cancelled |

Producers run on the event loop inside the turn's producer task, so **a client disconnect
cancels them mid-flight** — the work they trigger (an LLM call, an API request) aborts rather
than running on. Each is best-effort: one that raises is logged and skipped, and the committed
turn is unaffected.

## `classify_inline`

`classify_inline` (default `False`) tells the annotations extension *where* its after-phase
classification runs:

- **`False`** — annotation stays on the off-path background task; producers see
  `annotations == {}`. Registering a follow-up that doesn't read labels costs nothing extra.
- **`True`** — classification runs inline on the stream (still cancellable), so a producer that
  *renders* this turn's labels (`annotations_card`, a topic-shift notice) sees them before the
  stream closes — at the cost of holding the response open for the classifier's latency.

## The budget

`budget_s` (default 15 s) bounds the **whole** post-commit follow-up under one wall clock: the
after-commit extension hooks, any inline classification, and all producers. Whatever is
unfinished when it elapses is dropped and the stream closes — a slow producer can never hold the
response open indefinitely.

## `annotations_card`

The built-in producer emits the turn's labels as a `ragbits.annotations` `CUSTOM` event
(payload `{"annotations": {dimension: [label, ...]}}`), which the frontend renders as a card
below the reply. It reuses the annotation result already on the `Epilogue` — no extra
classification — and emits nothing when the turn produced no labels. Pair it with
`classify_inline=True`, or the labels won't be there to render.

## Honest limits

- **Live-only.** Epilogue events are appended to the live stream but not persisted to the event
  log — reloading the conversation does not replay them.
- Cancelled and errored turns never run the epilogue; their streams close without follow-up.
- This is distinct from `ragbits.followup_messages` (suggested *user* replies) — that is a
  specific frontend affordance; an epilogue is a server-side per-turn hook that can emit any
  events.
