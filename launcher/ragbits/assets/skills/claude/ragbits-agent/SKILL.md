---
name: ragbits-agent
description: How to write and modify the agent function in a ragbits project — the framework-native event contract, the two-histories rule, per-framework streaming patterns. Use when changing agent.py or the registered agent function in server.py.
---

# Writing the agent

The registered function (`@app.agent` in `server.py`) yields **framework-native events**; the
installed adapter translates them to AG-UI. Never hand-build AG-UI events in agent code.

Signature (all frameworks): `(user_input, agui_history, agent_history, user_context, settings)`.

## Per-framework streaming shape

**Pydantic AI** — stream the run's own events; the final `AgentRunResultEvent` is how the adapter
harvests memory/usage:

```python
async with agent.run_stream_events(user_input, message_history=agent_history) as events:
    async for event in events:
        yield event
```

**OpenAI Agents SDK** — continuation is input-list replay; terminate by yielding the result
handle so the adapter can read memory/usage off it:

```python
input_items = [*agent_history, {"role": "user", "content": user_input}]
result = Runner.run_streamed(build_agent(), input_items)
async for event in result.stream_events():
    yield event
yield result
```

**Claude Agent SDK** — a class adapter, no agent function: configure
`ClaudeAgentAdapter(model=..., system_prompt=...)` and serve it via
`app.fastapi(adapters={"claude_agent": adapter})`. It resumes through its own session store.

## Rules that are not style preferences

- `agent_history` is the agent's memory, `agui_history` is what the user saw. Never rebuild one
  from the other.
- Identity (user, tenant) comes from `user_context`, never from `settings`/forwarded props.
- Long-running work must die with the turn: the user's stop tears the run down, and anything you
  detached keeps burning tokens invisibly.
- Tools can stream a produced file to the user with `rb2.emit_artifact(name, data, media_type)`
  and read ambient turn identity via `rb2.current_context()`.
