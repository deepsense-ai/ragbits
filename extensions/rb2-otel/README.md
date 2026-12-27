# rb2-otel

OpenTelemetry observability for the `ragbits` AG-UI serving layer. Imports as `rb2.otel`
(namespace package — the core `rb2` distribution stays observability-free).

It is **SDK-agnostic**: one `agui.turn` span per turn, filled from the `TurnContext` the
serving layer already populates (provider, model, tokens, latency, status) using GenAI semantic
conventions (`gen_ai.*`). No per-SDK code, no adapter changes.

Telemetry is emitted as plain OTel over OTLP, so the backend stays swappable. The `rb2.otel.langfuse`
submodule wires the OTLP endpoint + auth for a self-hosted Langfuse (see [`examples/langfuse`](https://github.com/deepsense-ai/ragbits/tree/main/examples/langfuse)).

Opt-in via env (`OTEL_ENABLED`); off by default.
