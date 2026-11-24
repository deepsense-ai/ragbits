# Contracts

Wire specifications ragbits defines for other programs to implement, kept out of the per-context directories (`core/`, `launcher/`, …)
because they belong to no single language. The examples beside each specification are
normative and are meant to be read as test fixtures on both sides.

A contract's **version is an integer**, reported on the wire (`contract_version`) and pinned in a
`versions.json` beside the current fixtures; the document and fixture directory names (`v1.md`,
`v3/`) are names, not versions, and move only when a meaning changes. Every document that was ever
current stays in the tree unedited except for the banner that says what replaced it; an
implementation that meets a version this build does not support fails at boot naming both integers
(`rb2.contracts`, `launcher/ragbits/src/provider/contract.rs`).

## Execution provider

- [`execution-provider/v3.md`](execution-provider/v3.md) — **current, version 3.** How the
  launcher asks an environment to run a project's host instances, bring scoped agent runtimes into
  existence (pooled, per conversation, per user), observe, drain and terminate them, and how a
  runtime's credentials stay narrower than its host's. Fixtures in [`v3/`](execution-provider/v3),
  JSON Schemas for every shape in [`v3/schema/`](execution-provider/v3/schema).
- [`execution-provider/v1.md`](execution-provider/v1.md) — historical: versions 1 and 2, the
  fixed-replica interface with one embedded database per instance ([ADR 0026](../docs.old/adr/0026-agents-run-behind-one-execution-provider-seam.md),
  [ADR 0028](../docs.old/adr/0028-registration-is-a-json-spec-of-a-pushed-image.md)). Served by
  providers under `/v1/` for as long as a version 2 launcher exists.

## Agent image

- [`agent-image/v2.md`](agent-image/v2.md) — **current, version 2.** What a container image owes
  so any execution provider can run it as a host or as an agent runtime: the roles, the environment
  each may hold, the registration handshake, the runtime token, and the conformance checks
  `ragbits-conform` holds a version 2 image to. Fixtures in [`v2/`](agent-image/v2).
- [`agent-image/v1.md`](agent-image/v1.md) — historical: version 1, one process per instance
  owning its own embedded database. Still the table `ragbits-conform` judges a version 1 image by,
  and the reference for the annotation and launcher-token fixtures version 2 leaves unchanged.

## Insights

- [`insights/v1.md`](insights/v1.md) — **current, version 1.** The quality datasets, conversation
  ratings, module readiness and drill-in links the console's Insights area and its extensions build
  against ([ADR 0287](../docs/adr/0287-insights-quality-datasets-ratings-and-readiness-share-one-contract.md)).
  Fixtures in [`v1/`](insights/v1).
