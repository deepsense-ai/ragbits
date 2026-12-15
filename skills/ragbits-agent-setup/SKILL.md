---
name: ragbits-agent-setup
description: Set up and serve an agent on ragbits v2 (package rb2) — rb2.create_app(), app.add_agent, the @app.agent function contract, the streaming shape for Pydantic AI, OpenAI Agents SDK, LangGraph, Claude Agent SDK, ragbits v1 and pi, the agent's own tools (calculations in code), documents the person attaches, citing the documents an answer used (rb2.cite_document), the agent's extension roster, per-channel handlers, artifacts, and running with uv or the ragbits launcher. Use when writing or changing server.py or agent.py, registering a new agent, giving it a tool or uploaded documents to read, showing which documents an answer drew on, switching SDKs, or when a turn loses memory, repeats history or fails to stream.
---

# Set up an agent

Register each agent under a stable name on one `RagbitsApp`. The SDK adapter translates native
events to AG-UI, stores the SDK's memory and records usage.

## Scaffold or start by hand

```sh
ragbits init --name helpdesk --framework pydantic_ai --dir helpdesk   # or run `ragbits init` for the wizard
cd helpdesk                              # .env is there already: put the model key in it
ragbits up                               # chat at /, console at /admin/
```

### Recipes

Before writing one of these yourself, use its recipe. In a new project, pass the ids to `--recipes a,b`. In an existing
project, or for one marked "page only", read `https://ragbits.dev/recipe-<id>.md`: it has the files, every edit and how to
test it. If the project already has `recipes/<module>.py`, edit that file and do not replace it.

| Recipe | What it gives |
| --- | --- |
| `chat-with-pdfs` | Attach PDFs to a message, then ask about them for the rest of the conversation. |
| `help-centre` | Answer customer questions from your own FAQ, name the entry used, and say when it has no answer. |
| `search-docs` | Answer from a folder of Markdown documents searched by meaning, cite the section used, and refuse when nothing is close enough. |
| `connect-mcp-server` | Let the agent use the tools of a remote MCP server, limited to the ones you allow. |
| `remember-people` | Keep what a person asks the agent to remember, encrypted, and use it in all their later conversations. |
| `track-answer-cost` | See what every answer costs in tokens and dollars, and get a warning when one is too expensive. |
| `evaluate-agent` | Rehearse with simulated users, collect feedback, score real conversations, and see all of it on one page. |
| `private-chats` | Keep people's messages from the console's operators, encrypt them in the database, and mask personal data. |
| `choose-model` (page only) | Let each person pick the model that answers them, from a short list you control. |
| `add-sign-in` (page only) | Make people sign in before they chat, with a password or their Google account, and choose who runs the console. |

### The project

What `ragbits init` leaves, and where a change goes:

| File | Holds |
| --- | --- |
| `agent.py` (Pydantic AI, OpenAI Agents) | the SDK's agent: instructions and tools |
| `server.py` | the app, the web channel, uploads, the registered agent. With the Claude Agent SDK there is no `agent.py`: the system prompt and the tools are on the adapter here |
| `config.py` | every value the project reads (model, welcome text, starter prompts), each with its default |
| `extensions/` | one file per configured extension |
| `recipes/` (only with `--recipes`) | one module per picked recipe: its instructions, tools and data. `recipes/__init__.py` adds them to the agent. Edit the module to change the ability; delete it and its data to remove it |
| `.env` | the model key and per-machine overrides. `ragbits up` refuses to start without the file |

By hand, a project depends on `rb2` plus one adapter distribution
(`rb2-adapters-pydantic`, `rb2-adapters-openai`, `rb2-adapters-claude`,
`rb2-adapters-ragbits`, `rb2-adapters-langgraph`, `rb2-adapters-pi`).

## Register an SDK agent

```python
import rb2
from pydantic_ai import Agent

app = rb2.create_app().add_channel(rb2.WebChannel())
app.add_agent(Agent("test"), name="helpdesk")

if __name__ == "__main__":
    app.run()
```

Choose one default registration for each name. Use `app.add_agent(agent, name=...)` for a
reusable object. Use `app.add_agent(factory=build_agent, name=...)` for an agent built with
the current caller's tools or configuration. Pass a synchronous function that takes no
arguments or declares `user_context` and `settings` by keyword. It runs once per turn after
identity and capabilities have been resolved.

Pydantic AI is the default. Set `framework="openai_agents"` for OpenAI or `framework="langgraph"`
for a compiled graph with a `messages` field and no checkpointer. With `framework="ragbits"`,
pass a factory creating a fresh v1 agent with a string prompt. Use `app.add_adapter` for Claude and Pi.

## The agent function

Use `@app.agent` in place of `add_agent` when you need to customize the SDK call.

```python
from collections.abc import AsyncIterator
from typing import Any

import rb2
from pydantic_ai import Agent
from rb2.adapters.pydantic import AgentHistory, build_input, stream_run
from rb2.web import WebChannel

agent = Agent("openai:gpt-4o-mini", instructions="You are a concise helpdesk assistant.", defer_model_check=True)

app = rb2.create_app()
app.add_channel(WebChannel().set_title("Helpdesk"))  # no channel serves until you add one


@app.agent(name="helpdesk")  # framework defaults to "pydantic_ai"
def helpdesk(
    user_input: str,
    agent_history: AgentHistory,
    user_context: rb2.UserContext,
) -> AsyncIterator[Any]:
    prompt = build_input(user_input, user_context)
    return stream_run(agent.run_stream_events(prompt, message_history=agent_history))


if __name__ == "__main__":
    app.run()
```

`@app.agent` works bare, with keywords (`name=`, `framework=`, `extensions=`, `rest=`, `channel=`),
or without a decorator: `app.agent(name="helpdesk", handler=helpdesk)` returns the app, so it chains.

Declare only the inputs you use. In addition to the three above, request `agui_history` for the
client's messages and `settings` for per-turn preferences. A handler with `**kwargs` receives all
five inputs. A regular `def` returns an async iterator. For custom processing, write an
`async def` that yields the native events and the final result.

## Streaming shape per SDK

**Pydantic AI** (`framework="pydantic_ai"`, the default) — stream the run's events; the final
`AgentRunResultEvent` is where the adapter reads memory and usage. Shown above.

**OpenAI Agents SDK** (`framework="openai_agents"`) — build the full input list and let
`stream_run` include the final result for memory and usage.

```python
from agents import Runner
from rb2.adapters.openai import build_input, build_tools, stream_run


@app.agent(name="travel", framework="openai_agents")
def travel(user_input, agent_history, user_context):
    agent = build_agent(extra_tools=build_tools())
    items = build_input(user_input, user_context, agent_history=agent_history)
    return stream_run(Runner.run_streamed(agent, items))
```

**LangGraph** (`framework="langgraph"`) — return
`graph.astream(state, stream_mode=["messages", "values"])` directly. The history is the
graph's state. Build the new state with the new user message and the stored state.

**Claude Agent SDK** (`claude_agent`) — a class adapter, no agent function. It resumes through its
own session store and attaches capability tools as an in-process MCP server:

```python
from rb2.adapters.claude import ClaudeAgentAdapter

adapter = ClaudeAgentAdapter(
    model="claude-haiku-4-5",
    system_prompt=SYSTEM_PROMPT,
    tools=[],  # the agent's own tools, see "The agent's own tools"
    builtin_tools=[],  # none of Claude Code's Bash, Read, Write, WebFetch
)
app.add_adapter(adapter)
app.run()
```

It answers through Claude Code's sign-in on the machine (`claude` signed in once), or through
`ANTHROPIC_API_KEY` in `.env` when that is set. Always pass `builtin_tools`: left out, the model is
offered every Claude Code tool, shell included, on the machine the server runs on. The other
parameters are `allowed_tools`, `max_turns` (default 8), `permission_mode` and `max_buffer_bytes`.

**ragbits v1 agent** (`framework="ragbits"`) — build the agent **inside** the function (a shared
v1 `Agent` leaks history between conversations). Pass `run_context()` and return `stream_run(...)`.

```python
from ragbits.agents import Agent
from ragbits.core.llms import LiteLLM
from rb2.adapters.ragbits import prepare_agent, run_context, stream_run


@app.agent(name="assistant", framework="ragbits")
def assistant(user_input, agent_history):
    agent = prepare_agent(Agent(llm=LiteLLM("gpt-4o-mini"), prompt=SYSTEM_PROMPT), agent_history)
    return stream_run(agent.run_streaming(user_input, context=run_context()))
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
app.add_adapter(adapter)
app.run()
```

## Rules the adapter cannot enforce

- `agent_history` is the agent's memory and `agui_history` is what the user saw. Never rebuild one
  from the other; pass `agent_history` to the SDK as its message history.
- Read identity from `user_context` (`user_id`, `tenant_id`, `roles`, `scopes`), never from
  `settings` or `forwarded_props`, which the client controls.
- Build per-conversation SDK objects inside the function. Module-level agents are fine only when the
  SDK keeps no per-run state on them (Pydantic AI, OpenAI Agents).
- Never hand-build AG-UI events. For a custom event use `rb2.emit_event`, for a file
  `rb2.emit_artifact`, and for a document an answer used `rb2.cite_document`.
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

**Pydantic AI and OpenAI Agents** forward accepted files automatically with `app.add_agent`.
Custom functions receive text through `user_input` and new files through
`user_context.attachments`. Use the adapter’s `build_input(user_input, user_context)` helper as in
the examples above. It preserves file-only turns and skips replayed files on resume. The OpenAI
helper accepts images and documents. Uploads are off by default and the runtime enforces the
same limits as the composer.

In the instructions, tell the agent what to do with documents: which ones it expects, to name the
document and the line or clause each value was read from, which document wins when two disagree
(a later signed document that replaces part of an earlier one applies from its effective date), and
to say which document or value is missing instead of guessing.

## Citing the documents an answer rests on

A tool that looks documents up can show the person which ones the answer used. It calls
`rb2.cite_document(document_id, title, metadata=None)`, and each cited document appears as a label
under the answer, live and when the conversation is opened again:

```python
import rb2

GUIDES = {"tokyo": {"title": "Tokyo city guide", "text": "Suica card for transit; JR Pass only with Shinkansen trips."}}


def travel_guide(city: str) -> str:
    """The travel-guide entry for a city.

    Args:
        city: The city to look up, e.g. "Tokyo".
    """
    key = city.strip().lower()
    entry = GUIDES.get(key)
    if entry is None:
        return f"No guide entry for {city}."
    rb2.cite_document(f"guide:{key}", entry["title"], metadata={"city": key})
    return entry["text"]
```

Hand it to the agent like any other tool (see "The agent's own tools").

- The tool runs before the model writes its answer, so no message id exists yet. The runtime holds
  the citation and attaches it to the next assistant message the turn starts. Never yield
  `rb2.document_source_event` from a tool with an id you made up.
- Return the text the model should read. The model never sees the citation.
- Cite only what the lookup found. A citation on an empty lookup puts a source under an answer it
  did not support.
- `document_id` is a non-empty string that stays the same for a document across turns and restarts,
  such as the key in your store. `hash()` returns an int and changes from one process to the next.
- `metadata` holds public locators only, such as a page or a revision. It is stored in the
  conversation and grants no access, so never put credentials or the document's text in it.
- A blank id or title, or `metadata` JSON cannot represent (a non-string key, NaN, a cycle), raises
  `ValueError`. The model gets `Tool travel_guide failed: ValueError`, nothing is cited and the
  answer still arrives, so look for that line in the server log when a label is missing.
- Outside a served turn, as in `uv run python -c "from tools import travel_guide; print(travel_guide('Tokyo'))"`,
  it logs a warning and returns `False`. The tool returns the same text either way.
- If the turn ends without another assistant message, the citation is dropped with a warning. It is
  never moved to a later answer. With LangGraph, which starts an assistant message per node, it lands
  on whichever node writes next.
- To open a cited document from its label, the host passes `renderDocumentSource` to the chat
  widget; the website's "Embed the chat" page shows how.

## Tools, files and context

- What extensions give the model (connection tools, the skills menu, remembered facts) arrives
  through the turn's capability: tools plus context blocks. The Claude and Pi adapters attach both
  themselves. For a shared Pydantic AI agent, add `capabilities=[RagbitsTools(context=True)]`
  from `rb2.adapters.pydantic`. A factory or custom function can instead call the adapter's
  `build_tools()` and `build_context()` during the turn, for example
  `agent.run_stream_events(..., toolsets=build_tools() or None, instructions=build_context() or None)`.
  Without `build_context()` a tool such as `skills__read_skill` is offered but its menu is not, and
  memory's entries never reach the model.
- `rb2.emit_artifact(name, data, mime_type)` from inside a tool hands a file to the user; outside
  a served turn it logs and does nothing.
- `rb2.cite_document(document_id, title, metadata=None)` from inside a tool shows a document as a
  source under the answer; see "Citing the documents an answer rests on".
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
- Storage is created on first run under `.ragbits/`.
- `RAGBITS_AUTH_DISABLED=1` is for local development only; with a public `BASE_URL` it is a boot error.
- The model is configuration: read it from the environment (`PYDANTIC_AI_MODEL`,
  `OPENAI_AGENTS_MODEL`, `CLAUDE_AGENT_MODEL`). Pydantic AI's `test` model runs a turn with no key.

## Checklist

- [ ] One `rb2.create_app()`; agent registered with a stable `name` (conversations are pinned to it).
- [ ] `framework=` matches the installed adapter. Custom OpenAI and v1 functions use `stream_run` or yield the handle last.
- [ ] `agent_history` passed as SDK memory; nothing reconstructed from `agui_history`.
- [ ] Identity read from `user_context`.
- [ ] A channel added (`app.add_channel(WebChannel()...)`) if people should chat in a browser.
- [ ] Features configured in one `app.configure([...])`.
- [ ] Figures come from tools in Python; a Claude adapter passes `builtin_tools`.
- [ ] If people attach documents, enable `app.set_uploads(...)` and use `add_agent` or forward files in your handler.
- [ ] If a tool looks documents up: it cites what it found with `rb2.cite_document`, under a stable
      string id.
- [ ] Runs with `uv run server.py` and with `ragbits up`.
