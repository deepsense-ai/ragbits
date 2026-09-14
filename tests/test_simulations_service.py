"""``rb2-simulations``: the run service, its stores and the simulated users — offline, no model calls.

Targets and simulated users are local async functions; the one LLM helper test drives
``PydanticSimulatedUser`` through pydantic-ai's in-process ``FunctionModel``.
"""

from __future__ import annotations

import asyncio
import itertools
import os
import stat
import threading
import time

import pytest
from pydantic import ValidationError
from rb2.simulations import (
    MAX_TURNS,
    MemorySimulationStore,
    PydanticSimulatedUser,
    RunRequest,
    Scenario,
    ScriptedSimulatedUser,
    SimulationError,
    SimulationRun,
    SimulationService,
    SimulationTarget,
    SimulationTask,
    SqliteSimulationStore,
    StoreOwnershipError,
    TargetReply,
    Turn,
    UserRequest,
    expected_substring,
)
from rb2.simulations import stores as stores_module
from rb2.simulations.service import ERROR_RESTART, ERROR_RUN_TIMEOUT, ERROR_SHUTDOWN, _reply

SECRET_EXPECTED = "zebra-4471"


def make_request(*tasks: tuple[str, str], max_turns: int = 5, target_id: str = "echo") -> RunRequest:
    return RunRequest(
        target_id=target_id,
        scenario=Scenario(
            name="Refund",
            persona="An impatient customer",
            tasks=[SimulationTask(goal=goal, expected=expected) for goal, expected in tasks],
        ),
        max_turns=max_turns,
    )


def target(respond, target_id: str = "echo", **kwargs) -> SimulationTarget:
    return SimulationTarget(id=target_id, title="Echo", respond=respond, **kwargs)


async def wait_terminal(service: SimulationService, run_id: str, timeout: float = 5.0) -> SimulationRun:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        run = await service.get(run_id)
        if run.terminal:
            return run
        await asyncio.sleep(0.005)
    raise AssertionError(f"run {run_id} never finished")


async def wait_for(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition never held")
        await asyncio.sleep(0.005)


@pytest.fixture
async def started():
    services: list[SimulationService] = []

    async def build(*targets: SimulationTarget, **kwargs) -> SimulationService:
        kwargs.setdefault("simulated_user", ScriptedSimulatedUser())
        kwargs.setdefault("store", MemorySimulationStore())
        service = SimulationService(targets, **kwargs)
        await service.start()
        services.append(service)
        return service

    yield build
    for service in services:
        if service.accepting:
            await service.stop()


class Swallower:
    """A callback that ignores cancellation until released — the worst-behaved target."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.entered = 0
        self.exited = 0

    async def __call__(self, request):
        self.entered += 1
        try:
            while not self.release.is_set():
                try:
                    await self.release.wait()
                except asyncio.CancelledError:
                    continue
            return "released"
        finally:
            self.exited += 1


# --- conversations -------------------------------------------------------------------------------


async def test_a_run_walks_its_tasks_and_records_metrics(started):
    async def respond(request):
        if "refund" in request.message:
            return TargetReply(
                text="Your REFUND   is approved", input_tokens=12, output_tokens=5, tool_calls=["lookup"]
            )
        return "Order status: shipped"

    service = await started(target(respond))
    run = await service.submit(make_request(("I want a refund", "refund is approved"), ("Where is it?", "shipped")))
    assert run.status == "queued" and len(run.id) == 32
    done = await wait_terminal(service, run.id)

    assert (done.status, done.error) == ("passed", None)
    assert [(t.index, t.task_index, t.passed) for t in done.turns] == [(0, 0, True), (1, 1, True)]
    first = done.turns[0]
    assert (first.input_tokens, first.output_tokens, [c.name for c in first.tool_calls]) == (12, 5, ["lookup"])
    assert done.turns[1].input_tokens is None and done.turns[1].tool_calls == []
    assert all(isinstance(t.latency_ms, int) and t.latency_ms >= 0 for t in done.turns)
    assert done.finished_at is not None


async def test_the_turn_budget_fails_a_run_and_keeps_its_transcript(started):
    async def respond(request):
        return "a paraphrase that never quite says it"

    service = await started(target(respond))
    run = await service.submit(make_request(("goal", "exact words"), max_turns=3))
    done = await wait_terminal(service, run.id)
    assert (done.status, done.error) == ("failed", None)
    assert [t.passed for t in done.turns] == [False, False, False]
    assert done.turns[0].user == "goal" and done.turns[1].user.startswith("That did not answer it yet")


def test_the_check_is_literal_casefolded_and_whitespace_insensitive():
    task = SimulationTask(goal="g", expected="Refund  Approved")
    assert expected_substring(task, "your refund\napproved today")
    assert expected_substring(task, "REFUND APPROVED")
    assert not expected_substring(task, "the refund was approved")
    assert not expected_substring(SimulationTask.model_construct(goal="g", expected="   "), "anything")


@pytest.mark.parametrize(
    "body",
    [
        {"target_id": "echo", "scenario": {"name": "n", "persona": "p", "tasks": [{"goal": "g"}]}, "max_turns": 3},
        {
            "target_id": "echo",
            "scenario": {"name": "n", "persona": "p", "tasks": [{"goal": "g", "expected": "  "}]},
            "max_turns": 3,
        },
        {"target_id": "echo", "scenario": {"name": "n", "persona": "p", "tasks": []}, "max_turns": 3},
        {
            "target_id": "echo",
            "scenario": {"name": "n", "persona": "p", "tasks": [{"goal": "g", "expected": "e"}] * 11},
            "max_turns": 3,
        },
        {
            "target_id": "echo",
            "scenario": {"name": "n", "persona": "p", "tasks": [{"goal": "g", "expected": "e"}]},
            "max_turns": MAX_TURNS + 1,
        },
        {
            "target_id": "echo",
            "scenario": {"name": "n", "persona": "p", "tasks": [{"goal": "g", "expected": "e"}]},
            "max_turns": True,
        },
        {
            "target_id": "echo",
            "scenario": {"name": "n", "persona": "p", "tasks": [{"goal": "g", "expected": "e"}]},
            "max_turns": "3",
        },
        {
            "target_id": "echo",
            "scenario": {"name": "n", "persona": "p", "tasks": [{"goal": "g", "expected": "e", "judge": "llm"}]},
            "max_turns": 3,
        },
        {
            "target_id": "echo",
            "scenario": {"name": "n", "persona": "p" * 4_001, "tasks": [{"goal": "g", "expected": "e"}]},
            "max_turns": 3,
        },
    ],
)
def test_requests_without_a_checkable_expectation_or_out_of_bounds_are_refused(body):
    with pytest.raises(ValidationError):
        RunRequest.model_validate(body)


async def test_expected_text_never_reaches_the_simulated_user_or_the_target(started):
    seen: list[object] = []

    async def user(request: UserRequest) -> str:
        seen.append(request)
        return f"please help with {request.goal}"

    async def respond(request):
        seen.append(request)
        return "no" if request.turn_index == 0 else f"here: {SECRET_EXPECTED}"

    service = await started(target(respond), simulated_user=user)
    run = await service.submit(make_request(("find the code", SECRET_EXPECTED)))
    done = await wait_terminal(service, run.id)
    assert done.status == "passed" and len(done.turns) == 2
    assert len(seen) == 4
    for request in seen:
        # The second target reply legitimately contains the text in *history*; nothing else may.
        visible = {k: v for k, v in vars(request).items() if k != "history"}
        assert SECRET_EXPECTED not in repr(visible)
    assert not any(hasattr(request, "expected") or hasattr(request, "scenario") for request in seen)


async def test_pydantic_simulated_user_prompts_from_persona_goal_and_transcript_only():
    from pydantic_ai import Agent
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import FunctionModel

    prompts: list[str] = []

    def model(messages, info):
        prompts.append(repr(messages))
        return ModelResponse(parts=[TextPart("  Where is my parcel?  ")])

    user = PydanticSimulatedUser(Agent(FunctionModel(model)))
    request = UserRequest(
        run_id="0" * 32,
        persona="A retired sailor",
        goal="Track parcel 42",
        task_index=1,
        task_count=2,
        turn_index=3,
        task_turn=1,
        history=(),
        state={},
    )
    from rb2.simulations import Exchange

    request = UserRequest(**{**vars(request), "history": (Exchange("hi", "Hello, how can I help?"),)})
    assert await user(request) == "Where is my parcel?"
    (prompt,) = prompts
    for fragment in ("A retired sailor", "Track parcel 42", "task 2 of 2", "Hello, how can I help?"):
        assert fragment in prompt
    assert "expected" not in user.prompt(request).lower()

    with pytest.raises(TypeError):
        PydanticSimulatedUser(object())


# --- scrubbing and bounds ------------------------------------------------------------------------


async def test_callback_exceptions_are_scrubbed_to_their_type(started):
    async def respond(request):
        raise RuntimeError("upstream said: api_key=sk-live-123 rejected")

    def sync_user(request):  # not async: fails inside the owned task, scrubbed the same way
        raise ValueError("password=hunter2")

    service = await started(target(respond))
    done = await wait_terminal(service, (await service.submit(make_request(("g", "e")))).id)
    assert (done.status, done.error) == ("error", "Target raised RuntimeError")
    assert "sk-live" not in done.model_dump_json()

    other = await started(target(respond, target_id="other"), simulated_user=sync_user)
    done = await wait_terminal(other, (await other.submit(make_request(("g", "e"), target_id="other"))).id)
    assert (done.status, done.error) == ("error", "Simulated user raised ValueError")


async def test_replies_are_bounded_and_tool_call_iteration_stops_at_the_cap():
    walked = itertools.count()

    def endless():
        for n in walked:
            yield f"tool-{n}"

    reply = _reply(TargetReply(text="x" * 20_000, input_tokens=True, output_tokens=-1, tool_calls=endless()))
    assert reply is not None
    assert len(reply.text) == 8_000 and len(reply.tool_calls) == 50
    assert (reply.input_tokens, reply.output_tokens) == (None, None)
    assert next(walked) <= 51  # the generator was never walked past the cap
    assert _reply(TargetReply(text="ok", tool_calls=[1])) is None
    assert _reply(TargetReply(text="ok", tool_calls="lookup")) is None
    assert _reply({"text": "not a reply"}) is None


async def test_invalid_replies_and_empty_user_messages_end_the_run_error(started):
    async def respond(request):
        return {"text": "dict"}

    async def silent(request):
        return "   "

    service = await started(target(respond), target(respond, target_id="quiet", simulated_user=silent))
    done = await wait_terminal(service, (await service.submit(make_request(("g", "e")))).id)
    assert done.error == "Target returned an invalid reply"
    done = await wait_terminal(service, (await service.submit(make_request(("g", "e"), target_id="quiet"))).id)
    assert done.error == "Simulated user returned no message"


async def test_runs_are_isolated_from_each_other(started):
    conversations: dict[str, set[str]] = {}

    async def respond(request):
        request.state["turns"] = request.state.get("turns", 0) + 1
        conversations.setdefault(request.run_id, set()).add(request.conversation_id)
        await asyncio.sleep(0.01)
        return "done" if request.state["turns"] == 2 else "not yet"

    service = await started(target(respond))
    runs = [await service.submit(make_request(("g", "done"))) for _ in range(2)]
    finished = [await wait_terminal(service, run.id) for run in runs]
    assert [len(run.turns) for run in finished] == [2, 2]
    assert all(len(ids) == 1 for ids in conversations.values())
    assert len(set().union(*conversations.values())) == 2


# --- timeouts and stragglers ---------------------------------------------------------------------


async def test_a_callback_that_swallows_cancellation_times_out_promptly_and_keeps_its_slot(started):
    swallower = Swallower()

    async def quick(request):
        return "e"

    service = await started(
        target(swallower),
        target(quick, target_id="quick"),
        max_concurrent=1,
        max_queued=1,
        callback_timeout=0.05,
    )
    began = time.monotonic()
    stuck = await service.submit(make_request(("g", "e")))
    done = await wait_terminal(service, stuck.id)
    assert time.monotonic() - began < 2.0
    assert (done.status, done.error) == ("error", "Target timed out")
    assert service.straggler_count == 1 and service.active_runs == 1

    # The straggler still runs, so its slot is not free: the next run waits queued behind it.
    waiting = await service.submit(make_request(("g", "e"), target_id="quick"))
    await asyncio.sleep(0.1)
    assert (await service.get(waiting.id)).status == "queued"
    with pytest.raises(SimulationError) as refused:
        await service.submit(make_request(("g", "e"), target_id="quick"))
    assert refused.value.status == 429

    swallower.release.set()
    assert (await wait_terminal(service, waiting.id)).status == "passed"
    await wait_for(lambda: service.active_runs == 0)
    assert service.straggler_count == 0 and swallower.exited == 1
    assert (await service.get(stuck.id)).status == "error"  # the late "released" reply changed nothing


async def test_the_run_deadline_bounds_the_whole_run(started):
    async def slow(request):
        await asyncio.sleep(0.04)
        return "not yet"

    service = await started(target(slow), callback_timeout=10, run_timeout=0.15)
    done = await wait_terminal(service, (await service.submit(make_request(("g", "done"), max_turns=30))).id)
    assert (done.status, done.error) == ("error", ERROR_RUN_TIMEOUT)
    assert 1 <= len(done.turns) < 30


# --- admission, backpressure and cancellation ----------------------------------------------------


async def test_backpressure_refuses_beyond_running_plus_queued(started):
    gate = asyncio.Event()

    async def blocked(request):
        await gate.wait()
        return "e"

    service = await started(target(blocked), max_concurrent=1, max_queued=1)
    first = await service.submit(make_request(("g", "e")))
    second = await service.submit(make_request(("g", "e")))
    with pytest.raises(SimulationError) as refused:
        await service.submit(make_request(("g", "e")))
    assert (refused.value.status, refused.value.detail) == (429, "Too many simulations in progress")

    cancelled = await service.cancel(second.id)
    assert cancelled.status == "cancelled" and cancelled.turns == []
    await wait_for(lambda: service.active_runs == 1)
    third = await service.submit(make_request(("g", "e")))
    gate.set()
    assert (await wait_terminal(service, first.id)).status == "passed"
    assert (await wait_terminal(service, third.id)).status == "passed"
    assert (await service.get(second.id)).status == "cancelled"


async def test_cancelling_a_running_run_keeps_its_partial_transcript_and_wins(started):
    gate = asyncio.Event()

    async def respond(request):
        if request.turn_index == 0:
            return "not yet"
        await gate.wait()
        return "done"  # would pass — but the cancel landed first

    service = await started(target(respond))
    run = await service.submit(make_request(("g", "done")))
    await wait_for(lambda: len(service._tasks) == 1)
    deadline = time.monotonic() + 5
    while len((await service.get(run.id)).turns) < 1 and time.monotonic() < deadline:
        await asyncio.sleep(0.005)

    cancelled = await service.cancel(run.id)
    assert cancelled.status == "cancelled" and len(cancelled.turns) == 1
    gate.set()
    await wait_for(lambda: service.active_runs == 0)
    final = await service.get(run.id)
    assert final.status == "cancelled" and len(final.turns) == 1
    again = await service.cancel(run.id)
    assert again.status == "cancelled"


async def test_a_cancelled_submit_still_schedules_the_run_it_stored(started):
    class SlowAdd(MemorySimulationStore):
        def __init__(self) -> None:
            super().__init__()
            self.gate = asyncio.Event()
            self.adding = asyncio.Event()

        async def add(self, run):
            self.adding.set()
            await self.gate.wait()
            await super().add(run)

    async def respond(request):
        return "e"

    store = SlowAdd()
    service = await started(target(respond), store=store, max_concurrent=1, max_queued=0)
    submit = asyncio.create_task(service.submit(make_request(("g", "e"))))
    await store.adding.wait()
    # The slot is already reserved while the store write is in flight.
    with pytest.raises(SimulationError):
        await service.submit(make_request(("g", "e")))
    submit.cancel()
    with pytest.raises(asyncio.CancelledError):
        await submit
    store.gate.set()

    await wait_for(lambda: len(store._runs) == 1)
    (run_id,) = store._runs
    assert (await wait_terminal(service, run_id)).status == "passed"
    await wait_for(lambda: service.active_runs == 0)
    assert service._reserved == 0


async def test_shutdown_ends_live_runs_and_does_not_wait_forever_on_stragglers(started):
    swallower = Swallower()
    store = MemorySimulationStore()
    service = await started(target(swallower), store=store, max_concurrent=1, max_queued=2, shutdown_grace=0.1)
    playing = await service.submit(make_request(("g", "e")))
    queued = await service.submit(make_request(("g", "e")))
    await wait_for(lambda: swallower.entered == 1)

    began = time.monotonic()
    await service.stop()
    assert time.monotonic() - began < 2.0
    for run_id in (playing.id, queued.id):
        run = await store.get(run_id)
        assert (run.status, run.error) == ("error", ERROR_SHUTDOWN)
    with pytest.raises(SimulationError) as refused:
        await service.submit(make_request(("g", "e")))
    assert refused.value.status == 503
    swallower.release.set()


def test_registration_is_validated_at_build():
    async def respond(request):
        return "x"

    store = MemorySimulationStore()
    user = ScriptedSimulatedUser()
    with pytest.raises(ValueError, match="at least one"):
        SimulationService([], simulated_user=user, store=store)
    with pytest.raises(ValueError, match="twice"):
        SimulationService([target(respond), target(respond)], simulated_user=user, store=store)
    with pytest.raises(ValueError, match="no simulated user"):
        SimulationService([target(respond)], simulated_user=None, store=store)
    with pytest.raises(ValueError, match="max_concurrent"):
        SimulationService([target(respond)], simulated_user=user, store=store, max_concurrent=0)
    with pytest.raises(TypeError):
        SimulationService([target(respond)], simulated_user=user, store=object())
    with pytest.raises(ValueError, match="invalid simulation target id"):
        SimulationTarget(id="../x", title="t", respond=respond)


# --- stores --------------------------------------------------------------------------------------


@pytest.fixture(params=["memory", "sqlite"])
async def store(request, tmp_path):
    built = MemorySimulationStore() if request.param == "memory" else SqliteSimulationStore(tmp_path / "sim.sqlite3")
    await built.open()
    yield built
    await built.close()


def new_run(status="queued") -> SimulationRun:
    import uuid
    from datetime import datetime, timezone

    return SimulationRun(
        id=uuid.uuid4().hex,
        target_id="echo",
        scenario=make_request(("g", "e")).scenario,
        max_turns=3,
        status=status,
        created_at=datetime.now(timezone.utc),
    )


def turn(index: int) -> Turn:
    return Turn(index=index, task_index=0, user="u", assistant="a", passed=False, latency_ms=1)


async def test_store_first_terminal_write_wins(store):
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    run = new_run()
    await store.add(run)
    assert await store.append_turn(run.id, turn(0)) is False  # not running yet
    assert (await store.mark_running(run.id)).status == "running"
    assert await store.append_turn(run.id, turn(0)) is True

    cancelled = await store.finish(run.id, "cancelled", None, now)
    assert cancelled.status == "cancelled" and len(cancelled.turns) == 1
    late = await store.finish(run.id, "passed", None, now)
    assert late.status == "cancelled"
    assert await store.append_turn(run.id, turn(1)) is False
    assert (await store.mark_running(run.id)).status == "cancelled"
    with pytest.raises(ValueError):
        await store.finish(run.id, "running", None, now)

    queued = new_run()
    await store.add(queued)
    assert (await store.finish(queued.id, "cancelled", None, now)).status == "cancelled"
    assert (await store.mark_running(queued.id)).status == "cancelled"
    assert await store.get("f" * 32) is None
    assert [r.id for r in await store.recent(10)] == [queued.id, run.id]


async def test_store_returns_copies_and_prunes_old_terminal_runs(tmp_path):
    from datetime import datetime, timezone

    for built in (MemorySimulationStore(retain=2), SqliteSimulationStore(tmp_path / "p.sqlite3", retain=2)):
        await built.open()
        live = new_run()
        await built.add(live)
        finished = []
        for _ in range(4):
            run = new_run()
            await built.add(run)
            await built.finish(run.id, "passed", None, datetime.now(timezone.utc))
            finished.append(run.id)
        await built.add(new_run())
        kept = {r.id for r in await built.recent(100)}
        assert live.id in kept and set(finished[:2]).isdisjoint(kept) and set(finished[2:]) <= kept
        fetched = await built.get(live.id)
        fetched.turns.append(turn(0))
        assert (await built.get(live.id)).turns == []
        await built.close()


async def test_sqlite_store_persists_and_recovery_ends_orphans(tmp_path):
    path = tmp_path / "results.sqlite3"
    first = SqliteSimulationStore(path)
    await first.open()
    orphan = new_run()
    await first.add(orphan)
    await first.mark_running(orphan.id)
    await first.append_turn(orphan.id, turn(0))
    await first.close()

    async def respond(request):
        return "e"

    service = SimulationService(
        [target(respond)], simulated_user=ScriptedSimulatedUser(), store=SqliteSimulationStore(path)
    )
    await service.start()
    try:
        recovered = await service.get(orphan.id)
        assert (recovered.status, recovered.error, len(recovered.turns)) == ("error", ERROR_RESTART, 1)
        run = await service.submit(make_request(("g", "e")))
        assert (await wait_terminal(service, run.id)).status == "passed"
    finally:
        await service.stop()


async def test_sqlite_store_is_owned_by_one_opener_at_a_time(tmp_path):
    path = tmp_path / "owned.sqlite3"
    owner, rival = SqliteSimulationStore(path), SqliteSimulationStore(path)
    await owner.open()
    with pytest.raises(StoreOwnershipError):
        await rival.open()
    assert not rival.is_open
    await owner.close()
    await rival.open()
    assert rival.is_open
    await rival.close()


async def test_sqlite_store_fails_closed_without_file_locks(tmp_path, monkeypatch):
    monkeypatch.setattr(stores_module, "fcntl", None)
    store = SqliteSimulationStore(tmp_path / "nolock.sqlite3")
    with pytest.raises(StoreOwnershipError):
        await store.open()
    assert not store.is_open and not (tmp_path / "nolock.sqlite3").exists()


async def test_sqlite_store_creates_owner_only_files(tmp_path):
    old_umask = os.umask(0o022)
    try:
        directory = tmp_path / "fresh" / "dir"
        store = SqliteSimulationStore(directory / "private.sqlite3")
        await store.open()
        run = new_run()
        await store.add(run)
        for path in (store.path, store.lock_path, store.path.with_name(store.path.name + "-wal")):
            assert path.exists(), path
            assert stat.S_IMODE(path.stat().st_mode) == 0o600, path
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        await store.close()
    finally:
        os.umask(old_umask)


async def test_a_cancelled_sqlite_open_never_leaves_the_lock_or_connection_held(tmp_path):
    path = tmp_path / "cancelled.sqlite3"
    store = SqliteSimulationStore(path)
    gate, finished = threading.Event(), threading.Event()
    original = store._open_sync

    def slow_open(generation):
        gate.wait(5)
        try:
            original(generation)
        finally:
            finished.set()

    store._open_sync = slow_open
    opening = asyncio.create_task(store.open())
    await asyncio.sleep(0.05)
    opening.cancel()
    with pytest.raises(asyncio.CancelledError):
        await opening
    gate.set()
    assert await asyncio.to_thread(finished.wait, 5)

    assert not store.is_open
    rival = SqliteSimulationStore(path)
    await rival.open()  # the abandoned thread released the lock it took
    await rival.close()


async def test_service_start_failure_releases_the_store(tmp_path):
    class BrokenRecovery(MemorySimulationStore):
        closed = False

        async def recover(self, error, finished_at):
            raise RuntimeError("boom")

        async def close(self):
            self.closed = True

    async def respond(request):
        return "e"

    store = BrokenRecovery()
    service = SimulationService([target(respond)], simulated_user=ScriptedSimulatedUser(), store=store)
    with pytest.raises(RuntimeError):
        await service.start()
    assert store.closed and not service.accepting
