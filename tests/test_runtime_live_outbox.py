"""The turn outbox streams while a tool is still running (ADR 0244).

What agent code emits mid-turn (``rb2.emit_event``, a sub-agent's envelopes) used to reach the
stream only ahead of the adapter's next event, so a tool's whole progress arrived in one burst when
it returned. ``wake_on_push`` now wakes the runtime on every push — from the loop or a worker
thread — and a flusher task streams the outbox while the adapter is busy, under one ``emitting``
lock with the adapter loop so the log and the wire keep one order.

Each test drives a real :class:`AgentRuntime` turn with a stub adapter whose "tool" emits and then
*waits for the consumer to have received what it emitted*. Without the live outbox that wait never
ends, so every such test is bounded by a timeout and fails rather than hangs.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import pytest
from ag_ui.core import (
    BaseEvent,
    CustomEvent,
    RunAgentInput,
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    UserMessage,
)
from rb2.core.adapter import NoMemory, NoMemoryReason, TurnContext
from rb2.core.principal import Principal
from rb2.core.runtime import AgentRuntime
from rb2.core.turn_events import TurnEvents, emit_event, wake_on_push
from rb2.db import Database
from rb2.history.tables import TURNS

TIMEOUT_S = 5.0
OWNER = Principal("owner", "tenant")


# --- wake_on_push on its own ---------------------------------------------------------------------


async def test_wake_on_push_is_set_by_a_push_on_the_loop() -> None:
    outbox = TurnEvents()
    ready = wake_on_push(outbox)
    assert not ready.is_set()

    outbox.push(CustomEvent(name="probe.one", value=1))

    assert ready.is_set()
    assert [item.name for item in outbox.take()] == ["probe.one"]


async def test_wake_on_push_is_set_by_a_push_from_a_worker_thread() -> None:
    outbox = TurnEvents()
    ready = wake_on_push(outbox)

    await asyncio.to_thread(outbox.push, CustomEvent(name="probe.thread", value=1))

    await asyncio.wait_for(ready.wait(), TIMEOUT_S)
    assert [item.name for item in outbox.take()] == ["probe.thread"]


async def test_wake_on_push_starts_set_when_the_outbox_already_holds_something() -> None:
    outbox = TurnEvents()
    outbox.push(CustomEvent(name="probe.early", value=1))

    assert wake_on_push(outbox).is_set()


# --- a served turn --------------------------------------------------------------------------------


Tool = Callable[[], Awaitable[None]]


class ToolCalling:
    """An adapter that starts a run, calls ``tool`` the way an SDK's tool loop would, then answers.

    Records how far its stream got and whether it was torn down, so cancellation can be checked.
    """

    sdk = "tooling"

    def __init__(self, tool: Tool, *, after: list[BaseEvent] | None = None) -> None:
        self.tool = tool
        self.after = after
        self.closed = False

    async def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        ctx.memory_outcome = NoMemory(NoMemoryReason.WITHHELD)
        run = ctx.run_input
        try:
            yield RunStartedEvent(thread_id=run.thread_id, run_id=run.run_id)
            await self.tool()
            for event in self.after if self.after is not None else _answer("done"):
                yield event
            yield RunFinishedEvent(thread_id=run.thread_id, run_id=run.run_id)
        finally:
            self.closed = True


def _answer(text: str, message_id: str = "answer") -> list[BaseEvent]:
    return [
        TextMessageStartEvent(message_id=message_id, role="assistant"),
        TextMessageContentEvent(message_id=message_id, delta=text),
        TextMessageEndEvent(message_id=message_id),
    ]


def _turn(thread: str) -> RunAgentInput:
    return RunAgentInput(
        thread_id=thread,
        run_id=f"run-{thread}",
        messages=[UserMessage(id=f"user-{thread}", content="go")],
        state={},
        tools=[],
        context=[],
        forwarded_props={"agent": "tooling"},
    )


def _label(event: BaseEvent | dict) -> str:
    """``CUSTOM:<name>`` for a custom event, else its type — on a typed event or a stored one."""
    if isinstance(event, dict):
        kind = event["type"]
        return f"CUSTOM:{event['name']}" if kind == "CUSTOM" else kind
    kind = event.type.value
    return f"CUSTOM:{event.name}" if isinstance(event, CustomEvent) else kind


async def _stored(runtime: AgentRuntime, thread: str) -> tuple[list[str], str]:
    """The labels of the turn's stored events and the turn's recorded status."""
    conversation = await runtime.read_conversation(OWNER, thread)
    assert conversation is not None
    [turn] = conversation["turns"]
    with runtime.db.read() as view:
        [status] = [row["status"] for _key, row in view.prefix(TURNS, OWNER.tenant_key, thread)]
    return [_label(event) for event in turn["events"]], status


@pytest.fixture
def db_factory(tmp_path: Path) -> Callable[[], Database]:
    return lambda: Database.open(tmp_path / "turns.redb")


async def test_an_event_emitted_mid_tool_streams_while_the_tool_still_runs(db_factory) -> None:
    received = asyncio.Event()

    async def tool() -> None:
        emit_event("probe.progress", {"step": 1})
        # Returns only once the consumer has the event — i.e. it streamed while this tool ran.
        await asyncio.wait_for(received.wait(), TIMEOUT_S)

    adapter = ToolCalling(tool)
    runtime = AgentRuntime()
    async with runtime.lifespan(db_factory, {"tooling": adapter}):
        wire: list[str] = []
        async for event in await runtime.run_turn(OWNER, _turn("live"), channel="web"):
            wire.append(_label(event))
            if _label(event) == "CUSTOM:probe.progress":
                received.set()
        stored, _ = await _stored(runtime, "live")

    assert wire[:2] == ["RUN_STARTED", "CUSTOM:probe.progress"]
    assert wire[-1] == "RUN_FINISHED"
    # logged where it streamed: after the start, ahead of the answer the tool's return let through
    tail = ["CUSTOM:probe.progress", "TEXT_MESSAGE_START", "TEXT_MESSAGE_CONTENT", "TEXT_MESSAGE_END"]
    assert stored[-5:-1] == tail and stored[-1] == "RUN_FINISHED"


async def test_an_event_emitted_from_a_worker_thread_streams_while_the_tool_still_runs(db_factory) -> None:
    received = threading.Event()

    def sync_tool() -> None:
        # A sync tool body, run off the loop as SDKs run one (contextvars copied by to_thread).
        assert emit_event("probe.thread", {"step": 1}) is True
        assert received.wait(TIMEOUT_S), "the thread's event never reached the consumer while the tool ran"

    async def tool() -> None:
        await asyncio.to_thread(sync_tool)

    runtime = AgentRuntime()
    async with runtime.lifespan(db_factory, {"tooling": ToolCalling(tool)}):
        wire: list[str] = []
        async for event in await runtime.run_turn(OWNER, _turn("threaded"), channel="web"):
            wire.append(_label(event))
            if _label(event) == "CUSTOM:probe.thread":
                received.set()
        stored, _ = await _stored(runtime, "threaded")

    assert wire[:2] == ["RUN_STARTED", "CUSTOM:probe.thread"]
    assert "CUSTOM:probe.thread" in stored
    assert stored.index("CUSTOM:probe.thread") < stored.index("TEXT_MESSAGE_START")


async def test_what_was_emitted_lands_ahead_of_the_adapters_next_event_on_the_wire_and_in_the_log(
    db_factory,
) -> None:
    """No waiting at all: the tool emits a burst and returns at once, so the adapter's next event and
    the flusher race for the stream. Whoever wins, the emitted events come first, in emit order, and
    the log is the wire."""

    def burst(prefix: str) -> None:
        for index in range(20):
            emit_event("probe.burst", {"n": f"{prefix}{index}"})

    async def tool() -> None:
        burst("loop-")
        await asyncio.to_thread(burst, "thread-")

    runtime = AgentRuntime()
    async with runtime.lifespan(db_factory, {"tooling": ToolCalling(tool)}):
        wire: list[BaseEvent] = [event async for event in await runtime.run_turn(OWNER, _turn("burst"), channel="web")]
        conversation = await runtime.read_conversation(OWNER, "burst")

    labels = [_label(event) for event in wire]
    emitted = [event.value["n"] for event in wire if isinstance(event, CustomEvent) and event.name == "probe.burst"]
    assert emitted == [f"loop-{i}" for i in range(20)] + [f"thread-{i}" for i in range(20)]
    assert labels.index("TEXT_MESSAGE_START") > max(
        i for i, label in enumerate(labels) if label == "CUSTOM:probe.burst"
    )
    stored = conversation["turns"][0]["events"]
    stored_bursts = [event["value"]["n"] for event in stored if _label(event) == "CUSTOM:probe.burst"]
    assert stored_bursts == emitted
    # the log keeps the wire's order (the stored log adds only its own user-message record)
    assert [label for label in (_label(e) for e in stored) if label in labels] == [
        label for label in labels if label in {_label(e) for e in stored}
    ]


async def test_progress_streams_step_by_step_not_in_one_burst(db_factory) -> None:
    """Each step waits for the previous one to arrive: three round trips through the live outbox."""
    arrived: list[asyncio.Event] = [asyncio.Event() for _ in range(3)]

    async def tool() -> None:
        for step, event in enumerate(arrived):
            emit_event("probe.step", {"step": step})
            await asyncio.wait_for(event.wait(), TIMEOUT_S)

    runtime = AgentRuntime()
    async with runtime.lifespan(db_factory, {"tooling": ToolCalling(tool)}):
        steps: list[int] = []
        async for event in await runtime.run_turn(OWNER, _turn("steps"), channel="web"):
            if isinstance(event, CustomEvent) and event.name == "probe.step":
                steps.append(event.value["step"])
                arrived[event.value["step"]].set()

    assert steps == [0, 1, 2]


async def test_cancelling_mid_tool_still_tears_the_adapter_down_and_records_the_delivered_prefix(
    db_factory,
) -> None:
    held = asyncio.Event()

    async def tool() -> None:
        emit_event("probe.progress", {"step": 1})
        held.set()
        # A tool that does not return before cancellation ends it — bounded, so a progress event
        # that never streams fails this test instead of hanging it.
        await asyncio.sleep(2 * TIMEOUT_S)

    adapter = ToolCalling(tool)
    runtime = AgentRuntime()
    async with runtime.lifespan(db_factory, {"tooling": adapter}):
        handle = await runtime.run_turn(OWNER, _turn("cancel"), channel="web")
        wire: list[str] = []
        async for event in handle:
            wire.append(_label(event))
            if _label(event) == "CUSTOM:probe.progress":
                await asyncio.wait_for(held.wait(), TIMEOUT_S)
                # the consumer is back for more: the progress event counts as delivered
                handle.cancel()
        stored, status = await _stored(runtime, "cancel")

    assert wire == ["RUN_STARTED", "CUSTOM:probe.progress"]
    assert adapter.closed is True
    assert status == "cancelled"
    assert "CUSTOM:probe.progress" in stored
    assert "RUN_FINISHED" not in stored


async def test_an_event_emitted_after_the_agents_last_event_is_dropped_not_streamed(db_factory) -> None:
    """The flusher stops with the adapter: nothing reaches the stream past the turn's end."""

    class EmitsAfterTheEnd(ToolCalling):
        async def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
            async for event in super().stream(ctx):
                yield event
            emit_event("probe.late", {})

    async def tool() -> None:
        return None

    runtime = AgentRuntime()
    async with runtime.lifespan(db_factory, {"tooling": EmitsAfterTheEnd(tool)}):
        wire = [_label(event) async for event in await runtime.run_turn(OWNER, _turn("late"), channel="web")]
        stored, status = await _stored(runtime, "late")

    assert "CUSTOM:probe.late" not in wire
    assert "CUSTOM:probe.late" not in stored
    assert status == "ok"
