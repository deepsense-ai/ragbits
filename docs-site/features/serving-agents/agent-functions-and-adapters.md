# Agent functions and adapters

The core server never imports an agent SDK. An agent becomes servable only through the **adapter
seam**: your code yields framework-native events, and a separate adapter distribution — resolved
by the registration's `framework` id — translates them to AG-UI, deserializes stored memory, and
harvests the new memory and usage after the run.

## The agent function contract

A function registered with `@app.agent` (or the older process-global `@rb2.init_agent`)
receives five arguments and yields the SDK's native event stream:

```python
@app.agent(name="flight_search", framework="pydantic_ai")
async def flight_search(user_input, agui_history, agent_history, user_context, settings):
    async with my_agent.run_stream_events(user_input, message_history=agent_history) as events:
        async for event in events:
            yield event
```

| Argument | Type | Meaning |
| --- | --- | --- |
| `user_input` | `str` | The newest user message text from the run input |
| `agui_history` | `list` of AG-UI messages | The frontend's replayed conversation, verbatim |
| `agent_history` | framework-native memory | e.g. Pydantic AI `list[ModelMessage]`; `[]` on turn one |
| `user_context` | `UserContext` | Tenant / conversation / run ids, the authenticated user (`user_id`, `email`, `groups` — from the `Principal`, never from client props), and raw `forwarded_props` |
| `settings` | `dict` | The UI's user-settings payload (`forwardedProps.user_settings`), `{}` if none |

For Pydantic AI the yielded stream is what `Agent.run_stream_events` produces, terminated by
`AgentRunResultEvent` — the adapter reads the new memory and usage off that terminal event. See
[User context](../authentication-and-isolation/user-context.md) for what rides `user_context`.

## Adapter distributions

Adapters are installable distributions declaring the `rb2.adapters` entry-point group. The
entry-point *name* is the framework id; the module exports `build_adapter` (and its catalog-free
`build_tools()` / `build_context()` renderers of the turn's capability set). Installing the
distribution is what makes the framework servable — core carries no framework list.

| Distribution | Framework id | Function path | Class adapter |
| --- | --- | --- | --- |
| `rb2-adapters-pydantic` | `pydantic_ai` | `PydanticFunctionAdapter` (via `@app.agent`) | `PydanticAgentAdapter` — wrap an existing `pydantic_ai.Agent` |
| `rb2-adapters-openai` | `openai_agents` | `OpenAIFunctionAdapter` | `OpenAIAgentAdapter` — wrap an `agents.Agent` (or model name) |
| `rb2-adapters-claude` | `claude_agent` | not supported — `build_adapter` raises | `ClaudeAgentAdapter` only |

Two shapes, one seam:

- **Function path** — register with `@app.agent(framework=...)`; the adapter package translates
  your native event stream. The Claude Agent SDK does not support this shape: its orchestration
  (session resume, the embedded session store) lives inside the adapter itself.
- **Class adapters** — construct the adapter around a ready SDK agent object and hand it to the
  server directly: `app.fastapi(adapters={"my_agent": ClaudeAgentAdapter(...)})`. An explicit
  `adapters=` mapping wins over the app's `@app.agent` registry.

## How a run picks its agent, and why it sticks

A **new** conversation selects its agent by, in order: `forwardedProps.agent` on the run input,
the `AGUI_AGENT` environment variable, or — when exactly one candidate exists — the single
registered agent. From then on the conversation is **pinned to that SDK for life**: a later
`forwardedProps.agent` cannot re-route an old conversation, because its stored agent memory is in
one SDK's native format and no other SDK can read it. (Pinned to the SDK, not the model provider
— switching providers mid-conversation within one SDK is fine.) See
[Event logs and agent memory](../conversation-history/event-logs-and-agent-memory.md).

## Writing a new adapter

Declare the entry point in your distribution and export the hook:

```toml
[project.entry-points."rb2.adapters"]
my_framework = "my_adapter_package"
```

```python
def build_adapter(registration):  # -> an AgentAdapter
    ...
```

`rb2.core.registration.adapter_module()` resolves the id through the entry-point group, and
that group is the only route — there is no import path to fall back on, so a framework id that
nothing declares fails at startup naming the ids that *are* installed (`installed_frameworks()`
returns the same list). Reading the entry-point table imports no adapter, which is what keeps a
server's import graph free of SDKs it does not serve.

Two distributions declaring the same id is refused rather than resolved: entry-point order follows
metadata scan order, so picking one would pick arbitrarily, and the symptom — the wrong adapter
serving an agent — surfaces nowhere near the cause. Duplicates naming the same target (an editable
install shadowing a regular one) are a messy venv, not an ambiguity, and still resolve.
