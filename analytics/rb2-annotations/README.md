# rb2-annotations

The host-agnostic **write-time annotation contract**, installable on its own and importable as
`rb2.annotations` (a PEP 420 namespace package alongside `rb2` core, the same shape as
`rb2-otel`).

Write-time annotations attach **content-free labels** to a conversation as its turn persists —
topic, language, sensitivity, resolved/unresolved, … — under two contracts:

- **Privacy** — a label is always a value from the annotator's declared closed set, never a quote,
  so it survives a retention purge of the content classes.
- **Best-effort** — every classifier/render/store failure is logged and swallowed; a broken
  annotator can never fail a turn.

This distribution ships only the *contract*, dependency-free (stdlib only):

- `Annotator` / `TurnText` / `AppliedAnnotation` — the dimension declaration and the transient text.
- `ranked_labels` / `single_label` — payload renderers; `normalize_stored_annotations` — the stored
  record's reverse.
- `classify_annotations` / `annotate_turn` — the best-effort classification flow.
- `merge_annotations` — the single definition of the stored-shape semantics (sticky `seen`, stamps).
- `AnnotationStore` — the persistence **seam**: an injected `async` callable the host provides.

**What lives in the host, not here:** where labels are stored (the `AnnotationStore` implementation),
and how the classified text is assembled from the host's own history. In this repo the host is the
`ragbits` serving layer (`AguiStore.astore_annotations` + `serve.events` transcript helpers); another
host — e.g. internal-rag over an async SQLAlchemy stack — implements the same seam over its own store.

**Who reads the labels back:** `rb2-analytics` aggregates them per conversation alongside spend
([ADR 0022](../../docs/adr/0022-analytics-is-one-cross-tenant-read-model-launcher-only.md)). It reads only what this package's `merge_annotations` already stores and adds nothing
to the write path — which is why the stored shape's two costs are worth knowing about here: the record
carries no timestamp (recoverable from the turn it stamps) and each turn overwrites the last, so only
the sticky `seen` union preserves any history at all.

See [ADR 0010](../../docs/adr/0010-annotations-are-opt-in-closed-label-classification-in-the-turn-transaction.md) (the seam's semantics); the persistence inversion behind the injected seams and this extraction are
done work.
