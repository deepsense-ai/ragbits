# OpenTelemetry observability

Installing the `rb2-otel` distribution wraps every agent turn in one **`agui.turn` span**,
attributed with GenAI semantic conventions and exported over OTLP/HTTP — to Langfuse when its key
pair is configured, to a plain OTLP collector otherwise. It is the minimal serve extension: turn
hooks plus a lifespan, no routes, no schema, and no per-SDK code — the span is filled from the
`TurnContext` the serving layer already has, so every adapter is covered identically.

## One span per turn

The extension's `turn_scope` hook opens the span around the adapter stream and fills it on exit,
when the turn's usage and model are known; latency is the span's own duration.

| Attribute | Value |
| --- | --- |
| `conversation.id`, `tenant.id` | Identity — known up front |
| `langfuse.session.id` | The conversation id, so Langfuse groups a conversation's turns into one session |
| `gen_ai.system`, `gen_ai.request.model`, `gen_ai.response.model` | Provider and model |
| `gen_ai.usage.input_tokens` / `output_tokens` / `total_tokens` / `cached_tokens` / `tool_calls` / `cost_usd` | The turn's usage |
| `error.type` | On a failed run: the exception **class name** only |

There is deliberately no `langfuse.user.id`: real user ids are kept out of the backend, and
setting it to the tenant would make Langfuse's per-"user" analytics silently mean per-org —
`tenant.id` carries the org dimension honestly.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `OTEL_ENABLED` | off | Master switch (`1/true/yes/on`). Off, the tracer hands out non-recording spans: the hooks still run, every attribute write is a no-op, nothing is exported. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | `http://localhost:4318` | OTLP/HTTP collector base (the exporter appends `/v1/traces`) |
| `OTEL_SERVICE_NAME` | `ragbits-serve` | The `service.name` resource attribute |
| `LANGFUSE_HOST` | `http://localhost:3000` | Langfuse instance |
| `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` | — | When **both** are set, export goes to `{host}/api/public/otel` with Basic auth instead of the plain collector |

The lifespan owns exporter setup and teardown: spans are batched, and a graceful shutdown
flushes the buffer so the last in-flight turns are not lost.

## No content in spans, ever

Spans carry identifiers, token counts, and model names — **never prompt or response text**. The
one tempting leak is closed deliberately: a failed run records only the exception *type*, not its
message or stack, because provider errors routinely quote request content (a 400 embedding a
prompt excerpt) and the OTLP destination is off-box. The full exception stays in the server log,
which the trace backend does not need.
