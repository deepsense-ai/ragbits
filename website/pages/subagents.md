---
title: Sub-agents
eyebrow: Guide
lede: Let one agent hand part of a turn to another, written in the same SDK or a different one. The person watches the delegated run in the chat, and an operator can run it on its own from the console.
---

## What a sub-agent is

A **sub-agent** is an agent you build with its own SDK and declare to the app under a name. The agent that answers the conversation, the **parent**, calls it as a tool and gets its structured output back. Each call is a run of its own, nested in the turn: it streams while it happens, it is stored with the conversation, and its model calls are billed to the turn.

A sub-agent sees nothing of the conversation except the input the parent passes it.

## Declare a sub-agent

Build the agent the way its SDK expects, with the type it answers in, and register it with `app.subagent`:

```python title="agent.py"
import rb2
from pydantic import BaseModel, Field
from pydantic_ai import Agent

app = rb2.create_app()


class Brief(BaseModel):
    question: str = Field(description="The one question to research, phrased so it stands on its own.")
    angle: str = Field(description="What to focus on, such as 'costs' or 'risks'.")


class Findings(BaseModel):
    headline: str
    key_points: list[str]
    sources: list[str]


researcher = app.subagent(
    Agent("openai:gpt-4o-mini", output_type=Findings, tools=[web_search]),
    name="researcher",
    label="Researcher",
    description="Research one question from one angle and return sourced findings.",
    input_type=Brief,
)
```

| Keyword | Meaning |
| --- | --- |
| `name` | Required. The sub-agent's id, its tool name and its path segment in the console, so it must match `[A-Za-z0-9_-]{1,64}`. A second sub-agent of the same name is refused. |
| `description` | Required. What the parent's model reads when it decides to delegate. |
| `label` | The name people see in the chat and the console. |
| `input_type` | A Pydantic model of what it takes. Without one, the input is a single `task` string. |
| `prompt` | A function from the validated input to the prompt the SDK agent runs on. Without one, a driver can take the validated model directly. Text drivers receive the task string or the input as JSON. |
| `framework` | The adapter that runs it. Defaults to the first installed adapter that accepts the agent object. |
| `driver` | Your own runner, for an SDK no adapter covers. See [Another SDK](#another-sdk). |

The output schema comes from the SDK agent's own output type. The input schema is checked at declaration: one that some adapter could not offer a model is refused there, not in the middle of a turn.

`app.subagent` returns a declaration, used in the sections below. `rb2.declare_subagent` takes the same arguments and only declares, for a sub-agent the console should not list.

### What to pass, per SDK

| SDK | The agent object | What it answers |
| --- | --- | --- |
| Pydantic AI | a `pydantic_ai.Agent` | its `output_type` |
| OpenAI Agents SDK | an `agents.Agent` | its `output_type`, or the final message's text when it has none |
| Claude Agent SDK | a `ClaudeSubagent(options, output_type=...)`, or bare `ClaudeAgentOptions` | the `output_type`, or the run's final text |
| Ragbits v1 | a `ragbits.agents.Agent` | its `Prompt` class's output type, or text for a `str` prompt |

For a Ragbits v1 agent with a `Prompt[Question, Findings]` class, set `input_type=Question`. The driver passes the validated model straight to the agent. This preserves Pydantic aliases and runs each validator once, whether the caller supplies a `Question`, a mapping, or tool arguments. Passing new field values alongside a model requests validation of the merged input.

The Claude Agent SDK has no agent object, so `ClaudeSubagent` pairs the options a run is made of with the type it answers in:

```python
from claude_agent_sdk import ClaudeAgentOptions
from rb2.adapters.claude import ClaudeSubagent


class Verdict(BaseModel):
    verdict: str
    problems: list[str]


critic = app.subagent(
    ClaudeSubagent(
        ClaudeAgentOptions(model="claude-haiku-4-5", system_prompt="Critique the draft."),
        output_type=Verdict,
    ),
    name="critic",
    description="Critique a draft answer.",
)
```

- **Claude.** A typed `output_type` becomes the run's `output_format`, and the structured output is validated into it. The run streams token by token and does not read the host machine's Claude settings unless the options set `setting_sources`.
- **Ragbits v1.** An agent with a `Prompt` class takes a model, not text: declare the sub-agent with that model as its `input_type`. Each call runs a copy of the agent that keeps no history, so concurrent calls share no state. A tool confirmation inside the sub-agent fails the run, because nothing can answer it.
- **Pi.** The Pi adapter ships no driver, so a Pi agent cannot be declared as a sub-agent.

## Give it to the parent as a tool

The parent's SDK does not have to match the sub-agent's. The adapter package for the parent's SDK turns a declaration into one of that SDK's tools:

```python title="agent.py"
from rb2.adapters.pydantic import subagent_tool

helpdesk_agent = Agent(
    "openai:gpt-4o-mini",
    instructions="Call `researcher` once per angle, then answer with the sources.",
    tools=[subagent_tool(researcher)],
)
```

| Parent | How it takes a sub-agent |
| --- | --- |
| Pydantic AI | `rb2.adapters.pydantic.subagent_tool(decl)` in the agent's `tools` |
| OpenAI Agents SDK | `rb2.adapters.openai.subagent_tool(decl)` in the agent's `tools` |
| Ragbits v1 | `rb2.adapters.ragbits.subagent_tool(decl)` in the agent's `tools` |
| Claude, served by `ClaudeAgentAdapter` | `decl.tool_spec()` in the adapter's `tools` |
| Claude, with options you build | `rb2.adapters.claude.subagent_tool(decl)` in an in-process MCP server |

A Claude parent served by the adapter takes sub-agents next to the tools extensions hand the turn:

```python title="server.py"
from rb2.adapters.claude import ClaudeAgentAdapter

helpdesk = ClaudeAgentAdapter(
    sdk="helpdesk",
    builtin_tools=[],
    model="claude-haiku-4-5",
    system_prompt="Call `researcher` once per angle, then answer.",
    tools=[researcher.tool_spec()],
)
app.add_adapter(helpdesk)
api = app.fastapi()
```

- If the adapter sets `allowed_tools`, the sub-agents are added to it. Two tools with one name are refused.
- A Claude agent whose options you build yourself, such as a `ClaudeSubagent` that delegates further, puts `subagent_tool(decl)` in `create_sdk_mcp_server("subagents", tools=[...])` and names that server in its `mcp_servers`.
- `decl.tool_spec()` is the SDK-neutral form: a `ToolSpec` with the declared input and output schemas.

When the model calls the tool, the sub-agent runs and the model receives its output as JSON. If the sub-agent fails, the model is told the tool call failed and the turn continues.

## Run one directly

Inside an agent function or a tool, call the declaration and get the typed output back:

```python
findings = await researcher.run(question="Heat pumps in old houses", angle="costs")
```

`run` takes keyword fields, a model instance, a mapping, or a task string for a sub-agent with the default input. Inside a served turn the run streams into the conversation and bills the turn. Outside one it only runs. A failed run raises what the SDK raised.

## What the person sees

Each run streams into the turn while it happens, before the tool call that started it returns.

<div class="cards">
  <div class="card"><span class="id">Tray</span><p>Above the composer, the latest turn's sub-agents with their status: running, done, failed or cancelled. It stays until the next turn replaces it.</p></div>
  <div class="card"><span class="id">Panel</span><p>Opened from the tray or the timeline: the run's input, its own text and tool calls, and its structured output. It fills in live.</p></div>
  <div class="card"><span class="id">Timeline</span><p>A card marks where each sub-agent started.</p></div>
</div>

A sub-agent that calls another sub-agent nests inside it, and the panel steps into the inner run. A run started through `subagent_tool`, or through `tools` on `ClaudeAgentAdapter`, names the tool call that started it, so the chat shows it under that call. In Slack, where progress shows as task cards, the run takes over that call's card with its label and status.

The runs are part of the conversation record. A reload shows the same thing, and so does a read-only view of the conversation.

### A progress card for a fan-out you run yourself

`rb2.SubagentProgress` is the older, hand-driven form: a card of rows that your agent function updates while it runs several SDK agents itself. Each row shows a label, a status, a one-line summary and optional detail. The agents' own text and tool calls are not shown.

```python
progress = rb2.SubagentProgress()
progress.add("flights", "Flights", status="in_progress", summary="searching…")
yield progress.snapshot()  # after adding rows
...
yield progress.mark("flights", "completed", summary="3 options under 400 EUR")
```

Statuses are `pending`, `in_progress`, `completed` and `failed`. With Pydantic AI, also yield each inner run's `AgentRunResultEvent`, so its usage counts toward the turn. Only the Pydantic AI adapter forwards events an agent function yields this way. Prefer a declared sub-agent, which works on every SDK in the table above and records the whole run. [`examples/trip_concierge`](https://github.com/deepsense-ai/ragbits/tree/main/examples/trip_concierge) uses the card.

## What is recorded

- **The run.** Every event of a sub-agent run is stored in the conversation, wrapped in a `ragbits.subagent` custom event that carries the run's id, the sub-agent's name and, at its start, its label, framework and validated input. The run ends with its structured output, or with an error message screened for credentials.
- **The cost.** Every model call a sub-agent makes is billed to the turn that called it, with `purpose="subagent"` and the sub-agent's name as `agent_id`. [Analytics](ext-analytics.html) groups spend by purpose, so delegation is a line of its own.
- **Analytics tables.** `subagents` has one row per distinct sub-agent per turn. `subagent_runs` has one row per run, with its `outcome` (`completed`, `failed` or `cancelled`), `duration_ms` and `depth`, which is 0 for a run the parent started and 1 for one a sub-agent started.

## Cancellation and time limits

- A sub-agent run belongs to the call that started it. When the person stops the turn, the run is torn down with it: the driver closes the SDK's run, which for Claude ends the CLI process behind it. Analytics records such a run as `cancelled`.
- The server sets no time limit of its own on a sub-agent run inside a turn. Bound a run in the SDK agent itself.
- A run started from the console is relayed for at most 15 minutes. Past that the launcher ends the stream, the project cancels the run and the page says why it ended.

## Run it from the console

The console's **Sub-agents** page lists every sub-agent registered with `app.subagent`: its description, framework, and input and output schemas. An operator can run one on its own.

1. Pick a sub-agent and fill its input, as a form drawn from the input schema or as JSON.
2. Run it. The trace fills in while the run streams, and the structured output or the error follows with the duration.
3. *Stop* cancels the run. So does leaving the page or picking another sub-agent.

Listing needs the console permission `admin:subagents:read` and running needs `admin:subagents:run`. Of the built-in roles only Administrator holds them, because a run reaches the same models and tools as a conversation. A console run happens outside any conversation: nothing is billed to a turn, and `rb2.current_context()` returns `None` inside it.

## Another SDK {#another-sdk}

A sub-agent's SDK needs a **driver**, which each adapter package above exports as `subagent_driver`. For an SDK without one, pass your own object as `driver=`. It has four members:

| Member | Contract |
| --- | --- |
| `framework` | The framework id, a string. |
| `accepts(agent)` | Whether `agent` is an agent object of this SDK. |
| `output_type(agent)` | The Python type of the agent's output, for its schema, or `rb2.UNSPECIFIED`. |
| `stream(agent, prompt, *, name)` | An async iterator of the run's AG-UI events, then one `rb2.SubagentOutcome(output=..., llm_calls=[...])`. A failed run raises. Closing the iterator must tear the run down. |

If the SDK can use a Pydantic model directly, implement the optional `rb2.TypedSubagentDriver` method `stream_input(agent, value, *, name)`. Return an async iterator with the same event and outcome contract as `stream`, or return `None` to let core render a prompt and call `stream`. Supplying `prompt=` sends the rendered text directly to `stream`.

The driver does not emit the run's start, finish or error events. The server adds those and drops any the driver yields.

## Limits

- A run gets none of the conversation's history and cannot be resumed. Everything the sub-agent needs goes in its input.
- Sub-agents are declared in code. The console lists and runs them and cannot create or edit one.
- The Pi adapter ships neither a driver nor a `subagent_tool`.

A complete application with a Pydantic AI parent and sub-agents in two SDKs is in [`examples/research_desk`](https://github.com/deepsense-ai/ragbits/tree/main/examples/research_desk).

<div class="next">
  <a href="app-hooks.html"><small>Previous</small>App hooks</a>
  <a class="fwd" href="conversation-record.html"><small>Next</small>The conversation record →</a>
</div>
