# Annotation contract

The **write-time annotation contract** ships in this distribution, `rb2-annotations`, and imports
as `rb2.annotations` ([ADR 0260](../../docs/adr/0260-five-integration-kinds.md): one distribution
ships one extension, so it left `rb2-analytics`, which only depends on it now). The contract
module's types and merge functions import only the standard library. The same distribution also
carries the serve extension that runs the contract inside ragbits (`rb2.annotations.serve`: the
`annotations(...)` factory behind the `rb2.extensions` entry point, and the launcher-only
`/api/annotations/preview` and `/api/annotations/status` routes) and, behind the `llm` extra, the
LLM classifier for dimensions declared as data. The analytics read API is not here: it is
`rb2-analytics`.

Write-time annotations attach **content-free labels** to a conversation as its turn persists —
topic, language, sensitivity, resolved/unresolved, … — under two contracts:

- **Privacy** — a label is always a value from the annotator's declared closed set, never a quote,
  so it survives a retention purge of the content classes.
- **Best-effort** — every classifier/render/store failure is logged and swallowed; a broken
  annotator can never fail a turn.

The contract module provides:

- `Annotator` / `TurnText` / `AppliedAnnotation` — the dimension declaration and the transient text.
- `ranked_labels` / `single_label` — payload renderers; `normalize_stored_annotations` — the stored
  record's reverse.
- `classify_annotations` / `annotate_turn` — the best-effort classification flow.
- `merge_annotations` — the single definition of the stored-shape semantics (sticky `seen`, stamps).
- `AnnotationStore` — the persistence **seam**: an injected `async` callable the host provides.

**What lives in the host, not in the contract module:** where labels are stored (the
`AnnotationStore` implementation), and how the classified text is assembled from the host's own
history. In this repo the host is this distribution's own serve extension, `rb2.annotations.serve`:
it stores through `AguiStore.store_annotations` / `astore_annotations` and assembles the text with
`user_messages_from_log` / `user_messages_from_run_input` (all three from `rb2.ext.record`).
Another host — e.g. internal-rag over an async SQLAlchemy stack — implements the same seam over its
own store.

**Who reads the labels back:** `rb2-analytics` aggregates them per conversation alongside spend
([ADR 0022](../../docs.old/adr/0022-analytics-is-one-cross-tenant-read-model-launcher-only.md)). It reads only what this package's `merge_annotations` already stores and adds nothing
to the write path — which is why the stored shape's two costs are worth knowing about here: the record
carries no timestamp (recoverable from the turn it stamps) and each turn overwrites the last, so only
the sticky `seen` union preserves any history at all.

See [ADR 0010](../../docs.old/adr/0010-annotations-are-opt-in-closed-label-classification-in-the-turn-transaction.md) (the seam's semantics); the persistence inversion behind the injected seams and this extraction are
done work.

## Status, readiness and Insights

`GET /api/annotations/status` (launcher-only, relayed verbatim by the launcher) reports what this
instance runs: the applied revision, each configured dimension's observed health (`dimensions`),
the configured ones switched off (`disabled`), every dimension a turn classifies with and its
**effective source** — `declared` in code or `configured` in the console, a declared name winning a
clash — with its taxonomy version (`effective`), and the Insights readiness block (`insights`,
`ragbits.insights.v1` §4, decided in `rb2.annotations.readiness`): `unconfigured` when no dimension is
active, `no_data` until a bounded scan finds a labelled conversation, `ready` after. Checks name
dimensions and versions only — never a label value or a conversation. The body is pinned by
`contract/agent-image/v1/annotation-status.example.json`.

The console's Annotation dimensions page drills into Analytics over the native `annotations` facts
with the contract's link, filtered to **current** labels (`role in [main, additional]`); a
`seen_only` label is sticky and undated, so it is counted apart and never charted as history.
Deterministic test fixtures — a multi-label conversation script and configured documents for reload
and switched-off behaviour — live in `tests/annotations_fixtures.py`.
