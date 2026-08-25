# Contracts

Wire specifications ragbits defines for other programs to implement, kept out of the per-context directories (`core/`, `launcher/`, …)
because they belong to no single language. The examples beside each specification are
normative and are meant to be read as test fixtures on both sides.

- [`execution-provider/v1.md`](execution-provider/v1.md) — how the launcher asks an environment to
  run a project's instances, address them, report their health and terminate them ([ADR 0026](../docs/adr/0026-agents-run-behind-one-execution-provider-seam.md)).
- [`agent-image/v1.md`](agent-image/v1.md) — the other half: what a container image owes so any
  execution provider can run it, and the conformance checks `ragbits-conform` holds it to.
