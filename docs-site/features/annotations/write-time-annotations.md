# Write-time annotations

Content-free conversation labels — topic, sensitivity, language, whatever the app declares —
attached as the turn persists, by the `rb2-annotations` extension. Each dimension is a
**closed label set**: classifiers can only pick from the labels the app declared, so stored
annotations can never leak free text from the conversation they describe.

Unlike most extensions, this one is never auto-discovered: it is **`use()`-only**, because it is
meaningless without the app's own dimensions:

```python
from rb2.annotations import Annotator
from rb2.annotations.serve import annotations

app.use(
    annotations(
        topic=Annotator(labels=("billing", "support", "other"), classify=classify_topic),
        sensitive=Annotator(labels=("sensitive", "other"), classify=classify_sensitive, phase="before"),
    )
)
```

## Declaring a dimension

An `Annotator` bundles the label set with how and when to pick from it:

| Field | Meaning |
| --- | --- |
| `labels` | The closed set. Out-of-set results are dropped before anything is stored or rendered. |
| `classify` | `TurnText -> label \| [labels] \| None`. Sync callables run in a worker thread (a blocking LLM call never stalls the event loop); `async def` is awaited on the loop, so a client disconnect cancels it mid-flight. The intended production default is a small-LLM classifier; a rule-based callable works the same and keeps tests key-free. |
| `render` | Turns this turn's in-set labels into the stored payload (`ranked_labels` by default; `single_label` for one-label dimensions). It only ever sees already-filtered labels, so a custom render cannot break the closed-set contract. |
| `version` | Names the taxonomy revision, so stored labels stay interpretable after the label set evolves. |
| `phase` | `"after"` (default) or `"before"` — see below. |
| `mode` | `"inline"` (default, in-process). `"deferred"` declares intent for a future batch engine; until it exists, deferred annotators are skipped with a warning, never silently run. |

## The two phases

- **`before`** classifies the user's message *before the agent answers*, so the labels can shape
  the reply: the labels reach the model as a content-free context block on the turn's capability set, and agent code reads them with `rb2.annotations.serve.before_labels()`.
  A before-annotator never sees the reply (there is none yet). Best-effort — a raising classifier
  is logged and swallowed, never failing the turn.
- **`after`** (default) classifies the **whole conversation** post-commit — off the response's
  latency path, with the assistant's reply visible. The right home for analytics and policy
  labels.

Once labels are stored, [Conversation analytics](conversation-analytics.md) reads them back in
aggregate — label distributions, and spend per label. It needs no change here: the timestamp the
stored record lacks is recovered from the turn it stamps.

## When the labels are written

The extension spans three turn-hook phases:

1. `before_turn` — before-phase classification runs (awaited, cancellable on disconnect).
2. `in_commit` — the already-classified before-labels are written **inside the turn's persist
   transaction**, so they commit atomically with the turn they describe — including an errored
   turn: a `sensitive` flag on the user's message must not vanish with a failed reply.
3. `after_commit` — the after phase. By default it runs **off the request path** as a tracked
   background task on its own connection, so the response stream closes without waiting on
   classifier latency.

## Inline classification and the epilogue

An epilogue producer that *renders* labels — the built-in `annotations_card`, which emits this
turn's labels as a `ragbits.annotations` event after the reply — needs the after phase to finish
before the stream closes. That is an explicit opt-in on the app, never implied:

```python
app.set_epilogue(annotations_card, classify_inline=True)
```

With `classify_inline=True`, after-phase classification runs inline on the still-open stream
(under the epilogue's wall-clock budget, still cancellable), and producers receive the applied
labels plus the conversation's previous labels to diff against. With it off, producers see empty
labels — the server logs a one-time hint if annotators are configured, since it cannot tell a
label-reading producer from one that ignores labels. Registering an epilogue that never reads
labels stays free: annotation remains on the background path.

Note the epilogue card is live-only — like all epilogue events it is not in the event log and
does not replay (see [Replay](../conversation-history/replay.md)).

## Storage, retention, erasure

Labels are merged into the conversation registry row's metadata under `annotations.<dimension>`,
one row-locked write per turn; the framework stamps `seen` (the sticky union of every label ever
applied), `version`, and `turn_index` on top of the annotator's payload. Erasing a conversation
removes its annotations along with everything else — they live in the registry row that erasure
tombstones (see [Retention and erasure](../conversation-history/retention-and-erasure.md)).
