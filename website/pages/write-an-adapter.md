---
title: Write an adapter
eyebrow: Guide
lede: An adapter connects one agent SDK to ragbits v2. Write one when your agents use a framework that the shipped adapters do not cover.
---

## What an adapter is

An adapter runs one turn of one SDK. It translates the SDK's events into AG-UI, the event protocol the chat and the conversation record speak. It hands the SDK the memory stored for the conversation and hands back the memory the turn produced. It reports which model calls the turn made.

An adapter owns no state. It has no tables, no routes and no entry under `features` in `/api/config`. The runtime loads memory before the turn and stores it after; the adapter only fills in fields on the turn context. An adapter package that needs tables or routes also ships an [extension](extension-reference.html) under its own id, as `rb2-adapters-ragbits` does with `ragbits_chat`.

Read [`adapters/rb2-adapters-openai`](https://github.com/deepsense-ai/ragbits/tree/main/adapters/rb2-adapters-openai) beside this page. It separates the main responsibilities into four files, with the adapter in `adapter.py`, the event translation in `mapper.py`, the capability renderers in `connected_tools.py` and a sub-agent driver in `subagents.py`.

## The protocol {#the-protocol}

`AgentAdapter` is a structural protocol: any object with these two members conforms, and nothing is inherited.

```python
from collections.abc import AsyncIterator
from typing import Protocol

from ag_ui.core import BaseEvent
from rb2.adapter import TurnContext


class AgentAdapter(Protocol):
    sdk: str

    def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]: ...
```

- `framework` is an optional identifier for the native memory format. Use the same value for `MemoryStamp.sdk` across all agents and channels served by the framework.
- `sdk` is the name the adapter is served under. A conversation is pinned to it on its first turn, and its usage rows carry it. An adapter built for a registered agent function takes the agent's registered name.
- `stream(ctx)` returns an async iterator of AG-UI events for one turn, from `RUN_STARTED` to `RUN_FINISHED`. Make it an async generator, so the runtime can close it.

### What the turn context gives you

| Field | What it holds |
| --- | --- |
| `run_input` | The AG-UI run request: `thread_id`, `run_id`, the client's replayed `messages`, `forwarded_props`, and `resume` entries when the run answers a confirmation. |
| `tenant_id`, `conversation_id`, `agent_name`, `channel_id` | Where the turn belongs and which channel admitted it. |
| `principal` | The authenticated caller. `user_context_from(ctx)` turns it into the `UserContext` an agent function receives. |
| `memory` | The conversation's stored agent memory as bytes, in the format your adapter wrote. `None` on the first turn. |
| `session_id`, `session_store` | For an SDK that persists its own transcript: the session to resume and the store to mirror it into. |
| `capabilities` | The tools and context blocks extensions hand the model this turn. The only place to read them from. |
| `blob_store` | Where files produced this turn are stored. `drain_artifacts(ctx)` uses it for you. |

### What you fill in

| Field | What to set |
| --- | --- |
| `memory_outcome` | What the turn did with memory, as one of the values in the next table. Left unset, it reads as "nothing ran". |
| `llm_calls` | One dict per model call: `provider`, `model`, `provider_response_id`, `input_tokens` (cache reads excluded), `output_tokens`, `cached_tokens`, and optionally `cache_write_tokens`, `reported_cost_usd` and `raw`. Each call is priced from these when the turn is stored. |
| `usage` | The turn's token totals as a dict. The runtime adds `latency_ms`, and a `status` when the turn was cancelled or failed. |
| `provider`, `model` | The provider and model that served the turn. |

The user's message is not yours to emit. The runtime records it from the run input before the stream starts.

## Memory {#memory}

An adapter declares who persists its SDK's memory with an optional `memory_policy` attribute. The runtime reads it before the turn.

| `MemoryPolicy` | Who persists | What the runtime does |
| --- | --- | --- |
| `JOURNALLED` (the default) | The runtime, in the conversation's memory journal. | Loads the journal into `ctx.memory` and stores the outcome you answer with. Pydantic AI, OpenAI Agents, Ragbits, Pi and LangGraph use this policy. |
| `SELF_MANAGED` | The SDK, through its own session mechanism. | Leaves `ctx.memory` empty and hands you `ctx.session_store`. The Claude adapter works this way. |

| `memory_outcome` | Use it when |
| --- | --- |
| `AppCut(full, stamp)` | You hand back the whole state and let the runtime work out what this turn added. The shape for agent functions, which may have edited the history they were given. |
| `AdapterCut(full, entries, stamp)` | You already cut this turn's additions yourself. `journal_delta(prior, full)` does the cut for list-shaped memory. |
| `Rewritten(full, stamp)` | The history no longer extends what was stored, after a compaction for example. The whole state is stored as a checkpoint. |
| `SelfManaged(session_id)` | The SDK stored its own memory. The runtime records only the session to resume. |
| `NoMemory(reason)` | Nothing was stored: `NOTHING_RAN`, `WITHHELD` (dropped on purpose) or `NOT_HARVESTED` (the agent function never yielded its result, so the turn's memory is lost). |

`stamp` is a `MemoryStamp(sdk, version)` recorded on every stored entry, so a later reader knows which SDK version wrote the bytes. `sdk_version("your-distribution")` reads the installed version.

When you change frameworks, give the new agent a distinct serving name. If the framework differs from the active journal’s stamp, the runtime returns `memory_format_mismatch` before invoking the model. The same applies to switching between journalled memory and a stored SDK session. The version is informational. Older journal entries without a stamp remain readable.

## The entry point {#the-entry-point}

An adapter distribution declares itself under `rb2.adapters`. The entry-point name is the framework id an app registers its agents with. The value is a module, not a function:

```toml title="pyproject.toml"
[project.entry-points."rb2.adapters"]
acme_sdk = "ragbits_adapters_acme"
```

That module exports `build_adapter(registration)`, which takes an `AgentRegistration` (`name`, `framework`, `fn`, `roster`, `channel_handlers`) and returns an adapter. Installing the distribution is what makes the framework servable. When two installed distributions declare the same framework id under different modules, the runtime refuses to pick one and the server does not start.

### How @app.agent reaches your adapter

1. An app registers a function: `@app.agent(name="helpdesk", framework="acme_sdk")`.
2. When the server is built, the runtime loads the module behind the `acme_sdk` entry point and calls `build_adapter(registration)` once for the agent, and once more for each per-channel handler.
3. Each turn, the runtime calls `adapter.stream(ctx)`. Your adapter calls the function with the five arguments every agent function takes, and translates what it yields.

```python title="ragbits_adapters_acme/adapter.py"
from collections.abc import AsyncIterator
from dataclasses import dataclass

from ag_ui.core import BaseEvent, RunFinishedEvent, RunStartedEvent
from rb2.adapter import (
    AgentFunction,
    AgentRegistration,
    AppCut,
    ArtifactSink,
    MemoryStamp,
    NoMemory,
    NoMemoryReason,
    TurnContext,
    drain_artifacts,
    last_user_message,
    reset_artifact_sink,
    sdk_version,
    set_artifact_sink,
    settings_for,
    usage_by_model_from_calls,
    usage_event,
    user_context_from,
)

_STAMP = MemoryStamp(sdk="acme_sdk", version=sdk_version("acme-sdk"))


@dataclass
class AcmeFunctionAdapter:
    fn: AgentFunction
    framework = "acme_sdk"
    sdk: str = "acme_sdk"

    def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        return self._stream(ctx)

    async def _stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        run_input = ctx.run_input
        yield RunStartedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)

        prior = decode(ctx.memory) if ctx.memory else []  # your SDK's memory format
        user = last_user_message(run_input)  # (message_id, text), or None on a resume
        native_events = self.fn(
            user_input=user[1] if user else "",
            agui_history=list(run_input.messages or []),
            agent_history=prior,
            user_context=user_context_from(ctx),
            settings=settings_for(ctx),
        )

        mapper = AcmeMapper()  # your SDK events -> AG-UI events
        result = None
        token = set_artifact_sink(ArtifactSink())
        try:
            async for event in native_events:
                if isinstance(event, AcmeResult):  # the function's last yield
                    result = event
                    continue
                for agui_event in mapper.map(event):
                    yield agui_event

            if result is None:
                ctx.memory_outcome = NoMemory(reason=NoMemoryReason.NOT_HARVESTED)
            else:
                ctx.llm_calls = calls_of(result)
                ctx.usage = totals_of(result)
                ctx.provider, ctx.model = "acme", result.model
                ctx.memory_outcome = AppCut(full=encode(result.history), stamp=_STAMP)
                yield usage_event(usage_by_model_from_calls(ctx.llm_calls))
            async for event in drain_artifacts(ctx):  # files a tool emitted this turn
                yield event
        finally:
            reset_artifact_sink(token)
        yield RunFinishedEvent(thread_id=run_input.thread_id, run_id=run_input.run_id)


def build_adapter(registration: AgentRegistration) -> AcmeFunctionAdapter:
    return AcmeFunctionAdapter(fn=registration.fn, sdk=registration.name)
```

Re-export `build_adapter` from `ragbits_adapters_acme/__init__.py` so the entry point can find it.

`decode`, `encode`, `AcmeMapper`, `AcmeResult`, `calls_of` and `totals_of` stand for the parts that are specific to your SDK. Decide how the function tells you the run is over: the Pydantic AI adapter reads the SDK's own final event, and the OpenAI adapter asks the function to yield its result handle last.

An SDK that runs its own loop, with no agent object for a function to drive, can skip the function form. The Claude and Pi adapters do: their `build_adapter` raises, and an app serves the adapter object with `app.add_adapter(adapter)`. For an explicit `fastapi(adapters=...)` map, each key must equal the adapter’s `sdk` or the server refuses to build. See [Setting up an agent](agents.html).

## Render the capability {#the-capability}

Each turn, extensions hand the model a **capability**: tools, and context blocks such as a skills menu or remembered facts. The runtime merges them in the agent's roster order onto `ctx.capabilities` before it calls `stream`. An adapter renders them in its SDK's own shapes.

- `ctx.capabilities.tools` is a list of `ToolSpec`: `name`, `description`, `parameters` (JSON Schema) and `handler`, an async callable with credentials already bound. The handler is guarded, so a tool that raises returns a short error string instead of failing the turn.
- `ctx.capabilities.render("system")` returns the context blocks for the system prompt as text, and `render("turn")` the blocks that go ahead of this turn's user message. Each returns an empty string when there is nothing to say.
- Keep `spec.name` as the tool's name on the wire. It is already qualified (`connection__method`), and the chat, analytics and channels match on it. If your SDK adds a prefix of its own, strip it before the name reaches a `TOOL_CALL_START` event.

An adapter that owns the run attaches both itself. When an agent function owns the run, the adapter cannot reach into it, so the package exports two functions the agent author calls. They read the same capability through `current_capabilities()`, which is empty outside a served turn:

```python title="ragbits_adapters_acme/connected_tools.py"
from __future__ import annotations

from rb2.adapter import Placement, current_capabilities


def build_tools() -> list[AcmeTool]:
    """This turn's extension tools, as the SDK's native tools (AcmeTool stands for that type)."""
    return [
        AcmeTool(name=spec.name, description=spec.description, schema=spec.parameters, run=spec.handler)
        for spec in current_capabilities().tools
    ]


def build_context(placement: Placement | None = None) -> str:
    """This turn's context blocks as text: "system", "turn", or both with system first."""
    capability = current_capabilities()
    if placement is not None:
        return capability.render(placement)
    return "\n\n".join(text for text in (capability.render("system"), capability.render("turn")) if text)
```

Export them from the package's top level under these two names. The Pydantic AI, OpenAI Agents, LangGraph, Claude and Ragbits packages do, and [Setting up an agent](agents.html) tells agent authors to import them from there.

## Cancellation {#cancellation}

When the person presses stop, or the client goes away before the reply is complete, the runtime cancels the turn and closes your generator. Inside `_stream` that arrives as `asyncio.CancelledError` or `GeneratorExit` at the `yield` you are suspended on.

- Release what the SDK holds in a `finally`: abort the HTTP stream, cancel the SDK's background run, stop a child process. Nothing may keep spending tokens after the stop.
- The record keeps only the events the client actually took, and the runtime stores whatever memory outcome you left. Leave none, or one that does not include the unfinished reply.
- If you catch the cancellation to set a memory outcome, re-raise it. The Ragbits and Pi adapters do this to keep the user's message, without the unfinished reply, so the next turn sees it.
- On a normal turn, set `ctx.memory_outcome` only after the events that memory reflects have been yielded. Memory set earlier would run ahead of the record when a stop lands in between.

[The conversation record](conversation-record.html) describes what a cancelled turn stores.

## What an adapter owes the turn {#what-an-adapter-owes-the-turn}

1. Yield `RUN_STARTED` first and `RUN_FINISHED` last, with the run input's `thread_id` and `run_id`.
2. Emit AG-UI events for everything the person sees: text, reasoning, and each tool call with its result.
3. Take only the turn's new user message from the run input, with `last_user_message`. The rest of `run_input.messages` is the client replaying history that memory already holds. Never rebuild memory from it.
4. Offer the turn's capability to the model, or export `build_tools()` and `build_context()` so the agent function can.
5. Set `memory_outcome`, or declare `SELF_MANAGED`.
6. Fill `llm_calls`, `usage`, `provider` and `model`, and yield `usage_event(...)` so the chat can show per-model usage.
7. Install an `ArtifactSink` for the turn and yield `drain_artifacts(ctx)` before `RUN_FINISHED`, so `rb2.emit_artifact` works in tools.
8. Report a failure by raising. The runtime turns the exception into a `RUN_ERROR` event and records the turn as failed. Raise `ContextWindowExceededError`, with a message written for the person, when the conversation no longer fits the model; see [Context limits and compaction](context-limits.html).
9. Clean up on cancellation.

## The import surface {#the-import-surface}

An adapter imports `rb2.adapter` and nothing else from `rb2`. `rb2.adapter.demo` adds the prompt, weather tool and model names the shipped adapters build their demo agents from.

| For | Names |
| --- | --- |
| The turn | `TurnContext`, `AgentRegistration`, `AgentFunction`, `user_context_from`, `settings_for` |
| Reading the run input | `last_user_message`, `newest_user_messages`, `attachment_parts`, `replayed_attachment_parts`, `reject_attachments`, `resume_approved` |
| Memory | `MemoryPolicy`, `MemoryOutcome`, `AppCut`, `AdapterCut`, `Rewritten`, `SelfManaged`, `NoMemory`, `NoMemoryReason`, `MemoryStamp`, `journal_delta`, `sdk_version` |
| The capability | `Capability`, `Placement`, `current_capabilities`, `ToolSpec`, `ToolDeclaration`, `declare_tool`, `UNSPECIFIED`, `tool_call_scope` |
| Events | `new_id`, `flatten_tool_result`, `usage_event`, `usage_by_model_from_calls`, `context_usage_event`, `compaction_started_event`, `compaction_event`, `SubagentProgress` |
| Usage | `record_llm_calls`, to bill the turn for a model call the run's own result does not report |
| Files | `ArtifactSink`, `set_artifact_sink`, `reset_artifact_sink`, `drain_artifacts`, `emit_artifact`, `BlobStore`, `is_blob_ref`, `parse_data_uri`, `to_data_uri` |
| Failures | `RunFailure`, `ContextWindowExceededError`, `error_summary` |
| Sub-agents | `SubagentDeclaration`, `SubagentOutcome` |

## A shipped adapter to read {#a-shipped-adapter-to-read}

For a compact example, read [`adapters/rb2-adapters-langgraph`](https://github.com/deepsense-ai/ragbits/tree/main/adapters/rb2-adapters-langgraph). Its function adapter translates the graph stream and renders extension tools as LangChain tools. After a successful turn it returns the completed graph state as a `Rewritten` checkpoint. Using it is covered in [Setting up an agent](agents.html).

## Sub-agents {#sub-agents}

To let apps run your SDK's agents as sub-agents, also export a `subagent_driver` from the entry-point module: an object with `framework`, `accepts(agent)`, `output_type(agent)` and `stream(agent, prompt, *, name)`, which yields the run's AG-UI events and then one `SubagentOutcome`. It is optional, and [Sub-agents](subagents.html) covers what it serves.

## Test it {#test-it}

An adapter is testable without a server. Build a `TurnContext` by hand, drain `stream`, and assert on the events and on the fields you filled:

```python title="tests/test_adapter.py"
from ag_ui.core import EventType, RunAgentInput, UserMessage
from rb2.adapter import AgentRegistration, AppCut, TurnContext
from ragbits_adapters_acme import build_adapter


def turn(memory: bytes | None = None) -> TurnContext:
    run_input = RunAgentInput(
        thread_id="t1",
        run_id="r1",
        messages=[UserMessage(id="u1", role="user", content="hi")],
        tools=[],
        context=[],
        state=None,
        forwarded_props=None,
    )
    return TurnContext(tenant_id="t", conversation_id="c1", run_input=run_input, memory=memory)


async def test_a_turn_is_framed_and_stores_memory():
    adapter = build_adapter(AgentRegistration(name="helpdesk", framework="acme_sdk", fn=helpdesk))
    ctx = turn()

    events = [event async for event in adapter.stream(ctx)]

    assert adapter.sdk == "helpdesk"
    assert events[0].type == EventType.RUN_STARTED
    assert events[-1].type == EventType.RUN_FINISHED
    assert isinstance(ctx.memory_outcome, AppCut)
    assert ctx.llm_calls
```

Here `helpdesk` is an agent function written with your SDK, run against a fake or offline model. Add three more cases at least:

- **A second turn.** Feed the first turn's `memory_outcome.full` back as `memory` and check the model sees the earlier exchange exactly once.
- **A stop.** Close the generator part-way with `aclose()` and check the SDK's run is torn down and memory did not advance past what was yielded.
- **Tool names.** Put a `ToolSpec` in the capability and check the tool call event carries `spec.name` unchanged.

Then install the package next to a project, register an agent with your framework id, and run it with `ragbits up`.

<div class="next">
  <a href="themes.html"><small>Previous</small>Themes</a>
  <a class="fwd" href="operate.html"><small>Next</small>Run a project →</a>
</div>
