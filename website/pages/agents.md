---
title: Setting up an agent
eyebrow: Guide
lede: Register an agent written with any supported SDK, read who the turn is for, and run it locally or behind the launcher.
---

## Choose how to register an agent

Start with `app = rb2.create_app()`. Choose the call that matches what you already have.

| What you have | How to register it | What you get back |
| --- | --- | --- |
| A function you are writing | `@app.agent(name="helpdesk")` above the function | The original function |
| An existing function | `app.agent(name="helpdesk", handler=handle_turn)` | The app, ready for another call |
| An adapter instance, including Claude or Pi | `app.add_adapter(adapter)` | The app, ready for another call |

**The name identifies the agent across turns.** A function uses its Python name unless you pass `name=`. An adapter uses `adapter.sdk`. The `framework=` argument selects the SDK that translates a function's events. It defaults to `"pydantic_ai"`. Omit optional names to use defaults. Empty strings are invalid.

## The agent function

This complete example uses Pydantic AI's test model, so you can run a turn without an API key. Install `rb2` and `rb2-adapters-pydantic` and save it as `server.py`. Running `uv run server.py` serves the HTTP API, including `POST /agui`. For a project with a web chat, follow [Your first agent](tutorial-first-agent.html).

```python title="server.py"
import rb2
from pydantic_ai import Agent
from rb2.adapters.pydantic import build_input

app = rb2.create_app()
agent = Agent("test")


@app.agent(name="helpdesk")
async def handle_turn(user_input, agui_history, agent_history, user_context, settings):
    prompt = build_input(user_input, user_context)
    async with agent.run_stream_events(prompt, message_history=agent_history) as events:
        async for event in events:
            yield event


if __name__ == "__main__":
    app.run()
```

Ragbits calls the function with five **keyword arguments**. Keep these names even if you only use some of them. The function must return an async iterator. In an `async def`, use `yield` to stream the SDK's events. Returning a final answer with `return` creates a coroutine that registration rejects.

| Argument | What to use it for |
| --- | --- |
| `user_input` | Read the new message text. For attachments, see [Files and events](#files-and-events-from-tools). |
| `agui_history` | Inspect the messages the client sent for display. |
| `agent_history` | Pass the SDK's restored memory into the next run. LangGraph receives a state dictionary. The other function adapters start with an empty list. |
| `user_context` | Read the caller, tenant, conversation and channel from `rb2.UserContext`. |
| `settings` | Read the user's [settings](ext-settings.html) for this turn. |

## Per SDK {#per-sdk}

| Framework id | Distribution | Shape |
| --- | --- | --- |
| `pydantic_ai` | `rb2-adapters-pydantic` | agent function |
| `openai_agents` | `rb2-adapters-openai` | agent function, yield the result last |
| `claude_agent` | `rb2-adapters-claude` | class adapter |
| `ragbits`, `ragbits_chat` | `rb2-adapters-ragbits` | agent function, or a whole `ChatInterface` |
| `langgraph` | `rb2-adapters-langgraph` | agent function, yield the graph's stream |
| `pi` | `rb2-adapters-pi` | class adapter |

Each function adapter exports `AgentHistory` for the third argument. Import it from `rb2.adapters.pydantic` for a list of model messages, `rb2.adapters.openai` for a list of response input items, `rb2.adapters.ragbits` for v1 chat dictionaries or `rb2.adapters.langgraph` for graph state with a `messages` field.

### Pydantic AI

The example above streams every event, including the final `AgentRunResultEvent` that supplies memory and usage. To use a live model, replace `Agent("test")` with your configured agent.

The full agent, with sign-in and the Gmail and Drive connections, is [`examples/pydantic_travel`](https://github.com/deepsense-ai/ragbits/tree/main/examples/pydantic_travel).

### OpenAI Agents SDK

Continuation is input-list replay. Append the new user message, stream, then yield the `RunResultStreaming` handle last so the adapter can read memory and usage off it.

```python
from agents import Runner
from rb2.adapters.openai import build_input as openai_input


@app.agent(name="flight_search", framework="openai_agents")
async def flight_search(user_input, agui_history, agent_history, user_context, settings):
    agent = build_travel_agent()
    content = openai_input(user_input, user_context)
    input_items = [*agent_history, {"role": "user", "content": content}] if content else list(agent_history)
    result = Runner.run_streamed(agent, input_items)
    async for event in result.stream_events():
        yield event
    yield result
```

The same flight-search agent as the Pydantic AI one, tool for tool, is [`examples/openai_travel`](https://github.com/deepsense-ai/ragbits/tree/main/examples/openai_travel).

### Claude Agent SDK

Claude uses a class adapter rather than an agent function. It resumes through its own session store, mirrored into the embedded database. The `claude` CLI must be installed and signed in.

```python
from rb2.adapters.claude import ClaudeAgentAdapter

adapter = ClaudeAgentAdapter(model="claude-haiku-4-5", system_prompt=SYSTEM_PROMPT, builtin_tools=[])
app.add_adapter(adapter)

if __name__ == "__main__":
    app.run()
```

[`examples/claude_travel`](https://github.com/deepsense-ai/ragbits/tree/main/examples/claude_travel) is that agent again, with its connection tools wrapped as an in-process MCP server.

### Ragbits v1 agents

Reuse a v1 `ragbits.agents.Agent` with its tools, prompt and MCP servers. Build it inside the function (a v1 agent writes history onto itself), pass `run_context()`, and terminate by yielding the handle.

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

A whole v1 `ChatInterface` application mounts in one line, with references, live updates, follow-ups and tool confirmation carried over. Add the web channel first, because the interface writes its welcome text onto it:

```python
from rb2.web import WebChannel
from rb2.adapters.ragbits import serve_chat_interface

app = rb2.create_app().add_channel(WebChannel())
serve_chat_interface(app, KnowledgeDesk, name="knowledge_desk")
```

[`examples/ragbits_knowledge_desk`](https://github.com/deepsense-ai/ragbits/tree/main/examples/ragbits_knowledge_desk) is an unmodified v1 application served this way.

### LangGraph

Register a function that streams a compiled graph. `agent_history` is the graph's state, a dictionary with native LangChain messages (`{"messages": []}` on the first turn), and the function yields what `graph.astream` yields with both the `messages` and `values` stream modes. Ragbits stores the completed state and hands it back on the next turn.

```python
from langchain_core.messages import HumanMessage
from rb2.adapters.langgraph import build_context

graph = builder.compile()  # no checkpointer: ragbits owns persistence


@app.agent(name="assistant", framework="langgraph")
async def assistant(user_input, agui_history, agent_history, user_context, settings):
    state = dict(agent_history)
    if user_input:
        prompt = "\n\n".join(filter(None, (build_context(), user_input)))
        state["messages"] = [*state["messages"], HumanMessage(content=prompt)]
    async for event in graph.astream(state, stream_mode=["messages", "values"]):
        yield event
```

`build_context()` renders the turn's context blocks for your prompt, and `build_tools()` renders its capability tools: bind them to your chat model and your `ToolNode`, and build the graph per turn when the tool set changes. Give the state a `messages` field with the `add_messages` reducer, as `MessagesState` has, so messages get stable ids.

Do not attach a checkpointer: its writes would bypass the turn's atomic commit and its cancellation. Interrupt and resume, subgraph stream tuples, custom stream modes and multimodal input are not supported. The [adapter's README](https://github.com/deepsense-ai/ragbits/blob/main/adapters/rb2-adapters-langgraph/README.md) has a complete graph.

### Pi

`PiAgentAdapter` drives the `pi` CLI over RPC, one process per turn, on the user's own Claude or ChatGPT subscription or an API key. Register it with `app.add_adapter(adapter)` and serve with `app.run()`. See [`examples/pi_travel`](https://github.com/deepsense-ai/ragbits/tree/main/examples/pi_travel).

### Combining agents

Call `app.add_adapter(adapter)` alongside decorated functions. For a new conversation with no explicit selection, Ragbits uses the agent named by `AGUI_AGENT` if registered, then falls back to the first registration. Existing conversations stay with their original agent. The adapter's `sdk` field holds the stable agent name used to resume a conversation. Set it explicitly to serve two agents built with the same SDK, for example `ClaudeAgentAdapter(model=model, sdk="support", builtin_tools=[])`. Keep this name and its memory format stable across deployments.

Both forms accept `extensions=` and `rest=` on the default registration. A channel override inherits that roster. For an adapter instance use `app.add_adapter(slack_adapter, channel="slack")` with the same serving name, framework and memory policy.

## Who the turn is for

Identity comes from `user_context`, which the server resolves from the authenticated principal. Never trust a user id from `forwarded_props` or `settings`.

```python
def can_refund(user_context: rb2.UserContext) -> bool:
    return "support:refunds" in user_context.scopes
```

Read `roles` or `scopes` when deciding anything. `groups` carries the identity provider's names, which whoever runs that IdP can change.

## Tools that work on every SDK {#tools-that-work-on-every-sdk}

An extension can give the model tools and context for one turn. Together these form a **capability**. A skills extension, for example, supplies a tool for reading a skill and a menu that tells the model which skills exist.

By default, every installed and enabled extension participates in alphabetical order. To run connections and skills first, replace the decorator in the example above with `@app.agent(name="helpdesk", extensions=["connections", "skills"])`. Both IDs must be available. The `rest=` option controls the remaining extensions.

| `rest` | When the remaining extensions run |
| --- | --- |
| `"after"` (default) | After the listed extensions |
| `"before"` | Before the listed extensions |
| `"skip"` | Excluded from this agent's turn. Their HTTP routes stay available. |

Claude and Pi attach the capability automatically. For Pydantic AI, replace the decorated function in the first example with this version.

```python
from rb2.adapters.pydantic import build_context, build_input, build_tools


@app.agent(name="helpdesk")
async def handle_turn(user_input, agui_history, agent_history, user_context, settings):
    async with agent.run_stream_events(
        build_input(user_input, user_context),
        message_history=agent_history,
        toolsets=build_tools() or None,
        instructions=build_context() or None,
    ) as events:
        async for event in events:
            yield event
```

You can also import `RagbitsTools` from `rb2.adapters.pydantic` and pass `capabilities=[RagbitsTools(context=True)]` when constructing the agent. Choose one approach so the model sees each block once.

### What the helpers return

All six `rb2.adapters.<sdk>` packages export both helpers. With no arguments they use the current turn. Pass the same `capability=` to both to render a specific set, including in an offline test. An explicit `rb2.Capability()` gives you no tools and no context even during a live turn.

- `build_context()` returns text with system blocks first, then turn blocks. Use `build_context("system")` or `build_context("turn")` for one placement. With no blocks it returns `""`.
- `build_tools()` returns the input the SDK expects. Build it for each turn so tools stay scoped to the caller.

| Adapter | Result of `build_tools()` | Where it goes |
| --- | --- | --- |
| Pydantic AI | List of toolsets | `toolsets=` on the run |
| OpenAI Agents and Ragbits v1 | List of tools | `tools=[*your_tools, *build_tools()]` on a per-turn agent |
| LangGraph | List of structured tools | Both `model.bind_tools()` and `ToolNode()` |
| Claude | `(server, allowed_tool_names)`, or `(None, [])` | The adapter configures the MCP server |
| Pi | List of tool manifest entries | The adapter writes the manifest and handles calls |

## Files and events from tools {#files-and-events-from-tools}

```python
import rb2


@agent.tool_plain
def export_itinerary(markdown: str) -> str:
    """Save the itinerary as a file the user can download."""
    rb2.emit_artifact("itinerary.md", markdown.encode(), "text/markdown")
    return "saved"
```

`rb2.current_context()` gives a tool the turn's identity without threading it through arguments. Uploads default to off. Enable them before serving with `app.set_uploads(max_bytes=5_000_000, allowed_mime_types=["image/png"])`. Disabled uploads return `uploads_disabled` before the agent runs, including files on a confirmation resume.

`user_input` stays text. `user_context.attachments` contains the new message’s file parts in order and is empty on a resume. Pydantic AI and OpenAI Agents expose `build_input(user_input, user_context)` for the SDK calls above. Use inline data or URLs for files. Provider-specific file IDs cannot be replayed and return `attachment_invalid`. The OpenAI helper accepts images and documents. Restrict the allowed MIME types to those your model supports.

## One agent, a handler per channel

Register the default handler first. The second handler serves only Slack and shares the agent's framework, roster and conversations. With the example above, add this call before `app.run()` once you have defined `handle_slack` with the same five arguments.

```python
app.agent(name="helpdesk", channel="slack", handler=handle_slack)
```

## Running and deploying

| How | What happens |
| --- | --- |
| `uv run server.py` | `app.run()` serves on `AGUI_PORT` (default 8100). Storage is an embedded file under `.ragbits/`, created on first run. |
| `ragbits up` | The launcher runs the project from its directory, loads `.env`, proxies it, captures logs and serves the console at `/admin/`. See [Run a project](operate.html). |
| `ragbits.toml` | Anything beyond the defaults: another command, a socket, a port, console sign-in. Checked in beside the code. See [Configure a deployment](operate-configure.html). |

<div class="note warn"><span class="glyph">!</span><p><code>RAGBITS_AUTH_DISABLED=1</code> is for local development. With a non-localhost <code>http://</code> base URL it is a boot error. A remotely reachable launcher needs an authenticating edge in front of it. See <a href="operate-access.html">Operator access</a>.</p></div>

<div class="note"><span class="pet" data-pet="head"></span><p>The server cannot check the results of tools an agent function attaches itself for credentials. Tools that extensions provide are still checked. <a href="credential-screening.html">Credential screening</a> lists which tool paths are screened.</p></div>

## Rules that are not style preferences

- Never rebuild `agent_history` from `agui_history`, or the other way round.
- Build per-conversation objects inside the function. A shared mutable agent leaks one user's state into another's.
- Never hand-build AG-UI events in agent code. Yield the SDK's events and let the adapter translate.
- Long-running work must die with the turn. When the user presses stop, detached tasks keep spending tokens nobody sees.

## Where next

- [App hooks](app-hooks.html): your own routes, mounted services, an epilogue after the reply, the project's values in one class.
- [Sub-agents](subagents.html): hand part of a turn to another agent, on the same SDK or a different one.
- [The conversation record](conversation-record.html): what a failed or stopped turn leaves behind, the limits and the error codes.
- [Context limits](context-limits.html): what each SDK does when a conversation outgrows the model's window.
- [Write an adapter](write-an-adapter.html): connect an SDK that is not in the table above.

<div class="next">
  <a href="migration.html"><small>Previous</small>Move from v1 to v2</a>
  <a class="fwd" href="app-hooks.html"><small>Next</small>App hooks →</a>
</div>
