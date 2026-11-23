"""A Claude tool call names the sub-agent run it starts (ADR 0253); a served Claude agent delegates (ADR 0250).

The Claude Code CLI sends every in-process MCP ``tools/call`` with the tool use id in its ``_meta``
(``claudecode/toolUseId``); the SDK's own dispatch drops it. These tests drive the SDK's real
``Query`` control-request path with a fake transport — no CLI, no model — and read the
``ragbits.subagent`` envelopes a sub-run delivers.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from ag_ui.core import BaseEvent, RunAgentInput, UserMessage
from claude_agent_sdk import AssistantMessage, ResultMessage, ToolUseBlock
from claude_agent_sdk._internal.query import Query
from rb2.adapters.claude import ClaudeAgentAdapter, subagent_tool
from rb2.adapters.claude import adapter as adapter_module
from rb2.adapters.claude.connected_tools import SERVER_NAME
from rb2.adapters.claude.tool_calls import TOOL_USE_ID_META, installed, tool_use_id
from rb2.core import subagents as core_subagents
from rb2.core.adapter import TurnContext
from rb2.core.subagents import SubagentOutcome, declare_subagent
from rb2.core.tools import current_tool_call_id


class _FakeDriver:
    """A sub-agent SDK with no model: answers ``seen:<prompt>``. ``gate`` holds runs until both started."""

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
        # Both runs are in flight at once before either finishes: a shared slot would show here.
        await asyncio.wait_for(self.gate.wait(), timeout=5)
        yield SubagentOutcome(output=f"seen:{prompt}", llm_calls=[])


class _Transport:
    """What the SDK writes back to the CLI: the control responses, decoded."""

    def __init__(self) -> None:
        self.written: list[dict[str, Any]] = []

    async def write(self, data: str) -> None:
        self.written.append(json.loads(data))


def _tools_call(request_id: str, server: str, tool: str, arguments: dict[str, Any], tool_use: str | None) -> dict:
    """A ``control_request`` exactly as the CLI sends one (captured from claude 2.1.220)."""
    params: dict[str, Any] = {"name": tool, "arguments": arguments}
    if tool_use is not None:
        params["_meta"] = {TOOL_USE_ID_META: tool_use, "progressToken": 2}
    return {
        "type": "control_request",
        "request_id": request_id,
        "request": {
            "subtype": "mcp_message",
            "server_name": server,
            "message": {"method": "tools/call", "params": params, "jsonrpc": "2.0", "id": 2},
        },
    }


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


def test_the_installed_sdk_dispatch_is_wrapped():
    """Importing the adapter wraps the SDK's in-process MCP dispatch. Fails when an SDK upgrade moves it."""
    assert installed()


def test_tool_use_id_reads_only_a_tools_call_meta():
    message = _tools_call("r", "s", "t", {}, "toolu_1")["request"]["message"]
    assert tool_use_id(message) == "toolu_1"
    assert tool_use_id({**message, "method": "tools/list"}) is None
    assert tool_use_id({"method": "tools/call", "params": {"name": "t"}}) is None
    assert tool_use_id({"method": "tools/call", "params": {"_meta": {TOOL_USE_ID_META: 7}}}) is None
    assert tool_use_id("not a message") is None


async def test_parallel_subagent_calls_each_name_their_own_tool_use(envelopes):
    """Two calls in flight at once, through the SDK's real control-request dispatch: each sub-run names its call."""
    driver = _FakeDriver(parallel=2)
    research = declare_subagent(object(), name="research", description="Research.", driver=driver)
    from claude_agent_sdk import create_sdk_mcp_server

    server = create_sdk_mcp_server("subagents", tools=[subagent_tool(research)])
    transport = _Transport()
    query = Query(transport, is_streaming_mode=True, sdk_mcp_servers={"subagents": server["instance"]})

    await asyncio.gather(
        query._handle_control_request(_tools_call("r1", "subagents", "research", {"task": "a"}, "toolu_A")),
        query._handle_control_request(_tools_call("r2", "subagents", "research", {"task": "b"}, "toolu_B")),
    )

    assert _starts(envelopes) == {"a": "toolu_A", "b": "toolu_B"}
    results = {
        w["response"]["request_id"]: w["response"]["response"]["mcp_response"]["result"]["content"][0]["text"]
        for w in transport.written
    }
    assert results == {"r1": "seen:a", "r2": "seen:b"}
    assert current_tool_call_id() is None  # nothing leaks out of the calls


async def test_a_call_without_the_id_still_runs_and_names_no_call(envelopes):
    """An older CLI that sends no ``_meta``: the sub-run still runs, unlinked, as before."""
    research = declare_subagent(object(), name="research", description="Research.", driver=_FakeDriver())
    from claude_agent_sdk import create_sdk_mcp_server

    server = create_sdk_mcp_server("subagents", tools=[subagent_tool(research)])
    query = Query(_Transport(), is_streaming_mode=True, sdk_mcp_servers={"subagents": server["instance"]})

    await query._handle_control_request(_tools_call("r1", "subagents", "research", {"task": "a"}, None))

    assert _starts(envelopes) == {"a": None}


# --- ADR 0250: a Claude agent served by ClaudeAgentAdapter delegates through its `tools` ---------


def _turn() -> TurnContext:
    return TurnContext(
        tenant_id="t",
        conversation_id="c",
        run_input=RunAgentInput(
            thread_id="c",
            run_id="run-1",
            state=None,
            messages=[UserMessage(id="u1", role="user", content="compare a and b")],
            tools=[],
            context=[],
            forwarded_props=None,
        ),
    )


def _fake_query(seen_options: list[Any]):
    """A ``query()`` standing in for the CLI: the model calls the server's tool twice in one message."""

    async def query(*, prompt: Any, options: Any) -> AsyncIterator[Any]:
        seen_options.append(options)
        yield AssistantMessage(
            content=[
                ToolUseBlock(id="toolu_A", name=f"mcp__{SERVER_NAME}__research", input={"task": "a"}),
                ToolUseBlock(id="toolu_B", name=f"mcp__{SERVER_NAME}__research", input={"task": "b"}),
            ],
            model="claude-x",
        )
        server = options.mcp_servers[SERVER_NAME]["instance"]
        sdk_query = Query(_Transport(), is_streaming_mode=True, sdk_mcp_servers={SERVER_NAME: server})
        await asyncio.gather(
            sdk_query._handle_control_request(_tools_call("r1", SERVER_NAME, "research", {"task": "a"}, "toolu_A")),
            sdk_query._handle_control_request(_tools_call("r2", SERVER_NAME, "research", {"task": "b"}, "toolu_B")),
        )
        yield ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id="sess-1",
            result="done",
        )

    return query


async def test_a_served_claude_agent_delegates_through_its_tools(monkeypatch, envelopes):
    driver = _FakeDriver(parallel=2)
    research = declare_subagent(object(), name="research", description="Research.", driver=driver)
    seen_options: list[Any] = []
    monkeypatch.setattr(adapter_module, "query", _fake_query(seen_options))

    adapter = ClaudeAgentAdapter(model="claude-x", tools=[research.tool_spec()])
    events = [event async for event in adapter.stream(_turn())]

    options = seen_options[0]
    assert SERVER_NAME in options.mcp_servers
    assert options.allowed_tools == []  # no allowlist configured -> none is made up
    assert _starts(envelopes) == {"a": "toolu_A", "b": "toolu_B"}
    tool_starts = [e.tool_call_id for e in events if e.type == "TOOL_CALL_START"]
    assert tool_starts == ["toolu_A", "toolu_B"]  # the very calls the sub-runs name


async def test_an_allowlist_is_extended_with_the_applications_tools(monkeypatch, envelopes):
    research = declare_subagent(object(), name="research", description="Research.", driver=_FakeDriver(parallel=2))
    seen_options: list[Any] = []
    monkeypatch.setattr(adapter_module, "query", _fake_query(seen_options))

    adapter = ClaudeAgentAdapter(model="claude-x", allowed_tools=["WebSearch"], tools=[research.tool_spec()])
    [event async for event in adapter.stream(_turn())]

    assert seen_options[0].allowed_tools == ["WebSearch", f"mcp__{SERVER_NAME}__research"]


async def test_builtin_tools_are_the_sdks_default_until_the_application_names_them(monkeypatch, envelopes):
    research = declare_subagent(object(), name="research", description="Research.", driver=_FakeDriver(parallel=2))
    seen_options: list[Any] = []
    monkeypatch.setattr(adapter_module, "query", _fake_query(seen_options))

    [event async for event in ClaudeAgentAdapter(model="claude-x", tools=[research.tool_spec()]).stream(_turn())]
    served = ClaudeAgentAdapter(model="claude-x", tools=[research.tool_spec()], builtin_tools=[])
    [event async for event in served.stream(_turn())]

    assert seen_options[0].tools is None  # the SDK's default: every built-in tool
    assert seen_options[1].tools == []  # none: no Bash or Read on the server's machine
    assert SERVER_NAME in seen_options[1].mcp_servers  # the application's own tools are still there
    assert seen_options[1].max_buffer_size > 1024 * 1024  # room for an uploaded document
    # The signed-in account's own MCP servers never reach a served agent.
    assert all(options.extra_args == {"strict-mcp-config": None} for options in seen_options)


def test_tools_take_tool_specs_and_refuse_anything_else():
    research = declare_subagent(object(), name="research", description="Research.", driver=_FakeDriver())
    with pytest.raises(TypeError, match=r"\.tool_spec\(\)"):
        ClaudeAgentAdapter(model="claude-x", tools=[research])  # type: ignore[list-item]
    with pytest.raises(ValueError, match="research"):
        ClaudeAgentAdapter(model="claude-x", tools=[research.tool_spec(), research.tool_spec()])
