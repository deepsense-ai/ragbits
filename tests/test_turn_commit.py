"""A turn's commit after a delivered reply (ADR 0164).

Once the consumer has taken ``RUN_FINISHED`` the reply is whole: leaving no longer cancels the turn,
the commit (persistence policy, persist, after-commit hooks) finishes unwatched, after-reply producers
run beside it, and the conversation's next turn waits for it instead of being refused. Runs the real
database-backed runtime with a stub adapter and a persistence policy the test holds open.
"""

from __future__ import annotations

import asyncio

import pytest
import rb2.core.runtime as runtime_module
from ag_ui.core import (
    CustomEvent,
    RunAgentInput,
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    UserMessage,
)
from rb2.core.adapter import AppCut, MemoryStamp
from rb2.core.after_reply import AfterReply
from rb2.core.extension import Extension, Turn
from rb2.core.hooks import TurnHooks
from rb2.core.persistence import TurnRecord
from rb2.core.principal import Principal
from rb2.core.runtime import (
    TURN_NOT_SAVED_EVENT,
    AgentRuntime,
    ConversationBusy,
    RuntimeClosing,
    TurnHandle,
)
from rb2.core.store import UNSAVED_TURN_KEY
from rb2.core.usage import record_llm_calls
from rb2.db import Database, apply_schemas
from rb2.history.tables import CONVERSATIONS, CORE_SCHEMA, LLM_CALLS, TURNS
from rb2.serve.agui import SSE_KEEP_ALIVE, TURN_WAITING_EVENT, relay_turn

PRINCIPAL = Principal(user_id="alice", tenant_key="tenant")


class Adapter:
    sdk = "stub"

    async def stream(self, ctx):
        yield RunStartedEvent(thread_id=ctx.conversation_id, run_id="run")
        yield TextMessageStartEvent(message_id="m", role="assistant")
        yield TextMessageContentEvent(message_id="m", delta="the answer")
        yield TextMessageEndEvent(message_id="m")
        ctx.memory_outcome = AppCut(full=b"[]", stamp=MemoryStamp(sdk="stub", version="1"))
        yield RunFinishedEvent(thread_id=ctx.conversation_id, run_id="run")


class HeldPolicy:
    """Holds every commit at the persistence policy until released; refuses when told to."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.refuse = False

    async def prepare(self, record: TurnRecord) -> TurnRecord:
        self.entered.set()
        await self.release.wait()
        if self.refuse:
            raise RuntimeError("redaction unavailable")
        return record


class RecordingHooks(TurnHooks):
    def __init__(self) -> None:
        self.committed: list[int] = []

    async def after_commit(self, ctx, turn_index, emit) -> None:
        self.committed.append(turn_index)


@pytest.fixture
def db(storage_db: Database) -> Database:
    apply_schemas(storage_db, {"core": CORE_SCHEMA})
    return storage_db


def request(text: str = "hello") -> RunAgentInput:
    return RunAgentInput(
        thread_id="conv",
        run_id="run",
        messages=[UserMessage(id="user", content=text)],
        state={},
        tools=[],
        context=[],
        forwarded_props={"agent": "stub"},
    )


def runtime(db: Database, policy: HeldPolicy, hooks: RecordingHooks | None = None, after_reply=()) -> AgentRuntime:
    extensions = {"probe": Extension(id="probe", turn=Turn(hooks=hooks))} if hooks else {}
    return AgentRuntime(
        db, adapters={"stub": Adapter()}, extensions=extensions, persistence_policy=policy, after_reply=after_reply
    )


async def take_reply(handle: TurnHandle) -> tuple[list, asyncio.Future]:
    """Pull through ``RUN_FINISHED`` and come back once more — what a relay does after sending it.
    Returns the reply and that next pull."""
    events = []
    async for event in handle:
        events.append(event)
        if isinstance(event, RunFinishedEvent):
            break
    pull = asyncio.ensure_future(anext(handle, None))
    await asyncio.sleep(0)
    return events, pull


def statuses(db: Database) -> list[str]:
    with db.read() as view:
        return [row["status"] for _key, row in view.prefix(TURNS, "tenant", "conv")]


def billed(db: Database) -> list[dict]:
    with db.read() as view:
        return [row for _key, row in view.prefix(LLM_CALLS, "tenant", "conv")]


def metadata(db: Database) -> dict:
    with db.read() as view:
        return (view.get(CONVERSATIONS, ("tenant", "conv")) or {}).get("metadata") or {}


async def test_leaving_after_the_reply_still_commits_and_runs_after_commit_hooks(db: Database) -> None:
    policy, hooks = HeldPolicy(), RecordingHooks()
    agent = runtime(db, policy, hooks)
    handle = await agent.run_turn(PRINCIPAL, request(), channel="test")
    await take_reply(handle)

    handle.cancel()
    await asyncio.wait_for(policy.entered.wait(), 5)
    policy.release.set()
    await asyncio.wait_for(handle._task, 5)

    assert statuses(db) == ["ok"]
    assert hooks.committed == [0]


async def test_after_reply_events_arrive_while_the_commit_is_still_running(db: Database) -> None:
    policy = HeldPolicy()
    seen: list[AfterReply] = []

    async def suggest(reply: AfterReply) -> list:
        seen.append(reply)
        return [CustomEvent(name="suggestions", value=["more?"])]

    handle = await runtime(db, policy, after_reply=[suggest]).run_turn(PRINCIPAL, request("why?"), channel="test")
    _, pull = await take_reply(handle)
    event = await asyncio.wait_for(pull, 5)

    assert isinstance(event, CustomEvent) and event.name == "suggestions"
    assert not policy.release.is_set()
    assert seen[0].user_text == "why?" and seen[0].assistant_text == "the answer"
    policy.release.set()
    assert [event async for event in handle] == []


async def test_the_next_turn_waits_for_the_commit_and_stops_its_after_reply(db: Database) -> None:
    policy = HeldPolicy()
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def slow_suggestions(reply: AfterReply) -> list:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stopped.set()
            raise
        return []

    agent = runtime(db, policy, after_reply=[slow_suggestions])
    first = await agent.run_turn(PRINCIPAL, request(), channel="test")
    await take_reply(first)
    await asyncio.wait_for(started.wait(), 5)
    first.cancel()
    waited = asyncio.Event()
    second = asyncio.ensure_future(agent.run_turn(PRINCIPAL, request("next"), channel="test", on_wait=waited.set))

    await asyncio.wait_for(waited.wait(), 5)
    await asyncio.wait_for(stopped.wait(), 5)
    assert not second.done()
    policy.release.set()
    handle = await asyncio.wait_for(second, 5)
    await take_reply(handle)
    handle.cancel()
    await asyncio.wait_for(handle._task, 5)

    assert statuses(db) == ["ok", "ok"]


async def test_only_one_turn_waits_and_a_turn_still_replying_is_refused(db: Database) -> None:
    policy = HeldPolicy()
    agent = runtime(db, policy)
    first = await agent.run_turn(PRINCIPAL, request(), channel="test")

    with pytest.raises(ConversationBusy):
        await agent.run_turn(PRINCIPAL, request("too early"), channel="test")
    await take_reply(first)
    waiter = asyncio.ensure_future(agent.run_turn(PRINCIPAL, request("next"), channel="test"))
    await asyncio.sleep(0.05)
    with pytest.raises(ConversationBusy):
        await agent.run_turn(PRINCIPAL, request("and another"), channel="test")

    policy.release.set()
    handle = await asyncio.wait_for(waiter, 5)
    handle.cancel()
    await asyncio.gather(first._task, handle._task, return_exceptions=True)


async def test_a_commit_refused_after_the_writer_left_is_announced_by_the_next_turn(db: Database) -> None:
    policy = HeldPolicy()
    policy.refuse = True
    agent = runtime(db, policy)
    first = await agent.run_turn(PRINCIPAL, request(), channel="test")
    await take_reply(first)
    first.cancel()
    policy.release.set()
    await asyncio.wait_for(first._task, 5)
    assert UNSAVED_TURN_KEY in metadata(db)

    policy.refuse = False
    second = await agent.run_turn(PRINCIPAL, request("still there?"), channel="test")
    events, _ = await take_reply(second)
    second.cancel()
    await asyncio.wait_for(second._task, 5)

    assert [type(e).__name__ for e in events[:2]] == ["RunStartedEvent", "CustomEvent"]
    assert events[1].name == TURN_NOT_SAVED_EVENT
    assert UNSAVED_TURN_KEY not in metadata(db)


async def test_drain_lets_a_committing_turn_finish(db: Database) -> None:
    policy = HeldPolicy()
    agent = runtime(db, policy)
    handle = await agent.run_turn(PRINCIPAL, request(), channel="test")
    await take_reply(handle)
    await asyncio.wait_for(policy.entered.wait(), 5)

    draining = asyncio.ensure_future(agent.drain())
    await asyncio.sleep(0.05)
    assert not draining.done()
    policy.release.set()
    await asyncio.wait_for(draining, 5)

    assert statuses(db) == ["ok"]


async def test_the_web_relay_tells_a_waiting_writer_and_keeps_the_stream_alive(monkeypatch) -> None:
    monkeypatch.setenv("RAGBITS_SSE_HEARTBEAT_S", "0.02")

    class WaitingRuntime:
        async def run_turn(self, principal, payload, *, channel, on_wait=None):
            on_wait()
            await asyncio.sleep(0.1)
            raise ConversationBusy("conv")

    chunks = [chunk async for chunk in relay_turn(WaitingRuntime(), request(), PRINCIPAL)]

    assert TURN_WAITING_EVENT in chunks[0]
    assert any(chunk == SSE_KEEP_ALIVE for chunk in chunks[1:-1])
    assert "conversation_busy" in chunks[-1]


async def test_a_writer_leaving_as_the_waited_for_admission_completes_stops_the_new_turn() -> None:
    cancelled = asyncio.Event()

    class Handle:
        def cancel(self) -> None:
            cancelled.set()

    class AdmittedLate:
        async def run_turn(self, principal, payload, *, channel, on_wait=None):
            on_wait()
            await asyncio.sleep(0.01)
            return Handle()

    relay = relay_turn(AdmittedLate(), request(), PRINCIPAL)
    assert TURN_WAITING_EVENT in await anext(relay)
    await asyncio.sleep(0.05)  # admitted while the generator sits at its yield
    await relay.aclose()

    assert cancelled.is_set()


async def test_a_turn_superseded_before_its_after_reply_starts_never_starts_it(db: Database) -> None:
    policy = HeldPolicy()
    started = asyncio.Event()

    async def suggestions(reply: AfterReply) -> list:
        started.set()
        return []

    class SlowTeardown(Adapter):
        async def stream(self, ctx):
            try:
                async for event in Adapter.stream(self, ctx):
                    yield event
            finally:
                await asyncio.sleep(0.1)  # the next turn arrives while the SDK still tears down

    agent = AgentRuntime(db, adapters={"stub": SlowTeardown()}, persistence_policy=policy, after_reply=[suggestions])
    first = await agent.run_turn(PRINCIPAL, request(), channel="test")
    await take_reply(first)
    second = asyncio.ensure_future(agent.run_turn(PRINCIPAL, request("next"), channel="test"))
    await asyncio.wait_for(policy.entered.wait(), 5)
    policy.release.set()
    handle = await asyncio.wait_for(second, 5)
    handle.cancel()
    await asyncio.gather(first._task, handle._task, return_exceptions=True)

    assert not started.is_set()


async def test_a_commit_outlasting_the_admission_wait_refuses_the_next_turn(db: Database, monkeypatch) -> None:
    monkeypatch.setattr(runtime_module, "ADMISSION_WAIT_S", 0.05)
    policy = HeldPolicy()
    agent = runtime(db, policy)
    first = await agent.run_turn(PRINCIPAL, request(), channel="test")
    await take_reply(first)

    with pytest.raises(ConversationBusy):
        await agent.run_turn(PRINCIPAL, request("next"), channel="test")
    policy.release.set()
    await asyncio.wait_for(first._task, 5)


async def test_after_reply_model_calls_are_billed_to_the_committed_turn(db: Database) -> None:
    policy = HeldPolicy()
    policy.release.set()

    async def suggestions(reply: AfterReply) -> list:
        record_llm_calls([{"model": "mini", "purpose": "followups", "input_tokens": 3, "output_tokens": 2}])
        return []

    handle = await runtime(db, policy, after_reply=[suggestions]).run_turn(PRINCIPAL, request(), channel="test")
    await take_reply(handle)
    await asyncio.wait_for(handle._task, 5)
    for _ in range(50):
        if billed(db):
            break
        await asyncio.sleep(0.02)

    assert [row["purpose"] for row in billed(db)] == ["followups"]


async def test_the_unsaved_notice_goes_only_to_the_writer_whose_turn_was_lost(db: Database) -> None:
    policy = HeldPolicy()
    policy.refuse = True
    agent = runtime(db, policy)
    first = await agent.run_turn(PRINCIPAL, request(), channel="test")
    await take_reply(first)
    first.cancel()
    policy.release.set()
    await asyncio.wait_for(first._task, 5)

    assert metadata(db)[UNSAVED_TURN_KEY]["user_id"] == PRINCIPAL.user_id


async def test_a_turn_waiting_when_shutdown_begins_is_refused_not_started(db: Database) -> None:
    policy = HeldPolicy()
    agent = runtime(db, policy)
    first = await agent.run_turn(PRINCIPAL, request(), channel="test")
    await take_reply(first)
    waited = asyncio.Event()
    waiter = asyncio.ensure_future(agent.run_turn(PRINCIPAL, request("next"), channel="test", on_wait=waited.set))
    await asyncio.wait_for(waited.wait(), 5)

    draining = asyncio.ensure_future(agent.drain())
    with pytest.raises(RuntimeError, match="closing"):
        await asyncio.wait_for(waiter, 5)
    policy.release.set()
    await asyncio.wait_for(draining, 5)

    assert statuses(db) == ["ok"]


async def test_cancelling_a_turn_mid_reply_tells_the_hooks(db: Database) -> None:
    cancelled: list[str] = []
    reply_started = asyncio.Event()

    class Hooks(TurnHooks):
        def on_turn_abandoned(self, ctx) -> None:
            cancelled.append(ctx.conversation_id)

    class Endless(Adapter):
        async def stream(self, ctx):
            yield RunStartedEvent(thread_id=ctx.conversation_id, run_id="run")
            reply_started.set()
            await asyncio.Event().wait()
            yield RunFinishedEvent(thread_id=ctx.conversation_id, run_id="run")

    policy = HeldPolicy()
    policy.release.set()
    agent = AgentRuntime(
        db,
        adapters={"stub": Endless()},
        extensions={"probe": Extension(id="probe", turn=Turn(hooks=Hooks()))},
        persistence_policy=policy,
    )
    handle = await agent.run_turn(PRINCIPAL, request(), channel="test")
    await anext(handle)
    await asyncio.wait_for(reply_started.wait(), 5)
    handle.cancel()
    await asyncio.wait_for(handle._task, 5)

    assert cancelled == ["conv"]
    assert statuses(db) == ["cancelled"]


async def test_a_turn_refused_at_persist_is_abandoned_to_its_hooks(db: Database) -> None:
    abandoned: list[str] = []

    class Hooks(TurnHooks):
        def on_turn_abandoned(self, ctx) -> None:
            abandoned.append(ctx.conversation_id)

    policy = HeldPolicy()
    policy.refuse = True
    policy.release.set()
    agent = AgentRuntime(
        db,
        adapters={"stub": Adapter()},
        extensions={"probe": Extension(id="probe", turn=Turn(hooks=Hooks()))},
        persistence_policy=policy,
    )
    handle = await agent.run_turn(PRINCIPAL, request(), channel="test")
    [event async for event in handle]

    assert abandoned == ["conv"]


async def test_a_refused_commit_superseded_by_the_next_message_is_announced_on_it(db: Database) -> None:
    policy = HeldPolicy()
    policy.refuse = True
    agent = runtime(db, policy)
    first = await agent.run_turn(PRINCIPAL, request(), channel="test")
    await take_reply(first)  # still connected: superseded, not detached
    waited = asyncio.Event()
    second = asyncio.ensure_future(agent.run_turn(PRINCIPAL, request("next"), channel="test", on_wait=waited.set))
    await asyncio.wait_for(waited.wait(), 5)
    policy.release.set()
    handle = await asyncio.wait_for(second, 5)
    policy.refuse = False
    events, _ = await take_reply(handle)
    handle.cancel()
    await asyncio.gather(first._task, handle._task, return_exceptions=True)

    assert events[1].name == TURN_NOT_SAVED_EVENT


async def test_the_web_relay_answers_a_shutdown_refusal_with_a_retry_code() -> None:
    class Closing:
        async def run_turn(self, principal, payload, *, channel, on_wait=None):
            raise RuntimeClosing

    chunks = [chunk async for chunk in relay_turn(Closing(), request(), PRINCIPAL)]

    assert "server_closing" in chunks[-1]
