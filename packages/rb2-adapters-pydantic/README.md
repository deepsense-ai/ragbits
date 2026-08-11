# rb2-adapters-pydantic

Pydantic AI adapter for the `ragbits` AG-UI serving layer. Imports as `rb2.adapters.pydantic`
(namespace package — the core `rb2` distribution stays SDK-free).

Two shapes:

- **`PydanticAgentAdapter`** — wrap an existing `pydantic_ai.Agent`; the SDK's own AG-UI
  integration runs it straight from the AG-UI run input.
- **`PydanticFunctionAdapter`** — serve a function registered with `rb2.serve.init_agent`.
  The function receives `(user_input, agui_history, agent_history, user_context, settings)` —
  `agent_history` already deserialized to a native `ModelMessage` list — and yields the native
  event stream from `Agent.run_stream_events`. This package translates those events to AG-UI and
  harvests the new memory blob + usage from the terminal `AgentRunResultEvent`.

`rb2.serve.registration` resolves this module automatically for `framework="pydantic_ai"`;
see `examples/pydantic_travel/server.py` for the end-to-end flow.
