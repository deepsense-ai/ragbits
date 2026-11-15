# rb2-adapters-pydantic

Pydantic AI adapter for the `ragbits` AG-UI serving layer. Imports as `rb2.adapters.pydantic`
(namespace package — the core `rb2` distribution stays SDK-free).

Two shapes:

- **`PydanticAgentAdapter`** — wrap an existing `pydantic_ai.Agent`; the SDK's own AG-UI
  integration runs it straight from the AG-UI run input.
- **`PydanticFunctionAdapter`** — serve a function registered with `rb2.init_agent`.
  The function receives `(user_input, agui_history, agent_history, user_context, settings)` —
  `agent_history` already deserialized to a native `ModelMessage` list — and yields the native
  event stream from `Agent.run_stream_events`. This package translates those events to AG-UI and
  harvests the new memory blob + usage from the terminal `AgentRunResultEvent`.

## Turn tools and declared tools

A turn's tools (`rb2.current_capabilities().tools`) render from their `ToolSpec` — name,
description and `parameters` as the JSON schema, nothing re-inferred from the handler (ADR 0243):

- **`build_tools()`** — the turn's tools as toolsets, for `run_stream_events(..., toolsets=build_tools() or None)`.
- **`RagbitsTools()`** — the same tools as a capability, for an agent built once:
  `Agent(model, capabilities=[RagbitsTools()])`. Use it or `build_tools()`, not both.

The turn's context blocks (memory, the skill menu, a picked `/skill`, the breakdown, before-phase
labels) are not spliced by the function adapter. Either splice **`build_context()`** yourself
(`instructions=build_context("system") or None`, and `build_context("turn")` ahead of the message), or
attach **`RagbitsTools(context=True)`**: it adds `system` blocks to the agent's instructions and puts
`turn` blocks ahead of the user's message (ADR 0282). Off by default; do not do both.

An application's own `pydantic_ai.Tool`s become Ragbits declarations (for the console, ADR 0169) with
**`declare_pydantic_tool(tool, **declare_kwargs)`** — the `RunContext` argument hidden, a bare
`ToolReturn` return declared as no output — and are bound for one call outside a run with
**`bind_pydantic_tool(tool, run_ctx)`**.

## Billing a product's own model calls

`RecordingModel(model, purpose="title")` wraps a pydantic-ai model so every request it makes is
billed to the running turn under that `purpose` (`rb2.record_llm_calls`, ADR 0163). Use it for a
model the product calls on the turn's behalf — a title generator, memory extraction, redaction.
`llm_call_rows(responses, purpose=...)` builds the same `llm_calls` rows from `ModelResponse`s you
already hold, for a call made outside a wrapped model.

> **Warning:** never wrap the agent's own model. The adapter already records the agent's
> responses, so a wrapped agent model bills every call twice. `purpose=None` is the agent's own
> run; do not use the purpose `answer` either — analytics shows `None` under that name.

A stream is recorded when its consumer exits, so its `duration_ms` runs until then. An aborted
stream records whatever usage it had received; OpenAI sends usage in the last chunk, so an early
abort can record 0 tokens.

`rb2.core.registration` resolves this module automatically for `framework="pydantic_ai"`;
see `examples/pydantic_travel/server.py` for the end-to-end flow.
