---
title: otel
head_title: otel · ragbits v2 extensions
eyebrow: Extension
lede: One OpenTelemetry span per turn, carrying the model, tokens, cost and latency, exported to Langfuse or any other OTLP backend.
meta:
  - Package <code>rb2-otel</code>
  - Shows up in your tracing backend
---

## Use case {#use-case}

**Every turn in the tracing backend.** Acme's operations team already watches Langfuse. Helpdesk turns should show up there with model, tokens, cost and latency, without touching the agent.
{: .uc }

Acme Helpdesk is the support agent every extension page uses as its example. With otel on, the server wraps each turn in a span (OpenTelemetry's timed record of one operation) and fills it from what it already knows about the turn. Spans leave over OTLP, OpenTelemetry's wire protocol, so the backend can be Langfuse today and something else later. The agent function does not change.

## Set it up {#set-it-up}

```bash
uv add rb2-otel
```

The extension is loaded as soon as it is installed, but it exports nothing until `OTEL_ENABLED` is set. It has no factory and needs no `app.configure([...])` entry: everything is read from the server's environment.

For any OTLP backend, switch it on and name the collector:

```bash
OTEL_ENABLED=1
OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
OTEL_SERVICE_NAME=acme-helpdesk
```

For Langfuse, set a project's key pair instead of the endpoint. When both keys are present, the spans go to Langfuse:

```bash
OTEL_ENABLED=1
LANGFUSE_HOST=http://localhost:3000
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
OTEL_SERVICE_NAME=acme-helpdesk
```

From a checkout of the repository, `mise run langfuse:up` starts a self-hosted Langfuse for development at `http://localhost:3000`. Create a project there and copy its keys.

The one thing you can say in code is that an app with the package installed should not use it:

```python title="server.py"
from rb2 import disabled

app.configure([disabled("otel")])
```

## What people see {#what-people-see}

<figure class="diagram"><svg viewBox="0 0 760 236" role="img" aria-label="One agui.turn span per turn, with GenAI attributes: system, request and response model, input, output and total tokens, tool calls and cost, plus conversation and tenant ids.">
  <line class="grid" x1="20" y1="34" x2="740" y2="34"/>
  <text class="s" x="20" y="24">0 ms</text><text class="s" x="740" y="24" text-anchor="end">1.42 s</text>
  <rect class="bar" x="20" y="44" width="720" height="22" rx="4"/><text class="t" x="30" y="60" style="fill:#fff">agui.turn · helpdesk</text>
  <rect class="bar b2" x="60" y="74" width="300" height="16" rx="4"/><text class="s" x="368" y="86">model call · tool: acme-orders__lookup_order</text>
  <rect class="bar b3" x="370" y="98" width="340" height="16" rx="4"/><text class="s" x="364" y="110" text-anchor="end">model call · answer</text>
  <text class="m" x="20" y="146">gen_ai.system = "openai"</text><text class="m" x="20" y="166">gen_ai.request.model = "gpt-4o-mini"</text><text class="m" x="20" y="186">gen_ai.usage.tool_calls = 1</text><text class="m" x="20" y="206">conversation.id · tenant.id</text>
  <text class="m" x="400" y="146">gen_ai.usage.input_tokens = 1184</text><text class="m" x="400" y="166">gen_ai.usage.output_tokens = 96</text><text class="m" x="400" y="186">gen_ai.usage.cost_usd = 0.00024</text><text class="m" x="400" y="206">langfuse.session.id = conversation</text>
</svg><figcaption>One <code>agui.turn</code> span per turn with GenAI semantic-convention attributes, filled from what the server already records. The two shorter bars and the numbers are illustration: the extension emits the top span only.</figcaption></figure>

- **In your tracing backend:** one `agui.turn` span per turn, under the service name you set, with the attributes above and the span's duration as the turn's latency.
- **In Langfuse:** the turns of one conversation grouped as a session.
- **In the chat and the console:** nothing. The extension has no page and no route.

## Options {#options}

All of them are environment variables.

| Option | Default | What it does |
| --- | --- | --- |
| `OTEL_ENABLED` | off | The switch. `1`, `true`, `yes` or `on` starts the exporter when the server starts. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | `http://localhost:4318` | The base URL of an OTLP/HTTP collector. Spans are posted to `/v1/traces` under it. |
| `OTEL_SERVICE_NAME` | `ragbits-serve` | The `service.name` your backend files the spans under. |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` | unset | A Langfuse project's key pair. With both set, spans go to Langfuse with these as credentials and `OTEL_EXPORTER_OTLP_ENDPOINT` is not used. |
| `LANGFUSE_HOST` | `http://localhost:3000` | Where Langfuse runs. Spans go to its OTLP route, `/api/public/otel`. |

A backend that needs its own headers is the one case for code: call `setup_otel(endpoint=..., headers=...)` from `rb2.otel` once at startup. The extension then exports through it and flushes it on shutdown.

## How it works {#how-it-works}

- **The turn span.** A turn hook opens one span named `agui.turn` around the whole turn, including the streamed reply, and closes it when the turn ends. The span's duration is the turn's latency.
- **Attributes.** `conversation.id`, `tenant.id` and `langfuse.session.id` (the conversation id) are set when the span opens. When the turn ends, the server's record of it fills the rest, in OpenTelemetry's GenAI naming: `gen_ai.system` (the provider), `gen_ai.request.model`, `gen_ai.response.model`, and under `gen_ai.usage.` the `input_tokens`, `output_tokens`, `total_tokens`, `cached_tokens`, `tool_calls` and `cost_usd`. A value the server does not have is left out.
- **Failures.** A turn that raises marks its span as an error, with `error.type` set to the exception's class name. The message and the stack stay in the server log, because provider errors often quote the request.
- **No content, no person.** Messages, replies and user ids are never put on a span. `tenant.id` says which organisation the turn belongs to.
- **No per-SDK code.** The span is filled from the turn's record, so it is the same for every agent SDK. The extension emits this one span and none per model call or tool call.
- **Export.** Spans are batched and sent over OTLP/HTTP. A graceful shutdown flushes what is still buffered.
- **Storage and erasure.** Nothing is stored in the app's database, so erasing a conversation or a tenant removes nothing here. Spans already exported live in your backend and are deleted there.
- **Off means off.** Without `OTEL_ENABLED` the hook still runs, but the span records nothing and nothing is exported. `disabled("otel")`, or `RAGBITS_DISABLE_EXTENSIONS=otel` at deploy, removes the hook as well.

## Related {#related}

- [Health and metrics](operate-health.html): the probe and metrics routes, the counterpart to tracing.
- [analytics](ext-analytics.html): conversations, tokens and spend in the console, from the same records.
- [evaluations](ext-evaluations.html): score the recorded conversations themselves. A span carries numbers, never content.
- [workflows](ext-workflows.html): operations an operator runs from the console.
- [Extension reference](extension-reference.html#turn-hooks): the turn hooks this extension is built on.
- [Configure in one place](extensions.html#configure-in-one-place): `disabled(...)` and what an operator can switch.
- Source: [`extensions/rb2-otel`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-otel), traced in [`examples/extension_tour`](https://github.com/deepsense-ai/ragbits/tree/main/examples/extension_tour) when `OTEL_ENABLED=1`.

<div class="next" data-ext-next></div>
