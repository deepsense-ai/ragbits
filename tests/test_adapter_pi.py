"""``PiAgentAdapter`` against a fake ``pi`` — a real subprocess speaking Pi's RPC protocol.

``fixtures/fake_pi.py`` keeps a real session file and plays one scenario per prompt, so these tests
cover the process path end to end — the command line, the working-copy session, the tool bridge
round trip, cancellation, a crash, a refused prompt — without Node, a model or a network. The last
test runs two turns through the served app to show the session resuming from the memory journal.
The live counterpart is ``test_adapter_pi_live.py``.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest
import rb2
from ag_ui.core import EventType, RunAgentInput, UserMessage
from fastapi.testclient import TestClient
from rb2.adapters.pi import PiAgentAdapter, PiProcessError, PiTurnError
from rb2.adapters.pi.connected_tools import EXTENSION_PATH
from rb2.core.adapter import AdapterCut, ContextWindowExceededError, NoMemory, TurnContext
from rb2.core.capability import Capability, ContextBlock
from rb2.core.tool_declaration import declare_tool
from rb2.history.tables import MEMORY_JOURNAL
from rb2.serve.app import build_fastapi_app

FAKE_PI = Path(__file__).parent / "fixtures" / "fake_pi.py"


async def _forecast(city: str) -> str:
    """Weather forecast for a city.

    Args:
        city: City name.
    """
    return f"Sunny in {city}"


FORECAST = declare_tool(_forecast, name="weather__forecast").bind(_forecast)


async def _chart(city: str) -> str:
    """Draw a weather chart for a city.

    Args:
        city: City name.
    """
    rb2.emit_artifact(f"{city}.txt", b"chart", "text/plain")
    return "Chart attached."


CHART = declare_tool(_chart, name="weather__chart").bind(_chart)


def _adapter(tmp_path: Path, scenario: str, **kwargs) -> PiAgentAdapter:
    env = {"FAKE_PI_SCENARIO": scenario, "FAKE_PI_LOG": str(tmp_path / "pi.log"), **kwargs.pop("env", {})}
    return PiAgentAdapter(command=(sys.executable, str(FAKE_PI)), env=env, **kwargs)


def _log(tmp_path: Path) -> list[dict]:
    path = tmp_path / "pi.log"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _starts(tmp_path: Path) -> list[dict]:
    return [record["start"] for record in _log(tmp_path) if "start" in record]


def _ctx(text: str = "hello", memory: bytes | None = None, capabilities: Capability | None = None) -> TurnContext:
    run_input = RunAgentInput(
        thread_id="conv-1",
        run_id="run-1",
        messages=[UserMessage(id="u1", role="user", content=text)],
        tools=[],
        context=[],
        state=None,
        forwarded_props={},
    )
    return TurnContext(
        tenant_id="t", conversation_id="conv-1", run_input=run_input, memory=memory,
        capabilities=capabilities or Capability(),
    )  # fmt: skip


async def _drain(adapter: PiAgentAdapter, ctx: TurnContext) -> list:
    return [event async for event in adapter.stream(ctx)]


def _types(events) -> list[str]:
    return [event.type.value for event in events]


async def test_a_turn_streams_tokens_and_journals_the_session(tmp_path):
    adapter = _adapter(tmp_path, "text", provider="anthropic", model="claude-sonnet-4-5", thinking="low")
    ctx = _ctx()
    events = await _drain(adapter, ctx)

    types = _types(events)
    assert types[0] == "RUN_STARTED" and types[-1] == "RUN_FINISHED"
    assert "REASONING_MESSAGE_CONTENT" in types
    assert [e.delta for e in events if e.type == EventType.TEXT_MESSAGE_CONTENT] == ["Hello", " world"]
    usage = next(e for e in events if e.type == EventType.CUSTOM and e.name == "ragbits.usage")
    assert usage.value["usage"]["fake-model"]["n_requests"] == 1

    # memory: the whole session the fake wrote — header, user message, reply — as one entry
    assert isinstance(ctx.memory_outcome, AdapterCut)
    entries = json.loads(ctx.memory_outcome.entries[0])
    assert [e["type"] for e in entries] == ["session", "message", "message"]
    assert [e["message"]["role"] for e in entries[1:]] == ["user", "assistant"]

    assert (ctx.provider, ctx.model) == ("fake-provider", "fake-model")
    assert ctx.usage["input_tokens"] == 10 and ctx.usage["cached_tokens"] == 2
    assert ctx.usage["session_id"] == entries[0]["id"]
    assert ctx.llm_calls[0]["raw"]["cost"]["total"] == 0.001

    argv = _starts(tmp_path)[0]["argv"]
    assert argv[:2] == ["--mode", "rpc"]
    assert ["--provider", "anthropic"] == argv[argv.index("--provider") : argv.index("--provider") + 2]
    assert argv[argv.index("--model") + 1] == "claude-sonnet-4-5"
    assert argv[argv.index("--thinking") + 1] == "low"
    # isolated from the host's own Pi setup; only the tool bridge is loaded
    for flag in ("--no-extensions", "--no-skills", "--no-prompt-templates", "--no-context-files", "--no-approve"):
        assert flag in argv
    assert argv[argv.index("-e") + 1] == str(EXTENSION_PATH)
    assert "--no-builtin-tools" in argv
    # the user's message went out as Pi's prompt command
    prompt = next(r["command"] for r in _log(tmp_path) if r.get("command", {}).get("type") == "prompt")
    assert prompt["message"] == "hello"


async def test_the_next_turn_resumes_from_stored_memory_in_a_fresh_process(tmp_path):
    adapter = _adapter(tmp_path, "text")
    first = _ctx("first")
    await _drain(adapter, first)
    second = _ctx("second", memory=first.memory_outcome.full)
    await _drain(adapter, second)

    starts = _starts(tmp_path)
    assert [s["session_lines"] for s in starts] == [0, 3]  # the second Pi found turn one's session
    assert starts[0]["cwd"] != starts[1]["cwd"]  # a fresh scratch directory each turn…
    assert starts[1]["session_header"]["cwd"] == starts[1]["cwd"]  # …and the header follows it
    delta = json.loads(second.memory_outcome.entries[0])
    assert [e["message"]["content"][0]["text"] for e in delta if e["message"]["role"] == "user"] == ["second"]
    full = json.loads(second.memory_outcome.full)
    assert full[0] == json.loads(first.memory_outcome.full)[0]  # stored header kept as written


async def test_capability_tools_run_in_ragbits_through_the_bridge(tmp_path):
    capabilities = Capability(
        tools=[FORECAST],
        context=[
            ContextBlock(kind="house.rules", data="Be brief.", render=str, placement="system"),
            ContextBlock(kind="calendar.today", data="Today is Monday.", render=str, placement="turn"),
        ],
    )
    adapter = _adapter(tmp_path, "tool", system_prompt="You are a weather bot.", tools=["read"])
    ctx = _ctx("weather?", capabilities=capabilities)
    events = await _drain(adapter, ctx)

    start = next(e for e in events if e.type == EventType.TOOL_CALL_START)
    assert start.tool_call_name == "weather__forecast"
    args = "".join(e.delta for e in events if e.type == EventType.TOOL_CALL_ARGS)
    assert json.loads(args) == {"city": "Warsaw"}
    result = next(e for e in events if e.type == EventType.TOOL_CALL_RESULT)
    assert result.content == "Sunny in Warsaw"
    assert "".join(e.delta for e in events if e.type == EventType.TEXT_MESSAGE_CONTENT) == "Done: Sunny in Warsaw"
    assert ctx.usage["tool_calls"] == 1 and ctx.usage["num_turns"] == 2

    start_record = _starts(tmp_path)[0]
    assert start_record["tools"][0]["name"] == "weather__forecast"
    assert start_record["tools"][0]["parameters"]["required"] == ["city"]
    argv = start_record["argv"]
    assert argv[argv.index("--tools") + 1] == "read,weather__forecast"  # Pi's allowlist names the bridge too
    assert Path(argv[argv.index("--system-prompt") + 1]).name == "system.md"
    assert Path(argv[argv.index("--append-system-prompt") + 1]).name == "context.md"
    prompt = next(r["command"] for r in _log(tmp_path) if r.get("command", {}).get("type") == "prompt")
    assert prompt["message"] == "Today is Monday.\n\nweather?"  # turn context rides ahead of the text


async def test_a_file_a_tool_emits_reaches_the_wire_before_run_finished(tmp_path):
    events = await _drain(_adapter(tmp_path, "tool"), _ctx(capabilities=Capability(tools=[CHART])))
    artifact = next(e for e in events if e.type == EventType.CUSTOM and e.name == "ragbits.artifact")
    assert artifact.value["name"] == "Warsaw.txt"
    assert _types(events).index("CUSTOM") < _types(events).index("RUN_FINISHED")


async def test_a_failing_tool_is_a_failed_result_not_a_failed_turn(tmp_path):
    # the model calls the tool with an argument it does not take
    adapter = _adapter(tmp_path, "tool", env={"FAKE_PI_TOOL_ARGS": '{"town": "x"}'})
    events = await _drain(adapter, _ctx(capabilities=Capability(tools=[FORECAST])))
    reply = next(r["command"] for r in _log(tmp_path) if r.get("command", {}).get("type") == "extension_ui_response")
    assert json.loads(reply["value"]) == {"text": "Tool weather__forecast failed: ValidationError", "isError": True}
    assert _types(events)[-1] == "RUN_FINISHED"


async def test_a_provider_error_fails_the_turn_and_keeps_pis_record(tmp_path):
    adapter = _adapter(tmp_path, "error")
    ctx = _ctx()
    with pytest.raises(PiTurnError, match="429 rate limited"):
        await _drain(adapter, ctx)
    # Pi recorded the failed message; it leaves it out of the model's context itself
    entries = json.loads(ctx.memory_outcome.entries[0])
    assert entries[-1]["message"]["stopReason"] == "error"
    assert ctx.llm_calls and ctx.llm_calls[0]["output_tokens"] == 3


async def test_a_failed_overflow_compaction_is_a_context_limit(tmp_path):
    with pytest.raises(ContextWindowExceededError):
        await _drain(_adapter(tmp_path, "overflow"), _ctx())


async def test_a_refused_prompt_fails_the_turn(tmp_path):
    with pytest.raises(PiProcessError, match="No model selected"):
        await _drain(_adapter(tmp_path, "refuse"), _ctx())


async def test_a_crash_fails_only_its_turn_with_the_reason(tmp_path):
    adapter = _adapter(tmp_path, "crash")
    with pytest.raises(PiProcessError, match="fell over"):
        await _drain(adapter, _ctx())
    # the next turn simply starts a new process
    adapter.env = {**adapter.env, "FAKE_PI_SCENARIO": "text"}
    events = await _drain(adapter, _ctx())
    assert _types(events)[-1] == "RUN_FINISHED"


async def test_a_missing_cli_names_itself(tmp_path):
    adapter = PiAgentAdapter(command=(str(tmp_path / "no-such-pi"),))
    with pytest.raises(PiProcessError, match="Pi CLI was not found"):
        await _drain(adapter, _ctx())


async def test_cancelling_aborts_pi_and_keeps_only_the_user_message(tmp_path):
    adapter = _adapter(tmp_path, "slow")
    ctx = _ctx("tell me a long story")
    seen = asyncio.Event()

    async def consume():
        deltas = 0
        async for event in adapter.stream(ctx):
            if event.type == EventType.TEXT_MESSAGE_CONTENT:
                deltas += 1
                if deltas == 5:
                    seen.set()

    task = asyncio.create_task(consume())
    await asyncio.wait_for(seen.wait(), timeout=10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    commands = [r["command"]["type"] for r in _log(tmp_path) if "command" in r]
    assert "abort" in commands
    kept = json.loads(ctx.memory_outcome.entries[0])
    assert [e["type"] for e in kept] == ["session", "message"]
    assert kept[-1]["message"]["role"] == "user"  # the reply is never stored (ADR 0013)


async def test_closing_the_stream_early_also_aborts(tmp_path):
    adapter = _adapter(tmp_path, "slow")
    ctx = _ctx()
    stream = adapter.stream(ctx)
    async for event in stream:
        if event.type == EventType.TEXT_MESSAGE_CONTENT:
            break
    await stream.aclose()
    assert "abort" in [r["command"]["type"] for r in _log(tmp_path) if "command" in r]
    assert json.loads(ctx.memory_outcome.entries[0])[-1]["message"]["role"] == "user"


async def test_unexpected_dialogs_are_cancelled_so_pi_never_blocks(tmp_path):
    events = await _drain(_adapter(tmp_path, "dialog"), _ctx())
    assert _types(events)[-1] == "RUN_FINISHED"
    answer = next(r["dialog_answer"] for r in _log(tmp_path) if "dialog_answer" in r)
    assert answer["cancelled"] is True


async def test_concurrent_conversations_run_side_by_side(tmp_path):
    adapter = _adapter(tmp_path, "text")
    contexts = [_ctx(f"msg {i}") for i in range(4)]
    for i, ctx in enumerate(contexts):
        ctx.conversation_id = f"conv-{i}"
    await asyncio.gather(*(_drain(adapter, ctx) for ctx in contexts))
    assert all(isinstance(ctx.memory_outcome, AdapterCut) for ctx in contexts)
    assert len({s["cwd"] for s in _starts(tmp_path)}) == 4


async def test_session_dir_keeps_a_copy_per_conversation_rewritten_from_memory(tmp_path):
    adapter = _adapter(tmp_path, "text", session_dir=tmp_path / "sessions")
    first = _ctx()
    await _drain(adapter, first)
    files = list((tmp_path / "sessions").glob("*.jsonl"))
    assert len(files) == 1 and len(files[0].read_text().splitlines()) == 3

    # The copy is never memory on its own: a fresh conversation (no stored memory) under the same
    # id starts empty even though the file is still there.
    fresh = _ctx()
    await _drain(adapter, fresh)
    assert _starts(tmp_path)[-1]["session_lines"] == 0


async def test_a_run_without_new_input_does_not_start_pi(tmp_path):
    ctx = _ctx("")
    events = await _drain(_adapter(tmp_path, "text"), ctx)
    assert _types(events) == ["RUN_STARTED", "RUN_FINISHED"]
    assert isinstance(ctx.memory_outcome, NoMemory) and _starts(tmp_path) == []


def test_the_served_app_resumes_the_session_from_the_journal(db_conn, tenant, monkeypatch, tmp_path):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    app = build_fastapi_app(adapters={"pi": _adapter(tmp_path, "text")}, db=db_conn)

    def payload(text: str, run_id: str) -> dict:
        return {
            "threadId": "conv-pi",
            "runId": run_id,
            "messages": [{"id": f"u-{run_id}", "role": "user", "content": text}],
            "tools": [],
            "context": [],
            "state": None,
            "forwardedProps": {"agent": "pi"},
        }

    with TestClient(app) as client:
        first = client.post("/agui", json=payload("first", "run-1"))
        assert "Hello" in first.text and "RUN_FINISHED" in first.text
        client.post("/agui", json=payload("second", "run-2"))

    with db_conn.read() as view:
        rows = [row for _, row in view.prefix(MEMORY_JOURNAL, tenant, "conv-pi")]
    assert [row["kind"] for row in rows] == ["entry", "entry"]
    assert {row["sdk"] for row in rows} == {"pi"}
    assert [s["session_lines"] for s in _starts(tmp_path)] == [0, 3]
