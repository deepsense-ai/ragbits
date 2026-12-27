# rb2-adapters-pydantic

Pydantic AI adapter for the `ragbits` AG-UI serving layer. Imports as `rb2.adapters.pydantic`
(namespace package — the core `rb2` distribution stays SDK-free).

Register a reusable agent directly. Ragbits passes the new input, including accepted files,
and the stored message history on each turn.

```python
import rb2
from pydantic_ai import Agent

agent = Agent("test")
app = rb2.create_app().add_agent(agent, name="answer")
```

For a fresh agent each turn, pass `factory=build_agent`. To customize the SDK call, replace
the registration with `@app.agent`. Both paths use the function adapter.

## Adapter classes

- **`PydanticAgentAdapter`** — wrap an existing `pydantic_ai.Agent`; the SDK's own AG-UI
  integration runs it straight from the AG-UI run input.
- **`PydanticFunctionAdapter`** — serve `app.add_agent` and `@app.agent`.
  Declare the inputs you use by name. `agent_history` is a list of native model messages.
  `stream_run` manages the SDK's stream context and forwards the final `AgentRunResultEvent`
  for memory and usage.

```python
from rb2.adapters.pydantic import AgentHistory, stream_run


@app.agent
def answer(user_input: str, agent_history: AgentHistory):
    return stream_run(agent.run_stream_events(user_input, message_history=agent_history))
```

For file uploads in a custom function, request `user_context` and use `build_input(user_input, user_context)` as
the prompt. For custom processing use an async generator and yield every SDK event.

## Turn tools and declared tools

A turn's tools (`rb2.current_capabilities().tools`) render from their `ToolSpec` — name,
description and `parameters` as the JSON schema, nothing re-inferred from the handler:

- **`build_tools()`** — the turn's tools as toolsets, for `run_stream_events(..., toolsets=build_tools() or None)`.
- **`RagbitsTools()`** — the same tools as a capability, for an agent built once:
  `Agent(model, capabilities=[RagbitsTools()])`. Use it or `build_tools()`, not both.

The turn's context blocks (memory, the skill menu, a picked `/skill`, the breakdown, before-phase
labels) are not spliced by the function adapter. Either splice **`build_context()`** yourself
(`instructions=build_context("system") or None`, and `build_context("turn")` ahead of the message), or
attach **`RagbitsTools(context=True)`**: it adds `system` blocks to the agent's instructions and puts
`turn` blocks ahead of the user's message. Off by default; do not do both.

An application's own `pydantic_ai.Tool`s become Ragbits declarations (for the console) with
**`declare_pydantic_tool(tool, **declare_kwargs)`** — the `RunContext` argument hidden, a bare
`ToolReturn` return declared as no output — and are bound for one call outside a run with
**`bind_pydantic_tool(tool, run_ctx)`**.

## Billing a product's own model calls

`RecordingModel(model, purpose="title")` wraps a pydantic-ai model so every request it makes is
billed to the running turn under that `purpose` (`rb2.record_llm_calls`). Use it for a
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
see [`examples/pydantic_travel`](https://github.com/deepsense-ai/ragbits/tree/main/examples/pydantic_travel) for the end-to-end flow.
