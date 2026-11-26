"""record_llm_calls bills a model call to the turn that caused it, in every phase of the turn."""

from __future__ import annotations

import asyncio
import logging

import pytest
from ag_ui.core import RunAgentInput, RunFinishedEvent, RunStartedEvent, TextMessageContentEvent, UserMessage
from rb2.core.extension import Extension, Turn
from rb2.core.hooks import TurnHooks
from rb2.core.persistence import TurnRecord
from rb2.core.principal import Principal
from rb2.core.runtime import _STREAM_QUEUE_MAXSIZE, AgentRuntime
from rb2.core.store import AguiStore
from rb2.core.usage import bind_llm_call_sink, record_llm_calls, reset_llm_call_sink
from rb2.history.retention import erase_conversation

CONVERSATION = "conversation"


def test_record_without_a_bound_turn_is_a_no_op() -> None:
    record_llm_calls([{"model": "m"}])


def test_record_routes_rows_to_the_bound_sink() -> None:
    seen: list[dict] = []
    token = bind_llm_call_sink(seen.extend)
    try:
        record_llm_calls([{"model": "m", "purpose": "title"}])
    finally:
        reset_llm_call_sink(token)
    assert seen == [{"model": "m", "purpose": "title"}]


def test_a_failing_sink_does_not_raise(caplog: pytest.LogCaptureFixture) -> None:
    def broken(rows: list[dict]) -> None:
        raise RuntimeError("store down")

    token = bind_llm_call_sink(broken)
    try:
        record_llm_calls([{"model": "m"}])
    finally:
        reset_llm_call_sink(token)
    assert [(record.name, record.levelno) for record in caplog.records] == [("rb2.core.usage", logging.ERROR)]


class RecordingAdapter:
    """Reports one orchestrator row at finalize; optionally records a ``title`` row mid-stream (inline
    and again from a task it spawns), or stalls after the first event so the turn can be cancelled."""

    sdk = "stub"

    def __init__(self, *, title: bool = False, stall: bool = False) -> None:
        self.title = title
        self.stall = stall

    async def stream(self, ctx):
        if self.title:
            record_llm_calls([{"model": "m", "purpose": "title"}])
        yield RunStartedEvent(thread_id=ctx.conversation_id, run_id=ctx.run_input.run_id)
        if self.stall:
            await asyncio.Event().wait()
        if self.title:

            async def background_title() -> None:
                record_llm_calls([{"model": "m", "purpose": "title"}])

            await asyncio.create_task(background_title())
        yield TextMessageContentEvent(message_id="reply", delta="hi")
        ctx.llm_calls = ctx.llm_calls + [{"model": "m"}]
        yield RunFinishedEvent(thread_id=ctx.conversation_id, run_id=ctx.run_input.run_id)


class RedactionPolicy:
    async def prepare(self, record: TurnRecord) -> TurnRecord:
        record_llm_calls([{"model": "m", "purpose": "redaction"}])
        return record


class RecordingHooks(TurnHooks):
    def __init__(self, db, *, erase: bool = False) -> None:
        self.db = db
        self.erase = erase

    async def after_commit(self, ctx, turn_index, emit) -> None:
        if self.erase:
            erase_conversation(self.db, ctx.tenant_id, ctx.conversation_id)
        record_llm_calls([{"model": "m", "purpose": "memory"}])


def _runtime(db, adapter, *, policy=None, hooks: TurnHooks | None = None) -> AgentRuntime:
    extensions = {"probe": Extension(id="probe", turn=Turn(hooks=hooks))} if hooks is not None else {}
    return AgentRuntime(db, adapters={"stub": adapter}, persistence_policy=policy, extensions=extensions)


async def _run_turn(runtime: AgentRuntime, tenant: str, *, cancel_after_first_event: bool = False) -> None:
    handle = await runtime.run_turn(
        Principal(user_id="alice", tenant_key=tenant),
        RunAgentInput(
            thread_id=CONVERSATION,
            run_id="run",
            messages=[UserMessage(id="user", content="hello")],
            state={},
            tools=[],
            context=[],
            forwarded_props={},
        ),
        channel="test",
    )

    async def consume() -> None:
        async for _event in handle:
            if cancel_after_first_event:
                handle.cancel()

    await asyncio.wait_for(consume(), 5)
    while not handle.done:
        await asyncio.sleep(0.01)


def _purposes(db, tenant: str) -> list[str | None]:
    return [row["purpose"] for row in AguiStore(db).llm_calls(tenant, CONVERSATION)]


async def test_calls_recorded_during_the_stream_land_on_the_turn(db_conn, tenant: str) -> None:
    await _run_turn(_runtime(db_conn, RecordingAdapter(title=True)), tenant)
    assert _purposes(db_conn, tenant) == [None, "title", "title"]


async def test_calls_recorded_by_the_persistence_policy_land_on_the_turn(db_conn, tenant: str) -> None:
    await _run_turn(_runtime(db_conn, RecordingAdapter(), policy=RedactionPolicy()), tenant)
    assert _purposes(db_conn, tenant) == [None, "redaction"]


async def test_calls_recorded_before_the_stream_land_on_the_turn(db_conn, tenant: str) -> None:
    class BeforeHooks(TurnHooks):
        async def before_turn(self, ctx, db) -> None:
            record_llm_calls([{"model": "m", "purpose": "classify"}])

    await _run_turn(_runtime(db_conn, RecordingAdapter(), hooks=BeforeHooks()), tenant)
    assert _purposes(db_conn, tenant) == [None, "classify"]


async def test_calls_recorded_after_commit_append_to_the_committed_turn(db_conn, tenant: str) -> None:
    runtime = _runtime(db_conn, RecordingAdapter(), hooks=RecordingHooks(db_conn))
    await _run_turn(runtime, tenant)
    await runtime.drain()
    rows = AguiStore(db_conn).llm_calls(tenant, CONVERSATION)
    assert [(row["turn_index"], row["call_index"], row["purpose"]) for row in rows] == [(0, 0, None), (0, 1, "memory")]


async def test_after_commit_record_on_an_erased_conversation_is_dropped(
    db_conn, tenant: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    runtime = _runtime(db_conn, RecordingAdapter(), hooks=RecordingHooks(db_conn, erase=True))
    await _run_turn(runtime, tenant)
    await runtime.drain()
    assert AguiStore(db_conn).llm_calls(tenant, CONVERSATION) == []
    dropped = [record for record in caplog.records if record.name == "serve" and record.levelno == logging.INFO]
    assert len(dropped) == 1
    assert dropped[0].exc_info is None
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


async def test_a_task_detached_after_commit_bills_the_turn_after_its_claim_is_released(db_conn, tenant: str) -> None:
    release = asyncio.Event()
    detached: list[asyncio.Task] = []

    class DetachingHooks(TurnHooks):
        async def after_commit(self, ctx, turn_index, emit) -> None:
            async def late() -> None:
                await release.wait()
                record_llm_calls([{"model": "m", "purpose": "topic"}])

            detached.append(asyncio.create_task(late()))

    runtime = _runtime(db_conn, RecordingAdapter(), hooks=DetachingHooks())
    await _run_turn(runtime, tenant)
    release.set()
    await asyncio.wait_for(detached[0], 5)
    await runtime.drain()
    assert _purposes(db_conn, tenant) == [None, "topic"]


async def test_cancelled_turn_keeps_stream_calls_and_records_nothing_late(db_conn, tenant: str) -> None:
    runtime = _runtime(db_conn, RecordingAdapter(title=True, stall=True), hooks=RecordingHooks(db_conn))
    await _run_turn(runtime, tenant, cancel_after_first_event=True)
    assert _purposes(db_conn, tenant) == ["title"]


async def test_an_after_commit_record_returns_before_its_write_and_the_write_still_lands(db_conn, tenant: str) -> None:
    seen_right_after: list[list[str | None]] = []

    class ObservingHooks(TurnHooks):
        async def after_commit(self, ctx, turn_index, emit) -> None:
            record_llm_calls([{"model": "m", "purpose": "memory"}, {"model": "m", "purpose": "topic"}])
            seen_right_after.append(_purposes(db_conn, tenant))

    runtime = _runtime(db_conn, RecordingAdapter(), hooks=ObservingHooks())
    await _run_turn(runtime, tenant)
    await runtime.drain()
    assert seen_right_after == [[None]]
    assert _purposes(db_conn, tenant) == [None, "memory", "topic"]


async def test_an_after_commit_record_from_a_worker_thread_writes_there(db_conn, tenant: str) -> None:
    seen_right_after: list[list[str | None]] = []

    class ThreadHooks(TurnHooks):
        async def after_commit(self, ctx, turn_index, emit) -> None:
            await asyncio.to_thread(record_llm_calls, [{"model": "m", "purpose": "memory"}])
            seen_right_after.append(_purposes(db_conn, tenant))

    await _run_turn(_runtime(db_conn, RecordingAdapter(), hooks=ThreadHooks()), tenant)
    assert seen_right_after == [[None, "memory"]]


async def test_an_after_commit_record_from_another_threads_loop_writes_there(db_conn, tenant: str) -> None:
    seen_right_after: list[list[str | None]] = []

    async def record_on_this_loop() -> None:
        record_llm_calls([{"model": "m", "purpose": "memory"}])
        seen_right_after.append(_purposes(db_conn, tenant))

    class RunSyncHooks(TurnHooks):
        async def after_commit(self, ctx, turn_index, emit) -> None:
            await asyncio.to_thread(asyncio.run, record_on_this_loop())

    await _run_turn(_runtime(db_conn, RecordingAdapter(), hooks=RunSyncHooks()), tenant)
    assert seen_right_after == [[None, "memory"]]


class TeardownRecordingAdapter:
    """Fills the stream queue so a cancel lands while it is suspended at a yield, and records a
    call in its teardown, which only the runtime's ``aclose`` runs."""

    sdk = "stub"

    async def stream(self, ctx):
        try:
            yield RunStartedEvent(thread_id=ctx.conversation_id, run_id=ctx.run_input.run_id)
            for _ in range(_STREAM_QUEUE_MAXSIZE + 1):
                yield TextMessageContentEvent(message_id="reply", delta="x")
        finally:
            record_llm_calls([{"model": "m", "purpose": "teardown"}])


async def test_a_call_recorded_by_a_cancelled_streams_teardown_bills_the_turn(db_conn, tenant: str) -> None:
    await _run_turn(_runtime(db_conn, TeardownRecordingAdapter()), tenant, cancel_after_first_event=True)
    assert _purposes(db_conn, tenant) == ["teardown"]
