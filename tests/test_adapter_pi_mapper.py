"""The Pi adapter's pure parts: the RPC-event → AG-UI mapper, the session cut and the tool bridge.

No process here — ``test_adapter_pi.py`` drives the adapter against a fake ``pi``. The events below
are the shapes ``pi --mode rpc`` prints (Pi's ``docs/rpc.md``), as recorded from Pi 0.85.
"""

from __future__ import annotations

import json

from ag_ui.core import EventType
from rb2.adapters.pi.connected_tools import ToolBridge, tool_manifest
from rb2.adapters.pi.mapper import PiAguiMapper
from rb2.adapters.pi.session import interrupted_entries, turn_outcome
from rb2.core.adapter import AdapterCut, MemoryStamp, NoMemory, Rewritten
from rb2.core.tools import ToolSpec

STAMP = MemoryStamp(sdk="pi", version="test")


def _update(kind: str, index: int = 0, **fields) -> dict:
    return {"type": "message_update", "assistantMessageEvent": {"type": kind, "contentIndex": index, **fields}}


def _assistant(content: list, stop: str = "stop", **extra) -> dict:
    return {
        "role": "assistant",
        "content": content,
        "provider": "openai-codex",
        "model": "gpt-5.6-luna",
        "usage": {"input": 10, "output": 5, "cacheRead": 0, "cacheWrite": 0, "cost": {"total": 0.001}},
        "stopReason": stop,
        **extra,
    }


def _feed(mapper: PiAguiMapper, events: list[dict]) -> list:
    out = []
    for event in events:
        out += mapper.map(event)
    return out


def _types(events) -> list[str]:
    return [event.type.value for event in events]


def test_text_and_thinking_stream_token_by_token():
    mapper = PiAguiMapper()
    events = _feed(
        mapper,
        [
            {"type": "message_start", "message": {"role": "user", "content": "hi"}},
            {"type": "message_end", "message": {"role": "user", "content": "hi"}},
            {"type": "message_start", "message": _assistant([], stop="pending")},
            _update("thinking_start", 0),
            _update("thinking_delta", 0, delta="Pondering"),
            _update("thinking_end", 0, content="Pondering"),
            _update("text_start", 1),
            _update("text_delta", 1, delta="Hel"),
            _update("text_delta", 1, delta="lo"),
            _update("text_end", 1, content="Hello"),
            {"type": "message_end", "message": _assistant([{"type": "thinking"}, {"type": "text", "text": "Hello"}])},
            {"type": "agent_settled"},
        ],
    )
    assert _types(events) == [
        "REASONING_START",
        "REASONING_MESSAGE_START",
        "REASONING_MESSAGE_CONTENT",
        "REASONING_MESSAGE_END",
        "REASONING_END",
        "TEXT_MESSAGE_START",
        "TEXT_MESSAGE_CONTENT",
        "TEXT_MESSAGE_CONTENT",
        "TEXT_MESSAGE_END",
    ]
    assert [e.delta for e in events if e.type == EventType.TEXT_MESSAGE_CONTENT] == ["Hel", "lo"]
    # one message, block ids distinct per content index
    text_id = events[5].message_id
    assert text_id != events[0].message_id and text_id.endswith(":1")
    assert mapper.settled and mapper.stop_reason == "stop"
    assert (mapper.last_provider, mapper.last_model) == ("openai-codex", "gpt-5.6-luna")
    assert len(mapper.assistant_messages) == 1


def test_an_empty_thinking_block_never_reaches_the_wire():
    """Reasoning models open a block for encrypted reasoning and stream nothing into it."""
    mapper = PiAguiMapper()
    events = _feed(
        mapper,
        [
            {"type": "message_start", "message": _assistant([], stop="pending")},
            _update("thinking_start", 0),
            _update("thinking_end", 0, content=""),
            _update("text_start", 1),
            _update("text_delta", 1, delta="Hi"),
            _update("text_end", 1, content="Hi"),
            {"type": "message_end", "message": _assistant([{"type": "thinking", "thinking": ""}, {"type": "text"}])},
        ],
    )
    assert _types(events) == ["TEXT_MESSAGE_START", "TEXT_MESSAGE_CONTENT", "TEXT_MESSAGE_END"]


def test_tool_call_streams_arguments_and_result_follows_execution():
    mapper = PiAguiMapper()
    call = {"type": "toolCall", "id": "call_1|fc_2", "name": "weather__forecast", "arguments": {"city": "Warsaw"}}
    events = _feed(
        mapper,
        [
            {"type": "message_start", "message": _assistant([], stop="pending")},
            _update("toolcall_start", 0, id="call_1|fc_2", toolName="weather__forecast"),
            _update("toolcall_delta", 0, delta='{"city":'),
            _update("toolcall_delta", 0, delta='"Warsaw"}'),
            _update("toolcall_end", 0, toolCall=call),
            {"type": "message_end", "message": _assistant([call], stop="toolUse")},
            {"type": "tool_execution_start", "toolCallId": "call_1|fc_2", "toolName": "weather__forecast"},
            {
                "type": "tool_execution_end",
                "toolCallId": "call_1|fc_2",
                "result": {"content": [{"type": "text", "text": "Sunny"}], "details": {}},
                "isError": False,
            },
            # the toolResult message repeats the result and must not emit it twice
            {"type": "message_end", "message": {"role": "toolResult", "toolCallId": "call_1|fc_2", "content": []}},
        ],
    )
    assert _types(events) == [
        "TOOL_CALL_START",
        "TOOL_CALL_ARGS",
        "TOOL_CALL_ARGS",
        "TOOL_CALL_END",
        "TOOL_CALL_RESULT",
    ]
    assert events[0].tool_call_name == "weather__forecast"  # core's qualified name, unprefixed
    assert "".join(e.delta for e in events[1:3]) == '{"city":"Warsaw"}'
    assert events[-1].tool_call_id == "call_1|fc_2" and events[-1].content == "Sunny"
    assert mapper.tool_calls == 1


def test_tool_call_without_streamed_arguments_gets_them_from_the_finished_call():
    mapper = PiAguiMapper()
    call = {"type": "toolCall", "id": "c", "name": "t", "arguments": {"a": 1}}
    events = _feed(
        mapper,
        [
            {"type": "message_start", "message": _assistant([], stop="pending")},
            _update("toolcall_start", 0, id="c", toolName="t"),
            _update("toolcall_end", 0, toolCall=call),
            {"type": "message_end", "message": _assistant([call], stop="toolUse")},
        ],
    )
    assert _types(events) == ["TOOL_CALL_START", "TOOL_CALL_ARGS", "TOOL_CALL_END"]
    assert json.loads(events[1].delta) == {"a": 1}


def test_unstreamed_blocks_are_emitted_whole_from_message_end():
    mapper = PiAguiMapper()
    call = {"type": "toolCall", "id": "c", "name": "noop", "arguments": {}}
    message = _assistant([{"type": "thinking", "thinking": "hmm"}, {"type": "text", "text": "Whole"}, call])
    events = _feed(
        mapper, [{"type": "message_start", "message": _assistant([])}, {"type": "message_end", "message": message}]
    )
    assert _types(events) == [
        "REASONING_START",
        "REASONING_MESSAGE_START",
        "REASONING_MESSAGE_CONTENT",
        "REASONING_MESSAGE_END",
        "REASONING_END",
        "TEXT_MESSAGE_START",
        "TEXT_MESSAGE_CONTENT",
        "TEXT_MESSAGE_END",
        "TOOL_CALL_START",
        "TOOL_CALL_ARGS",
        "TOOL_CALL_END",
    ]


def test_an_aborted_message_closes_its_open_block():
    """Pi sends no text_end for a message cut short — message_end must close it."""
    mapper = PiAguiMapper()
    events = _feed(
        mapper,
        [
            {"type": "message_start", "message": _assistant([], stop="pending")},
            _update("text_start", 0),
            _update("text_delta", 0, delta="Once upon"),
            {"type": "message_end", "message": _assistant([{"type": "text", "text": "Once upon"}], stop="aborted")},
        ],
    )
    assert _types(events) == ["TEXT_MESSAGE_START", "TEXT_MESSAGE_CONTENT", "TEXT_MESSAGE_END"]
    assert mapper.stop_reason == "aborted"


def test_error_and_failed_overflow_compaction_are_recorded():
    mapper = PiAguiMapper()
    _feed(
        mapper,
        [
            {"type": "message_start", "message": _assistant([], stop="pending")},
            {"type": "message_end", "message": _assistant([], stop="error", errorMessage="prompt is too long")},
            {"type": "compaction_end", "reason": "overflow", "result": None, "aborted": False},
        ],
    )
    assert mapper.stop_reason == "error" and mapper.error_message == "prompt is too long"
    assert mapper.overflow_failed


def test_a_successful_compaction_is_billed_not_failed():
    mapper = PiAguiMapper()
    usage = {"input": 900, "output": 50, "cost": {"total": 0.01}}
    mapper.map({"type": "compaction_end", "reason": "threshold", "result": {"summary": "s", "usage": usage}})
    assert not mapper.overflow_failed and mapper.compaction_usage == [usage]


# --- the session cut ----------------------------------------------------------------------------


def _entry(entry_id: str, role: str | None = None, kind: str = "message") -> dict:
    entry = {"type": kind, "id": entry_id, "parentId": None}
    if role:
        entry["message"] = {"role": role, "content": "x"}
    return entry


HEADER = {"type": "session", "version": 3, "id": "s-1", "cwd": "/old"}


def test_turn_outcome_appends_what_pi_added_and_keeps_the_stored_header():
    prior = [HEADER, _entry("a", "user"), _entry("b", "assistant")]
    copy_header = {**HEADER, "cwd": "/new"}  # the working copy's rewritten cwd
    current = [copy_header, *prior[1:], _entry("c", "user"), _entry("d", "assistant")]
    outcome = turn_outcome(prior, current, STAMP)
    assert isinstance(outcome, AdapterCut)
    assert [e["id"] for e in json.loads(outcome.entries[0])] == ["c", "d"]
    full = json.loads(outcome.full)
    assert full[0]["cwd"] == "/old" and [e["id"] for e in full[1:]] == ["a", "b", "c", "d"]


def test_turn_outcome_first_turn_and_rewrite_and_nothing():
    first = [HEADER, _entry("a", "user")]
    assert json.loads(turn_outcome([], first, STAMP).entries[0]) == first
    assert isinstance(turn_outcome([], [], STAMP), NoMemory)
    rewritten = turn_outcome([HEADER, _entry("a", "user")], [HEADER, _entry("z", "user")], STAMP)
    assert isinstance(rewritten, Rewritten)


def test_interrupted_turn_keeps_the_user_message_and_nothing_after_it():
    prior = [HEADER, _entry("a", "user"), _entry("b", "assistant")]
    current = [
        *prior,
        _entry("m", kind="model_change"),
        _entry("c", "user"),
        _entry("d", "assistant"),
        _entry("e", "toolResult"),
    ]
    assert [e["id"] for e in interrupted_entries(prior, current)] == ["s-1", "a", "b", "m", "c"]
    # stopped before Pi recorded the message: nothing to keep
    assert interrupted_entries(prior, prior) == prior
    # a first turn keeps the new header with the message
    assert [e["id"] for e in interrupted_entries([], [HEADER, _entry("c", "user")])] == ["s-1", "c"]


# --- the tool bridge ----------------------------------------------------------------------------


async def _forecast(city: str) -> dict:
    return {"city": city, "sky": "sunny"}


async def _broken(**_: object) -> str:
    raise RuntimeError("https://api.example.com/?key=secret")


SPECS = [
    ToolSpec(
        name="weather__forecast",
        method_name="forecast",
        description="Forecast.",
        parameters={"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
        handler=_forecast,
        raw_handler=_forecast,
    ),
    ToolSpec(
        name="weather__broken",
        method_name="broken",
        description="Fails.",
        parameters={"type": "object", "properties": {}},
        handler=_broken,
        raw_handler=_broken,
    ),
]


def test_manifest_carries_core_names_and_json_schema():
    manifest = tool_manifest(SPECS)
    assert [tool["name"] for tool in manifest] == ["weather__forecast", "weather__broken"]
    assert manifest[0]["parameters"]["required"] == ["city"]


async def test_bridge_runs_the_handler_and_reports_failures_by_type_only():
    bridge = ToolBridge(SPECS)
    ok = await bridge.answer({"name": "weather__forecast", "arguments": {"city": "Oslo"}})
    assert ok == {"text": json.dumps({"city": "Oslo", "sky": "sunny"}), "isError": False}

    failed = await bridge.answer({"name": "weather__broken", "arguments": {}})
    assert failed == {"text": "Tool weather__broken failed: RuntimeError", "isError": True}
    assert "secret" not in failed["text"]

    unknown = await bridge.answer({"name": "nope", "arguments": {}})
    assert unknown["isError"]
    malformed = await bridge.answer({"name": "weather__forecast", "arguments": {"town": "Oslo"}})
    assert malformed == {"text": "Tool weather__forecast failed: TypeError", "isError": True}
