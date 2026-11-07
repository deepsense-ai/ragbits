"""A ragbits v1 tool call names itself to the sub-agent it starts (ADR 0253).

v1 hands a call's id only to its PRE_TOOL step (``HookManager.execute_pre_tool``); the adapter
wraps that step and a tool it renders (``to_tool``) runs under the id. These tests run a real v1
``Agent`` — its tool loop, its hook manager, its parallel tool calling — on a scripted model, and
read the ``ragbits.subagent`` envelopes a sub-run delivers.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any

import pytest
from ag_ui.core import BaseEvent
from ragbits.agents import Agent, AgentOptions
from ragbits.agents.hooks import EventType, Hook
from ragbits.core.llms.base import LLM, LLMOptions, ToolCall
from rb2.adapters.ragbits import subagent_tool
from rb2.adapters.ragbits.connections import to_tool
from rb2.adapters.ragbits.tool_calls import installed
from rb2.core import subagents as core_subagents
from rb2.core.subagents import SubagentOutcome, declare_subagent
from rb2.core.tools import ToolSpec, current_tool_call_id

_USAGE = {"usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}}


class _Options(LLMOptions):
    pass


class _ScriptedLLM(LLM[_Options]):
    """One list of v1 chunk dicts per model call; ``{"response": "done"}`` once the script runs out."""

    options_cls = _Options

    def __init__(self, script: list[list[dict]]) -> None:
        super().__init__("fake/model-1")
        self.script = list(script)

    def get_model_id(self) -> str:
        return "fake/model-1"

    def get_estimated_cost(self, prompt_tokens: int, completion_tokens: int) -> float:
        return 0.0

    def count_tokens(self, prompt: Any) -> int:
        return 10

    async def _call(self, prompt, options, tools=None, tool_choice=None) -> list[dict]:  # pragma: no cover
        raise NotImplementedError

    async def _call_streaming(self, prompt, options, tools=None, tool_choice=None) -> AsyncGenerator[dict, None]:
        chunks = self.script.pop(0) if self.script else [{"response": "done"}, _USAGE]

        async def gen() -> AsyncGenerator[dict, None]:
            for chunk in chunks:
                yield chunk

        return gen()


def _calls(*calls: tuple[str, str, dict]) -> list[dict]:
    """One model turn that calls tools: ``(id, name, arguments)`` each."""
    return [
        {
            "tool_calls": [
                {"id": call_id, "type": "function", "name": name, "arguments": json.dumps(arguments)}
                for call_id, name, arguments in calls
            ]
        },
        _USAGE,
    ]


class _FakeDriver:
    """A sub-agent SDK with no model: answers ``seen:<prompt>``. ``gate`` holds runs until ``parallel`` started."""

    framework = "fake"

    def __init__(self, parallel: int = 1) -> None:
        self.parallel = parallel
        self.started = 0
        self.gate = asyncio.Event()

    def accepts(self, agent: Any) -> bool:
        return True

    def output_type(self, agent: Any) -> Any:
        return str

    async def stream(self, agent: Any, prompt: str, *, name: str) -> AsyncIterator[BaseEvent | SubagentOutcome]:
        self.started += 1
        if self.started >= self.parallel:
            self.gate.set()
        await asyncio.wait_for(self.gate.wait(), timeout=5)
        yield SubagentOutcome(output=f"seen:{prompt}", llm_calls=[])


@pytest.fixture
def envelopes():
    """The ``ragbits.subagent`` envelopes sub-runs deliver, instead of a turn's outbox."""
    seen: list[dict[str, Any]] = []
    token = core_subagents._deliver.set(lambda envelope: seen.append(envelope.value))
    try:
        yield seen
    finally:
        core_subagents._deliver.reset(token)


def _starts(envelopes: list[dict[str, Any]]) -> dict[str, str | None]:
    """Each sub-run's input task -> the tool call its start names."""
    return {env["input"]["task"]: env["parentToolCallId"] for env in envelopes if env["event"]["type"] == "RUN_STARTED"}


async def _run(agent: Agent, **options: Any) -> list[Any]:
    return [item async for item in agent.run_streaming("go", options=AgentOptions(**options))]


def test_the_installed_v1_pre_tool_step_is_wrapped():
    """Rendering a v1 tool wraps v1's PRE_TOOL step. Fails when a v1 upgrade moves it."""
    assert installed()


async def test_sequential_calls_each_name_their_own_call(envelopes):
    research = declare_subagent(object(), name="research", description="Research.", driver=_FakeDriver())
    llm = _ScriptedLLM([_calls(("c1", "research", {"task": "a"}), ("c2", "research", {"task": "b"}))])
    agent = Agent(llm=llm, prompt="Delegate.", tools=[subagent_tool(research)])

    await _run(agent)

    assert _starts(envelopes) == {"a": "c1", "b": "c2"}
    assert current_tool_call_id() is None  # nothing leaks into the run's own task


async def test_parallel_calls_each_name_their_own_call(envelopes):
    """v1's ``parallel_tool_calling``: both sub-runs in flight at once, each naming its call."""
    driver = _FakeDriver(parallel=2)
    research = declare_subagent(object(), name="research", description="Research.", driver=driver)
    llm = _ScriptedLLM([_calls(("c1", "research", {"task": "a"}), ("c2", "research", {"task": "b"}))])
    agent = Agent(llm=llm, prompt="Delegate.", tools=[subagent_tool(research)])

    await _run(agent, parallel_tool_calling=True)

    assert driver.started == 2
    assert _starts(envelopes) == {"a": "c1", "b": "c2"}


async def test_the_applications_hooks_still_decide_and_a_denied_call_starts_nothing(envelopes):
    """The agent's own PRE_TOOL hooks still decide; the call they let through names itself."""

    async def deny_a(tool_call: ToolCall) -> ToolCall:
        if tool_call.arguments.get("task") == "a":
            return tool_call.model_copy(update={"decision": "deny", "reason": "not a"})
        return tool_call

    research = declare_subagent(object(), name="research", description="Research.", driver=_FakeDriver())
    llm = _ScriptedLLM([_calls(("c1", "research", {"task": "a"}), ("c2", "research", {"task": "b"}))])
    agent = Agent(
        llm=llm,
        prompt="Delegate.",
        tools=[subagent_tool(research)],
        hooks=[Hook(event_type=EventType.PRE_TOOL, callback=deny_a, tool_names=["research"])],
    )

    await _run(agent)

    assert _starts(envelopes) == {"b": "c2"}


async def test_a_plain_v1_tool_between_does_not_lend_its_id(envelopes):
    """A tool ragbits did not render takes no id; the next ragbits tool still names its own call."""

    def lookup(city: str) -> str:
        """Look a city up.

        Args:
            city: the city
        """
        return city

    research = declare_subagent(object(), name="research", description="Research.", driver=_FakeDriver())
    llm = _ScriptedLLM(
        [_calls(("c1", "lookup", {"city": "x"})), _calls(("c2", "research", {"task": "b"}))],
    )
    agent = Agent(llm=llm, prompt="Delegate.", tools=[lookup, subagent_tool(research)])

    await _run(agent)

    assert _starts(envelopes) == {"b": "c2"}


async def test_every_tool_ragbits_renders_runs_under_its_call():
    """Not only sub-agents: a capability tool's handler reads ``rb2.current_tool_call_id()`` too."""
    seen: list[str | None] = []

    async def handler(**_: Any) -> str:
        seen.append(current_tool_call_id())
        return "ok"

    spec = ToolSpec(
        name="cal__go",
        method_name="go",
        description="Go.",
        parameters={"type": "object", "properties": {}},
        handler=handler,
    )
    llm = _ScriptedLLM([_calls(("c1", "cal__go", {}))])
    agent = Agent(llm=llm, prompt="Go.", tools=[to_tool(spec)])

    await _run(agent)

    assert seen == ["c1"]
