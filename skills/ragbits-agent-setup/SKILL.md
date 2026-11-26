---
name: ragbits-agent-setup
description: Set up and serve an agent on ragbits v2 (package rb2) — rb2.create_app(), the @app.agent function contract, the streaming shape for Pydantic AI, OpenAI Agents SDK, Claude Agent SDK, ragbits v1 and pi, the agent's own tools (calculations in code), documents the person attaches, the agent's extension roster, per-channel handlers, artifacts, and running with uv or the ragbits launcher. Use when writing or changing server.py or agent.py, registering a new agent, giving it a tool or uploaded documents to read, switching SDKs, or when a turn loses memory, repeats history or fails to stream.
---

# Set up an agent

Every app is one `RagbitsApp`. An agent is a function the app registers; it yields the SDK's
**native** events and the installed adapter translates them to AG-UI, stores the SDK's memory and
attributes usage. 

## Scaffold or start by hand

```sh
ragbits init --name helpdesk --framework pydantic_ai --dir helpdesk   # or run `ragbits init` for the wizard
cd helpdesk                              # .env is there already: put the model key in it
ragbits up                               # chat at /, console at /admin/
```

What `ragbits init` leaves, and where a change goes:

| File | Holds |
| --- | --- |
| `agent.py` (Pydantic AI, OpenAI Agents) | the SDK's agent: instructions and tools |
| `server.py` | the app, the web channel, uploads, the registered agent. With the Claude Agent SDK there is no `agent.py`: the system prompt and the tools are on the adapter here |
| `config.py` | every value the project reads (model, welcome text, starter prompts), each with its default |
| `extensions/` | one file per configured extension |
| `.env` | the model key and per-machine overrides. `ragbits up` refuses to start without the file |

By hand, a project depends on `rb2` plus one adapter distribution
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

adapter = ClaudeAgentAdapter(
    model="claude-haiku-4-5",
    system_prompt=SYSTEM_PROMPT,
    tools=[],  # the agent's own tools, see "The agent's own tools"
    builtin_tools=[],  # none of Claude Code's Bash, Read, Write, WebFetch
)
uvicorn.run(app.fastapi(adapters={"claude_agent": adapter}), host=serve_host(), port=serve_port())
```

It answers through Claude Code's sign-in on the machine (`claude` signed in once), or through
`ANTHROPIC_API_KEY` in `.env` when that is set. Always pass `builtin_tools`: left out, the model is
offered every Claude Code tool, shell included, on the machine the server runs on. The other
parameters are `allowed_tools`, `max_turns` (default 8), `permission_mode` and `max_buffer_bytes`.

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

## The agent's own tools

Anything the agent must get exactly right is a Python function: arithmetic, a comparison, a lookup.
The model reads values out of the conversation and the documents and passes them in; the function
computes; the model reports what came back. Say so in the instructions ("never calculate yourself:
call `shipping_cost`"), or a model will do the sum in its head.

Write tools as plain functions in `tools.py`, so `uv run python -c "from tools import ..."` checks
them without a model:

```python
def shipping_cost(weight_kg: float, price_per_kg: float, source: str) -> dict:
    """Cost of shipping one parcel.

    Args:
        weight_kg: The parcel's weight, as a plain number (12.5, not "12.5 kg").
        price_per_kg: Price of one kilogram, as a plain number (1040.0, not "1,040.00").
        source: Where the two values were read: document name and line or clause number.
    """
    if weight_kg <= 0 or price_per_kg <= 0:
        return {"error": "weight_kg and price_per_kg must both be above zero", "source": source}
    return {"cost": round(weight_kg * price_per_kg, 2), "source": source}
```

- Every parameter and the return value need a type annotation. The docstring's first paragraph is
  the description the model sees, and an `Args:` section describes each parameter.
- Take numbers as `float` or `int` and say "plain number" in the docstring. A model copies
  "1,040.00" from a document unless told otherwise.
- Return a `dict` and report a bad or missing input as `{"error": "what is missing"}`. A raised
  exception reaches the model as the exception's type alone, so it cannot tell the person what to
  fix.
- Use `decimal.Decimal` inside the function for money, and round once, at the end.

Hand them to the agent the way its SDK takes tools:

```python
# Pydantic AI and OpenAI Agents: in agent.py, on the SDK's own agent
agent = Agent(config.model, instructions=INSTRUCTIONS, tools=[shipping_cost], defer_model_check=True)
agent = agents.Agent(name="desk", instructions=INSTRUCTIONS, tools=[agents.function_tool(shipping_cost)])

# Claude Agent SDK: in server.py, on the adapter
adapter = ClaudeAgentAdapter(
    model=config.model,
    system_prompt=SYSTEM_PROMPT,
    tools=[rb2.declare_tool(shipping_cost, name="shipping_cost").bind(shipping_cost)],
    builtin_tools=[],
)
```

The chat shows each call as a row the person can open: the tool's name, its arguments and its
result. Nothing is needed for that.

## Documents the person attaches

`app.set_uploads(True)` in `server.py` puts an attach button in the composer. A file rides the
message it was attached to and stays in the conversation's memory, so a document added in a later
message is read together with the earlier ones.

```python
app.set_uploads(
    True,
    max_count=10,
    allowed_mime_types=["text/plain", "text/markdown", "text/csv", "application/pdf", "image/png", "image/jpeg"],
)
```

Keep `allowed_mime_types` to what the model reads as it is: text, PDF, images. Word and Excel files
would be refused by the model in the middle of a turn; refused here, the composer says so first.
Defaults when unset: any type, 10 files, 10 MB each, 25 MB per message.

**Claude Agent SDK**: nothing more to write. The adapter hands text files and PDFs to the model as
documents and images as images.

**Pydantic AI, OpenAI Agents**: `user_input` is the message's text only. The files are parts of the
last message in `agui_history`, and the agent function passes them to the SDK itself. Without this
an attached file is dropped without an error:

```python
import base64

from pydantic_ai import BinaryContent


def attached(agui_history: list) -> list[str | BinaryContent]:
    """The files on this turn's message: text files as text, PDFs and images as binary content."""
    message = agui_history[-1] if agui_history else None
    content = getattr(message, "content", None)
    if getattr(message, "role", None) != "user" or not isinstance(content, list):
        return []
    files: list[str | BinaryContent] = []
    for part in content:
        source = getattr(part, "source", None)
        if getattr(source, "type", None) != "data":
            continue
        data = base64.b64decode(source.value.split(";base64,", 1)[-1])
        mime = source.mime_type or "application/octet-stream"
        name = (getattr(part, "metadata", None) or {}).get("name", "attachment")
        if mime.startswith("text/"):
            files.append(f"[document: {name}]\n{data.decode('utf-8', 'replace')}")
        else:
            files.append(BinaryContent(data=data, media_type=mime))
    return files


# in the agent function:
files = attached(agui_history)
async with agent.run_stream_events(
    [user_input, *files] if files else user_input, message_history=agent_history
) as events:
    async for event in events:
        yield event
```

In the instructions, tell the agent what to do with documents: which ones it expects, to name the
document and the line or clause each value was read from, which document wins when two disagree
(a later signed document that replaces part of an earlier one applies from its effective date), and
to say which document or value is missing instead of guessing.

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
  composer's attach button; see "Documents the person attaches" for how the agent reads them.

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
- Under the launcher: `ragbits up` in the project directory (`ragbits up -d` when you are an agent).
  It runs `uv run server.py`, loads `.env` (the file must exist), proxies the app and prints the chat
  and console URLs. After an edit: `ragbits down`, then `ragbits up -d`. Anything else goes in a checked-in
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
- [ ] Figures come from tools in Python; a Claude adapter passes `builtin_tools`.
- [ ] If people attach documents: `app.set_uploads(...)`, and a Pydantic AI or OpenAI function
      passes the files on.
- [ ] Runs with `uv run server.py` and with `ragbits up`.
