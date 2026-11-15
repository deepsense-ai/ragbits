---
name: ragbits-agent-setup
description: Set up and serve an agent on ragbits v2 (package rb2) — rb2.create_app(), the @app.agent function contract, the streaming shape for Pydantic AI, OpenAI Agents SDK, Claude Agent SDK, ragbits v1 and pi, the agent's extension roster, per-channel handlers, uploads, artifacts, and running with uv or the ragbits launcher. Use when writing or changing server.py or agent.py, registering a new agent, switching SDKs, or when a turn loses memory, repeats history or fails to stream.
---

# Set up an agent

Every app is one `RagbitsApp`. An agent is a function the app registers; it yields the SDK's
**native** events and the installed adapter translates them to AG-UI, stores the SDK's memory and
attributes usage. (Python packages use the working name `ragbits`.)

## Scaffold or start by hand

```sh
ragbits init --name helpdesk --framework pydantic_ai --dir helpdesk   # or run `ragbits init` for the wizard
cd helpdesk && cp .env.example .env    # put the model key here
ragbits up                               # chat at /, console at /admin/
```

By hand, a project depends on `ragbits` plus one adapter distribution
(`rb2-adapters-pydantic`, `rb2-adapters-openai`, `rb2-adapters-claude`,
`rb2-adapters-ragbits`, `rb2-adapters-pi`).

## The agent function

```python
from collections.abc import AsyncIterator
from typing import Any

import rb2
from pydantic_ai import Agent
from rb2.web import WebChannel

agent = Agent("openai:gpt-4o-mini", instructions="You are a concise helpdesk assistant.", defer_model_check=True)

app = rb2.create_app()
app.add_channel(WebChannel().set_title("Helpdesk"))  # no channel serves until you add one


@app.agent(name="helpdesk")  # framework defaults to "pydantic_ai"
async def helpdesk(
    user_input: str,  # this turn's user text
    agui_history: list[Any],  # what the user saw: the replayed AG-UI messages
    agent_history: list,  # the SDK's own memory, restored ([] on turn one)
    user_context: rb2.UserContext,  # tenant_id, conversation_id, run_id, user_id, email, roles, scopes, channel_id
    settings: dict,  # the UI's per-turn settings
) -> AsyncIterator[Any]:
    async with agent.run_stream_events(user_input, message_history=agent_history) as events:
        async for event in events:
            yield event


if __name__ == "__main__":
    app.run()
```

`@app.agent` works bare, with keywords (`name=`, `framework=`, `extensions=`, `rest=`, `channel=`),
or without a decorator: `app.agent(name="helpdesk", handler=helpdesk)` returns the app, so it chains.

## Streaming shape per SDK

**Pydantic AI** (`framework="pydantic_ai"`, the default) — stream the run's events; the final
`AgentRunResultEvent` is where the adapter reads memory and usage. Shown above.

**OpenAI Agents SDK** (`framework="openai_agents"`) — memory is input-list replay. Append the new
user message, stream, then **yield the result handle last**:

```python
from agents import Runner
from rb2.adapters.openai import build_tools


@app.agent(name="travel", framework="openai_agents")
async def travel(user_input, agui_history, agent_history, user_context, settings):
    agent = build_agent(extra_tools=build_tools())  # this turn's capability tools as function tools
    items = [*agent_history, {"role": "user", "content": user_input}] if user_input else list(agent_history)
    result = Runner.run_streamed(agent, items)
    async for event in result.stream_events():
        yield event
    yield result  # without it the turn's memory and usage are lost
```

**Claude Agent SDK** (`claude_agent`) — a class adapter, no agent function. It resumes through its
own session store and attaches capability tools as an in-process MCP server:

```python
import uvicorn
from rb2.core.config import serve_host, serve_port
from rb2.adapters.claude import ClaudeAgentAdapter

adapter = ClaudeAgentAdapter(model="claude-haiku-4-5", system_prompt=SYSTEM_PROMPT)
uvicorn.run(app.fastapi(adapters={"claude_agent": adapter}), host=serve_host(), port=serve_port())
```

The `claude` CLI must be installed and signed in.

**ragbits v1 agent** (`framework="ragbits"`) — build the agent **inside** the function (a shared
v1 `Agent` leaks history between conversations), pass `run_context()`, yield the handle last:

```python
from ragbits.agents import Agent
from ragbits.core.llms import LiteLLM
from rb2.adapters.ragbits import prepare_agent, run_context


@app.agent(name="assistant", framework="ragbits")
async def assistant(user_input, agui_history, agent_history, user_context, settings):
    agent = prepare_agent(Agent(llm=LiteLLM("gpt-4o-mini"), prompt=SYSTEM_PROMPT, tools=[...]), agent_history)
    handle = agent.run_streaming(user_input, context=run_context())
    async for item in handle:
        yield item
    yield handle
```

**ragbits v1 `ChatInterface`** — mount an unmodified v1 app in one line. Add the web channel
first; the interface writes its welcome and starters onto it:

```python
from rb2.adapters.ragbits import serve_chat_interface

app = rb2.create_app().add_channel(WebChannel())
serve_chat_interface(app, KnowledgeDesk, name="knowledge_desk")
```

**pi** (`pi`) — a class adapter that drives the `pi` CLI over RPC:

```python
from rb2.adapters.pi import PiAgentAdapter

adapter = PiAgentAdapter(provider="anthropic", model="claude-sonnet-4-5", system_prompt="Be concise.")
fastapi_app = app.fastapi(adapters={"pi": adapter})
```

## Rules the adapter cannot enforce

- `agent_history` is the agent's memory and `agui_history` is what the user saw. Never rebuild one
  from the other; pass `agent_history` to the SDK as its message history.
- Read identity from `user_context` (`user_id`, `tenant_id`, `roles`, `scopes`), never from
  `settings` or `forwarded_props`, which the client controls.
- Build per-conversation SDK objects inside the function. Module-level agents are fine only when the
  SDK keeps no per-run state on them (Pydantic AI, OpenAI Agents).
- Never hand-build AG-UI events. For a custom event use `rb2.emit_event`; for a file use
  `rb2.emit_artifact`.
- Work you start must die with the turn: the user's Stop cancels the run, and a detached task keeps
  spending tokens unseen.

## Tools, files and context

- What extensions give the model (connection tools, the skills menu, remembered facts) arrives
  through the turn's capability: tools plus context blocks. The Claude and Pi adapters attach both
  themselves. With Pydantic AI, OpenAI Agents and Ragbits the agent function passes them in with
  its adapter package's `build_tools()` and `build_context()`, e.g.
  `agent.run_stream_events(..., toolsets=build_tools() or None, instructions=build_context() or None)`.
  Without `build_context()` a tool such as `skills__read_skill` is offered but its menu is not, and
  memory's entries never reach the model.
- `rb2.emit_artifact(name, data, mime_type)` from inside a tool hands a file to the user; outside
  a served turn it logs and does nothing.
- `rb2.current_context()` gives a tool the turn's identity; `rb2.current_capabilities()` the
  turn's capability set (including `before`-phase annotation labels).
- `app.set_uploads(True, max_bytes=..., max_count=..., allowed_mime_types=[...])` turns on the
  composer's attach button; files arrive on the user message as native multimodal content.

## Roster: which extensions an agent sees

```python
@app.agent(name="support", extensions=["memory", "skills"], rest="after")
```

`extensions` pins those ids first, in that order, for hooks and capability merge (order decides a
tool-name collision). `rest` places every other installed extension: `"after"` (default),
`"before"`, or `"skip"` (the pin becomes a whitelist for this agent's turns). A pin naming an id that
is not installed is a boot error. The roster never unmounts routes; to remove a feature use
`disabled(id)` in `app.configure` (see `ragbits-extensions`).

## One agent, a handler per channel

```python
app.agent(name="travel", handler=travel).agent(name="travel", channel="slack", handler=travel_in_slack)
```

The first registration serves every channel; a `channel=` registration serves only that channel's
turns and shares the agent's framework, roster and conversations. `user_context.channel_id` says
where a turn came from.

## Running

- Bare: `uv run server.py`. `app.run()` serves on `AGUI_PORT` (default 8100). Without a channel the
  app still serves `POST /agui` and the HTTP API, and `/` explains how to add one.
- Under the launcher: `ragbits up` in the project directory. It runs `uv run server.py`, loads `.env`,
  proxies the app and prints the chat and console URLs. Anything else goes in a checked-in
  `ragbits.toml` (`[project] command = [...]`).
- The web channel serves a built chat UI only when you pass it:
  `WebChannel().set_frontend(os.environ.get("RAGBITS_FRONTEND_DIST"))`.
- Storage is created on first run under `.ragbits/`. Nothing to migrate by hand.
- `RAGBITS_AUTH_DISABLED=1` is for local development only; with a public `BASE_URL` it is a boot error.
- The model is configuration: read it from the environment (`PYDANTIC_AI_MODEL`,
  `OPENAI_AGENTS_MODEL`, `CLAUDE_AGENT_MODEL`). Pydantic AI's `test` model runs a turn with no key.

## Checklist

- [ ] One `rb2.create_app()`; agent registered with a stable `name` (conversations are pinned to it).
- [ ] `framework=` matches the installed adapter; OpenAI and ragbits functions yield the handle last.
- [ ] `agent_history` passed as SDK memory; nothing reconstructed from `agui_history`.
- [ ] Identity read from `user_context`.
- [ ] A channel added (`app.add_channel(WebChannel()...)`) if people should chat in a browser.
- [ ] Features configured in one `app.configure([...])`, not `app.use`.
- [ ] Runs with `uv run server.py` and with `ragbits up`.
