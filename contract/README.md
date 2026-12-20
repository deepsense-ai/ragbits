# Contracts

Wire specifications ragbits defines for other programs to implement, kept out of the per-context directories (`core/`, `launcher/`, …)
because they belong to no single language. The examples beside each specification are
normative and are meant to be read as test fixtures on both sides.

A contract's **version is an integer**, reported on the wire (`contract_version`) and pinned in a
`versions.json` in the contract fixture tree; the document and fixture directory names (`v1.md`,
`v3/`) are names, not versions, and move only when a meaning changes. Every document that was ever
current stays in the tree unedited except for the banner that says what replaced it; an
implementation that meets a version this build does not support fails at boot naming both integers
(`rb2.contracts`, `launcher/ragbits/src/provider/contract.rs`).

## Public API snapshots

The [Python signatures and enum values](public-api/python.txt) and
[TypeScript exports and emitted declarations](public-api/typescript.txt)
track the language bindings separately from versioned wire contracts. The
[public API conventions](../API_CONVENTIONS.md) explain their scope and how to regenerate them.

## Execution provider

- The launcher requires **version 2** at `GET /v1/info` and uses `/v1/` for project
  registration and instance management.
  [Project protocol](execution-provider/v1.md) · [normative fixtures](execution-provider/v1) ·
  [launcher handshake](../launcher/ragbits/src/provider/remote.rs).
- Scoped runtime operations use **version 3** under `/v3/` after that handshake.
  [Runtime protocol](execution-provider/v3.md) · [fixtures](execution-provider/v3) ·
  [schemas](execution-provider/v3/schema) · [launcher runtime types](../launcher/ragbits/src/provider/contract_v3.rs).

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
  against.
  Fixtures in [`v1/`](insights/v1).
