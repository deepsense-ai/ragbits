---
title: Setting up an agent
eyebrow: Guide
lede: Register an agent written with any supported SDK, read who the turn is for, and run it locally or behind the launcher.
---

## Choose how to register an agent

If you already have a Pydantic AI agent, register it in one line. Run `uv add rb2 rb2-adapters-pydantic` and save the example as `server.py`. For a local test on the loopback interface, run `RAGBITS_AUTH_DISABLED=1 uv run server.py`. The test model streams replies without an API key. Remove the development identity override before serving other users. See [Your first agent](tutorial-first-agent.html) for a project with a web chat.

```python title="server.py"
import rb2
from pydantic_ai import Agent

agent = Agent("test")
app = rb2.create_app()
app.add_agent(agent, name="helpdesk")

if __name__ == "__main__":
    app.run()
```

The adapter passes each new message and the stored SDK history to the agent. It translates events to AG-UI and records memory and usage. Choose one registration per name.

| What you have | How to register it | What you get back |
| --- | --- | --- |
| An SDK object you can reuse | `app.add_agent(agent, name="helpdesk")` | The app |
| A fresh SDK object per turn | `app.add_agent(factory=build_agent, name="helpdesk")` | The app |
| A function you are writing | `@app.agent` or `@app.agent(name="helpdesk")` | The original function |
| An existing function | `app.add_agent(handler=handle_turn, name="helpdesk")` | The app |
| An adapter instance, including Claude or Pi | `app.add_adapter(adapter)` | The app |

**The name identifies the agent across turns.** Keep it stable, even if you switch between `add_agent` and a custom function. `add_agent` requires `name=` and exactly one of an SDK object, `factory=` or `handler=`. A decorated function uses its Python name unless you pass `name=`. An adapter uses `adapter.sdk`.

**The framework is inferred for a reusable SDK object.** Without `framework=`, `add_agent(agent, ...)` picks the one installed adapter whose `agent_runner` accepts the object, so a Pydantic AI agent, an OpenAI agent and a compiled LangGraph graph need no `framework=`. Ragbits loads only the adapters whose package depends on the object's SDK. If two adapters accept the object, registration fails with `ValueError` and you choose with `framework=`. If none does, Pydantic AI is the default. A factory is never called early to find out, so `factory=` and `@app.agent` default to `framework="pydantic_ai"`. Set `framework=` for [other SDKs](#per-sdk). A channel handler always uses its agent's framework.

### Build a fresh agent per turn {#build-a-fresh-agent-per-turn}

Pass a synchronous function as `factory=`. Ragbits calls it once per turn after resolving the caller's identity and capabilities. The factory can read current configuration, call `rb2.current_context()` or build the caller's tools. It never runs during registration or feature inspection.

The factory takes no arguments, or declares by keyword the turn inputs it uses: `user_context` and `settings`, the same values an [agent function](#the-agent-function) receives. A factory accepting `**kwargs` receives both. Ragbits checks the signature at registration and passes each turn its own values.

```python
from agents import Agent
from rb2.adapters.openai import build_tools


def build_agent():
    return Agent(name="Helpdesk", model="gpt-4o-mini", tools=build_tools())


app.add_agent(factory=build_agent, name="helpdesk", framework="openai_agents")
```

To choose the model from the caller's [settings](ext-settings.html), declare `settings`:

```python
def build_agent(settings):
    return Agent(name="Helpdesk", model=settings.get("model", "gpt-4o-mini"), tools=build_tools())
```

Pass the function itself. Calling `build_agent()` at registration would build one shared object before any caller's tools are available. For asynchronous setup or additional run arguments, use an agent function.

## The agent function {#the-agent-function}

To control the SDK call, replace the `app.add_agent(...)` line in the first example with this function. It shows the default Pydantic AI call explicitly.

```python
from rb2.adapters.pydantic import build_input, deferred_tool_results, stream_run


@app.agent(name="helpdesk")
def handle_turn(user_input, agent_history, user_context):
    prompt = build_input(user_input, user_context)
    results = deferred_tool_results(agent_history)
    if results is not None and not prompt:
        prompt = None  # answering an ask_user form: the answers are the input
    return stream_run(agent.run_stream_events(prompt, message_history=agent_history, deferred_tool_results=results))
```

`deferred_tool_results` passes the user's answers to an `ask_user_tool()` form back to the model. The agent's `output_type` must include `DeferredToolRequests` for that tool. The helper returns `None` unless the previous run ended on a form, so an agent without the tool can leave it out. `app.add_agent` makes the same call for a shared agent and a factory.

**Declare only the inputs you use.** Ragbits passes them by name, in any order. For a text-only agent you can use just `user_input` and `agent_history`. Add `user_context` to handle files or read the caller's identity. A handler with `**kwargs` receives all five inputs. Registration catches misspelled required names and positional-only inputs.

Use a regular `def` to return an async iterator. The SDK package's `stream_run()` forwards the events and the final result so Ragbits can save memory and usage. To await other work or handle individual events, use an `async def` with `yield`, as in the [tools example](#tools-that-work-on-every-sdk). An `async def` that only returns a value produces a coroutine and is rejected.

| Argument | What to use it for |
| --- | --- |
| `user_input` | Read the new message text. For attachments, see [Files and events](#files-and-events-from-tools). |
| `agui_history` | Inspect the messages the client sent for display. |
| `agent_history` | Pass the SDK's restored memory into the next run. LangGraph receives a state dictionary. The other function adapters start with an empty list. |
| `user_context` | Read the caller, tenant, conversation and channel from `rb2.UserContext`. |
| `settings` | Read the user's [settings](ext-settings.html) for this turn as a dictionary, or as a model instance when you annotate it with a pydantic model class. |

## Per SDK {#per-sdk}

| Framework id | Distribution | Shape |
| --- | --- | --- |
| `pydantic_ai` | `rb2-adapters-pydantic` | `Agent`, factory or agent function |
| `openai_agents` | `rb2-adapters-openai` | `Agent`, factory or agent function |
| `claude_agent` | `rb2-adapters-claude` | class adapter |
| `ragbits`, `ragbits_chat` | `rb2-adapters-ragbits` | v1 factory, agent function or a whole `ChatInterface` |
| `langgraph` | `rb2-adapters-langgraph` | compiled graph, factory or agent function |
| `pi` | `rb2-adapters-pi` | class adapter |

Each function adapter exports `AgentHistory` for the `agent_history` parameter. Import it from `rb2.adapters.pydantic` for a list of model messages, `rb2.adapters.openai` for a list of response input items, `rb2.adapters.ragbits` for v1 chat dictionaries or `rb2.adapters.langgraph` for graph state with a `messages` field.

### Pydantic AI

The example above streams every event, including the final `AgentRunResultEvent` that supplies memory and usage. To use a live model, replace `Agent("test")` with your configured agent.

The full agent, with sign-in and the Gmail and Drive connections, is [`examples/pydantic_travel`](https://github.com/deepsense-ai/ragbits/tree/main/examples/pydantic_travel).

### OpenAI Agents SDK

Use `app.add_agent(agent, name="flight_search")` for a reusable OpenAI agent. Ragbits infers `framework="openai_agents"` from the object. For per-user tools, use the [factory above](#build-a-fresh-agent-per-turn).

In a custom handler, pass `agent_history=` to `build_input()` for the complete input list. It copies the prior items and appends the new text and files once. An empty list starts a conversation. A resume with no new content keeps the prior items. Omit `agent_history` when you only want the new user content.

```python
from agents import Runner
from rb2.adapters.openai import build_input, stream_run


@app.agent(framework="openai_agents")
def flight_search(user_input, agent_history, user_context):
    items = build_input(user_input, user_context, agent_history=agent_history)
    return stream_run(Runner.run_streamed(build_travel_agent(), items))
```

If you stream manually, forward each event from `result.stream_events()` and then `yield result`. The final `RunResultStreaming` holds the conversation memory and usage.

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

A v1 `ragbits.agents.Agent` writes history onto itself. Give `add_agent` a factory that creates a fresh agent with a string prompt every turn. Ragbits restores the conversation, passes tool confirmations and collects the completed result.

```python
from ragbits.agents import Agent
from ragbits.core.llms import LiteLLM


def make_agent():
    return Agent(llm=LiteLLM("gpt-4o-mini"), prompt="Answer briefly.")


app.add_agent(factory=make_agent, name="assistant", framework="ragbits")
```

For a structured `Prompt` class, use a custom function to build its input model. See [the v1 adapter](https://github.com/deepsense-ai/ragbits/tree/main/adapters/rb2-adapters-ragbits) for `prepare_agent`, `run_context` and `stream_run`.

A whole v1 `ChatInterface` application mounts in one line, with references, live updates, follow-ups and tool confirmation carried over. Add the web channel first, because the interface writes its welcome text onto it:

```python
from rb2.web import WebChannel
from rb2.adapters.ragbits import serve_chat_interface

app = rb2.create_app().add_channel(WebChannel())
serve_chat_interface(app, KnowledgeDesk, name="knowledge_desk")
```

[`examples/ragbits_knowledge_desk`](https://github.com/deepsense-ai/ragbits/tree/main/examples/ragbits_knowledge_desk) is an unmodified v1 application served this way.

### LangGraph

Register a compiled graph with `app.add_agent(graph, name="assistant")`. Ragbits infers `framework="langgraph"` from the graph. Ragbits appends the new text as a `HumanMessage`, runs both the `messages` and `values` streams and stores the completed state. Compile without a checkpointer and include a `messages` field in the state.

To customize the prompt, return `graph.astream()` from a handler. The `agent_history` parameter receives the graph's state, a dictionary with native LangChain messages (`{"messages": []}` on the first turn).

```python
from langchain_core.messages import HumanMessage
from rb2.adapters.langgraph import build_context

graph = builder.compile()  # no checkpointer: ragbits owns persistence


@app.agent(framework="langgraph")
def assistant(user_input, agent_history):
    state = dict(agent_history)
    if user_input:
        prompt = "\n\n".join(filter(None, (build_context(), user_input)))
        state["messages"] = [*state["messages"], HumanMessage(content=prompt)]
    return graph.astream(state, stream_mode=["messages", "values"])
```

`build_context()` renders the turn's context blocks for your prompt, and `build_tools()` renders its capability tools: bind them to your chat model and your `ToolNode`, and build the graph per turn when the tool set changes. Give the state a `messages` field with the `add_messages` reducer, as `MessagesState` has, so messages get stable ids.

Do not attach a checkpointer: its writes would bypass the turn's atomic commit and its cancellation. Interrupt and resume, subgraph stream tuples, custom stream modes and multimodal input are not supported. The [adapter's README](https://github.com/deepsense-ai/ragbits/blob/main/adapters/rb2-adapters-langgraph/README.md) has a complete graph.

### Pi

`PiAgentAdapter` drives the `pi` CLI over RPC, one process per turn, on the user's own Claude or ChatGPT subscription or an API key. Register it with `app.add_adapter(adapter)` and serve with `app.run()`. See [`examples/pi_travel`](https://github.com/deepsense-ai/ragbits/tree/main/examples/pi_travel).

### Combining agents

Call `app.add_adapter(adapter)` alongside decorated functions. For a new conversation with no explicit selection, Ragbits uses the agent named by `AGUI_AGENT` if registered, then falls back to the first registration. Existing conversations stay with their original agent. The adapter's `sdk` field holds the stable agent name used to resume a conversation. Set it explicitly to serve two agents built with the same SDK, for example `ClaudeAgentAdapter(model=model, sdk="support", builtin_tools=[])`. Keep this name and its memory format stable across deployments.

All forms accept `roster=`, or `extensions=` and `rest=`, on the default registration. A channel override inherits that roster and refuses one of its own. For an adapter instance use `app.add_adapter(slack_adapter, channel="slack")` with the same serving name, framework and memory policy.

## Who the turn is for

Identity comes from `user_context`, which the server resolves from the authenticated principal. Never trust a user id from `forwarded_props` or `settings`.

```python
def can_refund(user_context: rb2.UserContext) -> bool:
    return "support:refunds" in user_context.scopes
```

Read `roles` or `scopes` when deciding anything. `groups` carries the identity provider's names, which whoever runs that IdP can change.

## Tools that work on every SDK {#tools-that-work-on-every-sdk}

An extension can give the model tools and context for one turn. Together these form a **capability**. A skills extension, for example, supplies a tool for reading a skill and a menu that tells the model which skills exist.

By default, every installed and enabled extension participates in alphabetical order. To run connections and skills first, pass `extensions=["connections", "skills"]` to `app.add_agent` or `@app.agent`. Both IDs must be available. The `rest=` option controls the remaining extensions.

| `rest` | When the remaining extensions run |
| --- | --- |
| `"after"` (default) | After the listed extensions |
| `"before"` | Before the listed extensions |
| `"skip"` | Excluded from this agent's turn. Their HTTP routes stay available. |

Or pass the whole roster as one value with `roster=`, accepted by `app.add_agent`, `@app.agent` and `app.add_adapter`. `rb2.Roster.only(...)` is `rest="skip"`, `rb2.Roster.first(...)` is `rest="after"` and `rb2.Roster.last(...)` is `rest="before"`. Passing `roster=` together with `extensions=` or `rest=` raises `TypeError`.

```python
app.add_agent(agent, name="helpdesk", roster=rb2.Roster.only("skills", "memory"))
```

Claude and Pi attach the capability automatically. For Pydantic AI, keep `app.add_agent` and give the agent access to the current turn's tools and context when you construct it.

```python
from rb2.adapters.pydantic import RagbitsTools

agent = Agent("test", capabilities=[RagbitsTools(context=True)])
```

If you want to pass tools and instructions explicitly, use the original `Agent("test")` and replace the registration with this handler. Choose one approach so the model sees each block once.

```python
from rb2.adapters.pydantic import build_context, build_input, build_tools


@app.agent(name="helpdesk")
async def handle_turn(user_input, agent_history, user_context):
    async with agent.run_stream_events(
        build_input(user_input, user_context),
        message_history=agent_history,
        toolsets=build_tools() or None,
        instructions=build_context() or None,
    ) as events:
        async for event in events:
            yield event
```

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

With `app.add_agent`, Pydantic AI and OpenAI Agents forward accepted files to the SDK automatically. In a custom handler, `user_input` stays text. `user_context.attachments` contains the new message’s file parts in order and is empty on a resume. Pydantic AI and OpenAI Agents expose `build_input(user_input, user_context)` for the SDK calls above. Use inline data or URLs for files. Provider-specific file IDs cannot be replayed and return `attachment_invalid`. The OpenAI helper accepts images and documents. Restrict the allowed MIME types to those your model supports. An agent served with `app.add_agent` refuses a file kind its SDK cannot receive before the file is stored: OpenAI Agents and Ragbits v1 take images and documents, LangGraph takes none. The refusal is `attachment_type_not_allowed`. A custom handler accepts every kind.

A tool that looks documents up can name the ones an answer rests on with `rb2.cite_document(document_id, title, metadata=None)`. The tool runs before the model writes its answer, so there is no message id to give yet. The runtime holds each citation and attaches it to the next assistant message the turn starts, where it shows as a label under the answer.

```python
@agent.tool_plain
def search_policies(query: str) -> str:
    """Find the policy that answers the question."""
    rb2.cite_document("refund-policy", "Refund policy", metadata={"page": 3})
    return "Refunds are paid within fourteen days."
```

- Return the text the model should read. The citation is for the person reading the answer; the model never sees it.
- A blank `document_id` or `title`, or `metadata` that JSON cannot represent, raises `ValueError` at the call. Keep the id stable for a document, such as a key from your store, and never use `hash()`, which changes between processes.
- Outside a served turn, in a script or a test, the call logs a warning and returns `False`. The tool runs unchanged.
- If the turn ends without another assistant message, the citation is dropped with a warning. It is never moved to a later answer.
- An adapter that starts several assistant messages in one turn, such as LangGraph with one per node, attaches the citation to whichever message starts next.

[Document sources under an answer](embed.html#document-sources-under-an-answer) covers what `metadata` may hold and how the widget opens a cited document.

## One agent, a handler per channel

Register the default handler first. The second handler serves only Slack and shares the agent's framework, roster and conversations. Use `app.add_agent(slack_agent, name="helpdesk", channel="slack")` to serve another SDK object, or register a custom function that can request a different set of inputs. Add this call before `app.run()` once you have defined `handle_slack`.

```python
app.add_agent(handler=handle_slack, name="helpdesk", channel="slack")
```

`app.agent(name="helpdesk", channel="slack", handler=handle_slack)` registers the same handler.

## Test your agent {#test-your-agent}

`rb2.testing.TestClient` talks to your app in a test. It needs no server, network or sign-in. Each client runs turns as a fixed user. It uses a new embedded database in a temporary directory and deletes it when the `async with` block ends. Turns go through the same runtime as `POST /agui`. They are authorized, recorded, given the agent's memory and stored for replay.

```python title="tests/test_helpdesk.py"
from rb2.testing import TestClient

from server import app


async def test_helpdesk_answers_and_remembers():
    async with TestClient(app) as client:
        reply = (await client.send("Hi!")).raise_for_error()
        assert reply.text

        follow_up = await client.send("And again?", conversation_id=reply.conversation_id)
        assert follow_up.finished

        record = await client.replay(reply.conversation_id)
        assert len(record["turns"]) == 2
```

| Call | What it does |
| --- | --- |
| `await client.send(text, conversation_id=None, agent=None)` | Runs one turn and returns a `Reply`. Without `conversation_id`, it starts a new conversation. |
| `await client.resume(conversation_id=None, approved=True, answers=None)` | Answers the interrupts the last turn stopped on, as the chat UI does. `answers` maps an interrupt id to its payload. |
| `await client.replay(conversation_id)` | Returns the record that `GET /api/conversations/replay` serves, or `None` if this user cannot read it. |
| `await client.conversations()` | Lists this user's conversations, newest first. |
| `await client.erase(conversation_id)` | Erases a conversation as its owner. |

A `Reply` keeps the typed AG-UI `events` in delivery order. `types` lists the event types. `text` joins the assistant messages, and `messages` has one string per message. `error` is the `RUN_ERROR`, if any. `finished` is true once `RUN_FINISHED` arrives without an error. `interrupts` lists the questions the run stopped on, and `custom(name)` returns a custom event's values. A failed or refused turn is returned, not raised. Call `raise_for_error()` to make the test fail on it.

Options are keyword-only:

- `adapters={"helpdesk": stub}` replaces a registration, as `app.fastapi(adapters=...)` does. The stub's `sdk` must match the name. Use it to swap a model for a canned adapter.
- `agent=` chooses the default agent. You can leave it out when the app registers only one.
- `user_id=` and `tenant=` set who the turns run as. A client with another `user_id` sees only its own conversations. No environment variable changes, so clients with different users can run in one process.
- `database=path` keeps the database file instead of a temporary one. A second client opened on the same path continues where the first stopped. It can resume an interrupt that the first client received.
- The client runs only the extensions your app declares with `use`, `configure`, `add_channel` or `set_app_config`, plus installed ones that an agent pins or a feature flag names. Other packages installed in the test environment are left out. Pass `installed=True` to resolve extensions as the server does, or `extensions=` to choose an exact set.

The client never starts channel tasks such as a Slack socket connection, extension or mount lifespans, or [background tasks](app-hooks.html). Test a hook that reads an extension's lifespan state against the HTTP app from `app.fastapi()` instead.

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
- Use a factory or build a fresh agent in your handler when the SDK stores conversation state on the agent. Sharing mutable history can leak data between users.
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
