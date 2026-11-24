"""The simulation service: accepting runs, playing them in the background, and ending them once.

The router is a thin HTTP face over :class:`SimulationService`; an application may also hold the
service (the extension's state, ADR 0256) and call :meth:`SimulationService.submit` itself.

Execution model:

- **Bounded.** At most ``max_concurrent`` runs play at once; up to ``max_queued`` more wait
  ``queued`` for a slot. A submit beyond that is refused with ``429`` — backpressure, not an
  unbounded task list.
- **Isolated.** Each run gets a fresh ``conversation_id`` and its own ``state`` dicts for the target
  and the simulated user; nothing is shared between runs but the callbacks themselves.
- **Timed, without trusting callbacks.** Every callback call runs as a task the service owns and is
  waited for with a deadline (``asyncio.wait``), never awaited directly: the earlier of
  ``callback_timeout`` and the run's ``run_timeout`` deadline ends the run ``error`` at once, even
  when the callback swallows its cancellation. Such a callback becomes a **straggler**: the service
  cancels it, keeps track of it, and **its run keeps holding its concurrency slot until the
  straggler really finishes** — a misbehaving target cannot multiply past ``max_concurrent``.
- **Ended once.** A run's verdict, a cancel and shutdown all end a run through the store's
  conditional ``finish``: the first terminal write wins, later ones read it back. Turns already
  recorded stay — a cancelled, timed-out or errored run keeps its partial transcript.
- **Admitted atomically.** Once a submit has passed the capacity check, storing the run and
  scheduling it happen in a shielded step: a submit cancelled mid-way (the client went away) still
  schedules the run it stored, so no ``queued`` run is left without a task.
- **Scrubbed.** A callback's exception never reaches a client: the run's ``error`` names the party
  and the exception *type* only (``"Target raised ConnectionError"``); the message and traceback go
  to the server log.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timezone
from typing import Any

from .checks import expected_substring
from .model import (
    CONTRACT,
    MAX_TURNS,
    RUN_ID_RE,
    TEXT_MAX,
    TOOL_CALLS_MAX,
    TOOL_NAME_MAX,
    Checker,
    Exchange,
    RunRequest,
    RunStatus,
    SimulatedUser,
    SimulationRun,
    SimulationTarget,
    TargetReply,
    TargetRequest,
    ToolCall,
    Turn,
    UserRequest,
)
from .stores import SimulationStore

logger = logging.getLogger("rb2.simulations")

#: The largest ``limit`` ``GET /runs`` accepts.
MAX_RUNS_LIMIT = 100
#: Upper bound on ``max_concurrent``: each playing run holds model calls open.
MAX_CONCURRENT_CEILING = 8

ERROR_SHUTDOWN = "Simulation interrupted by server shutdown"
ERROR_RESTART = "Simulation interrupted by server restart"
ERROR_RUN_TIMEOUT = "Simulation timed out"
ERROR_INTERNAL = "Simulation failed unexpectedly"

#: The Insights contract the readiness block reports under (``ragbits.insights.v1``, ADR 0287).
INSIGHTS_CONTRACT = "ragbits.insights.v1"
#: A store without ``count()`` is asked for at most this many runs to tell readiness how many exist.
_READINESS_SCAN = 1_000


class SimulationError(Exception):
    """A refused operation, with the HTTP status the contract assigns it."""

    def __init__(self, status: int, detail: Any) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


class _Stop(Exception):
    """Ends a conversation early with a terminal status and a client-safe error."""

    def __init__(self, status: RunStatus, error: str | None) -> None:
        super().__init__(error)
        self.status = status
        self.error = error


def _clip(text: str, limit: int = TEXT_MAX) -> str:
    return text if len(text) <= limit else text[:limit]


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _reply(raw: object) -> TargetReply | None:
    """The target's answer, normalized and bounded; ``None`` when it is not a valid reply.

    Only the first ``TOOL_CALLS_MAX`` tool-call names are read — a huge (or endless) iterable is
    never walked past that.
    """
    if isinstance(raw, str):
        return TargetReply(text=_clip(raw))
    if not isinstance(raw, TargetReply) or not isinstance(raw.text, str):
        return None
    names = raw.tool_calls
    if isinstance(names, (str, bytes)) or not isinstance(names, Iterable):
        return None
    tool_calls: list[str] = []
    for name in itertools.islice(names, TOOL_CALLS_MAX):
        if not isinstance(name, str):
            return None
        tool_calls.append(_clip(name, TOOL_NAME_MAX))
    return TargetReply(
        text=_clip(raw.text),
        input_tokens=_count(raw.input_tokens),
        output_tokens=_count(raw.output_tokens),
        tool_calls=tuple(tool_calls),
    )


async def _invoke(callback: Callable[[Any], Any], request: Any) -> Any:
    # Inside the owned task, so a callback that raises before returning an awaitable (or returns
    # something that is not one) fails like a callback that raises while awaited.
    return await callback(request)


def _retrieve(task: asyncio.Future[Any]) -> None:
    """Mark a finished task's outcome as seen, so an abandoned failure is not reported as unhandled."""
    if not task.cancelled() and task.exception() is not None:
        logger.debug("abandoned simulation callback ended with %r", type(task.exception()).__name__)


class SimulationService:
    def __init__(
        self,
        targets: Iterable[SimulationTarget],
        *,
        simulated_user: SimulatedUser | None,
        store: SimulationStore,
        checker: Checker = expected_substring,
        max_concurrent: int = 2,
        max_queued: int = 8,
        callback_timeout: float = 60.0,
        run_timeout: float = 600.0,
        shutdown_grace: float = 5.0,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._targets: dict[str, SimulationTarget] = {}
        for target in targets:
            if not isinstance(target, SimulationTarget):
                raise TypeError(f"simulations() takes SimulationTarget registrations, got {type(target).__name__}")
            if target.id in self._targets:
                raise ValueError(f"simulation target id {target.id!r} is registered twice")
            if target.simulated_user is None and simulated_user is None:
                raise ValueError(f"simulation target {target.id!r} has no simulated user; pass simulated_user=...")
            self._targets[target.id] = target
        if not self._targets:
            raise ValueError("simulations() needs at least one explicitly registered SimulationTarget")
        if simulated_user is not None and not callable(simulated_user):
            raise TypeError("simulated_user must be an async callable")
        if not isinstance(store, SimulationStore):
            raise TypeError(f"simulations(store=...) must implement SimulationStore, got {store!r}")
        if not callable(checker):
            raise TypeError("checker must be a callable (task, reply) -> bool")
        if not 1 <= max_concurrent <= MAX_CONCURRENT_CEILING:
            raise ValueError(f"max_concurrent must be between 1 and {MAX_CONCURRENT_CEILING}")
        if max_queued < 0:
            raise ValueError("max_queued must not be negative")
        if callback_timeout <= 0 or run_timeout <= 0 or shutdown_grace < 0:
            raise ValueError("timeouts must be positive")

        self.store = store
        self.max_concurrent = max_concurrent
        self.max_queued = max_queued
        self.callback_timeout = callback_timeout
        self.run_timeout = run_timeout
        self.shutdown_grace = shutdown_grace
        self._simulated_user = simulated_user
        self._checker = checker
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._semaphore: asyncio.Semaphore | None = None
        self._accepting = False
        #: Submits past the capacity check whose run is not yet live.
        self._reserved = 0
        self._admissions: set[asyncio.Task[SimulationRun]] = set()
        #: Admitted runs still holding capacity: from admission until their task ended **and**
        #: every straggler they left finished.
        self._live: set[str] = set()
        #: run id -> its execution task, while that task runs.
        self._tasks: dict[str, asyncio.Task[None]] = {}
        #: run id -> abandoned callback tasks still running.
        self._stragglers: dict[str, set[asyncio.Future[Any]]] = {}
        #: Runs currently holding a semaphore permit.
        self._holding: set[str] = set()

    # --- lookup --------------------------------------------------------------------------------

    @property
    def targets(self) -> Mapping[str, SimulationTarget]:
        return dict(self._targets)

    @property
    def accepting(self) -> bool:
        return self._accepting

    @property
    def active_runs(self) -> int:
        """Runs holding capacity (queued, playing, or waiting out a straggler)."""
        return len(self._live)

    @property
    def straggler_count(self) -> int:
        return sum(len(tasks) for tasks in self._stragglers.values())

    def describe(self) -> dict[str, Any]:
        """The target catalogue and limits. Each target carries ``available`` and, when it cannot
        run, the ``detail`` its readiness probe gave."""
        return {
            "contract": CONTRACT,
            "targets": [target.wire() for target in self._targets.values()],
            "limits": {"max_turns": MAX_TURNS, "max_concurrent": self.max_concurrent},
        }

    async def overview(self) -> dict[str, Any]:
        """``GET /api/console/simulations``: :meth:`describe` plus the ``insights`` readiness block."""
        described = self.describe()
        return {**described, "insights": await self.readiness(described["targets"])}

    async def count_runs(self) -> int:
        """How many runs the store holds now."""
        count = getattr(self.store, "count", None)
        if callable(count):
            return await count()
        return len(await self.store.recent(_READINESS_SCAN))

    async def readiness(self, targets: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """The ``ragbits.insights.v1`` readiness block (contract §4).

        ``unconfigured`` while no registered target can run (each check names the reason the
        target's probe gave) or while the service is not accepting runs; ``no_data`` when a target
        can run and nothing was run yet; ``ready`` once runs exist. Targets themselves are
        application configuration — nobody registers one from the console — so the unconfigured
        next action points the operator at the reasons, not at a form.
        """
        targets = targets if targets is not None else self.describe()["targets"]
        checks = []
        for target in targets:
            check: dict[str, Any] = {
                "id": f"target.{target['id']}",
                "label": target["title"],
                "ok": target["available"],
            }
            if not target["available"]:
                check["detail"] = target["detail"]
            checks.append(check)
        usable = sum(check["ok"] for check in checks)
        plural = "target" if len(checks) == 1 else "targets"
        if not self._accepting:
            checks.append({"id": "service", "label": "Simulation runner", "ok": False, "detail": "Not accepting runs"})
        runs = await self.count_runs() if self._accepting else 0
        if not usable or not self._accepting:
            state = "unconfigured"
            summary = (
                f"{len(targets)} {plural} registered, none can run"
                if not usable
                else "The simulation runner is not running"
            )
            action = {
                "label": "See why no target can run",
                "route": "simulations",
                "permission": "admin:simulations:read",
            }
        elif runs == 0:
            state, summary = "no_data", f"{usable} of {len(targets)} {plural} ready, no runs yet"
            action = {"label": "Start a run", "route": "simulations", "permission": "admin:simulations:run"}
        else:
            state = "ready"
            summary = f"{usable} {'target' if usable == 1 else 'targets'}, {runs} {'run' if runs == 1 else 'runs'}"
            action = {"label": "Start a run", "route": "simulations", "permission": "admin:simulations:run"}
        return {
            "contract": INSIGHTS_CONTRACT,
            "state": state,
            "summary": summary,
            "checks": checks,
            "next_action": action,
        }

    # --- lifecycle -----------------------------------------------------------------------------

    async def start(self) -> None:
        """Open the store, end what a previous process left unfinished, and start accepting runs."""
        await self.store.open()
        try:
            recovered = await self.store.recover(ERROR_RESTART, self._clock())
        except BaseException:
            await self.store.close()
            raise
        if recovered:
            logger.warning("ended %d simulation run(s) left unfinished by a previous process", recovered)
        self._semaphore = asyncio.Semaphore(self.max_concurrent)
        self._accepting = True

    async def stop(self) -> None:
        """Stop accepting, end every live run ``error``, cancel its work and close the store.

        Waits up to ``shutdown_grace`` for execution tasks and stragglers; one that ignores
        cancellation past that is logged and left behind — it can no longer write a run.
        """
        self._accepting = False
        try:
            if self._admissions:
                await asyncio.wait(set(self._admissions), timeout=self.shutdown_grace)
            for run_id in list(self._live):
                await self._finish(run_id, "error", ERROR_SHUTDOWN)
            work: set[asyncio.Future[Any]] = set(self._tasks.values())
            for tasks in self._stragglers.values():
                work |= tasks
            for task in work:
                task.cancel()
            if work:
                _, pending = await asyncio.wait(work, timeout=self.shutdown_grace)
                if pending:
                    logger.warning("%d simulation task(s) ignored cancellation at shutdown", len(pending))
        finally:
            await self.store.close()

    # --- operations ----------------------------------------------------------------------------

    async def submit(self, request: RunRequest) -> SimulationRun:
        """Accept a run: stored ``queued`` and scheduled, or refused (404, 429, 503)."""
        if not self._accepting or self._semaphore is None:
            raise SimulationError(503, "Simulations are not available")
        target = self._targets.get(request.target_id)
        if target is None:
            raise SimulationError(404, "Unknown target")
        if request.rerun_of is not None:
            await self._check_rerun(request)
        reason = target.unavailable()
        if reason is not None:
            raise SimulationError(409, f"Target is not available: {reason}")
        if len(self._live) + self._reserved >= self.max_concurrent + self.max_queued:
            raise SimulationError(429, "Too many simulations in progress")
        run = SimulationRun(
            id=uuid.uuid4().hex,
            target_id=target.id,
            scenario=request.scenario,
            max_turns=request.max_turns,
            status="queued",
            created_at=self._clock(),
            rerun_of=request.rerun_of,
        )
        # The slot is reserved synchronously (no await since the check), and the admission runs
        # shielded: cancelling this submit cannot separate the stored run from its task.
        self._reserved += 1
        admission = asyncio.ensure_future(self._admit(run, target))
        self._admissions.add(admission)
        admission.add_done_callback(self._admissions.discard)
        admission.add_done_callback(_retrieve)
        return await asyncio.shield(admission)

    async def _check_rerun(self, request: RunRequest) -> None:
        """A rerun repeats a recorded run exactly: same target, scenario snapshot and turn budget."""
        assert request.rerun_of is not None
        recorded = await self.store.get(request.rerun_of)
        if recorded is None:
            raise SimulationError(404, "Unknown run to rerun")
        if (
            recorded.target_id != request.target_id
            or recorded.max_turns != request.max_turns
            or recorded.scenario.digest() != request.scenario.digest()
        ):
            raise SimulationError(
                409, "A rerun repeats the recorded target, scenario and turn budget; start a new run to change them"
            )

    async def rerun(self, run_id: str) -> SimulationRun:
        """Start a new run from a recorded run's scenario snapshot, linked to it by ``rerun_of``."""
        recorded = await self.get(run_id)
        return await self.submit(
            RunRequest(
                target_id=recorded.target_id,
                scenario=recorded.scenario,
                max_turns=recorded.max_turns,
                rerun_of=recorded.id,
            )
        )

    async def _admit(self, run: SimulationRun, target: SimulationTarget) -> SimulationRun:
        try:
            await self.store.add(run)
        finally:
            self._reserved -= 1
        self._live.add(run.id)
        task = asyncio.create_task(self._execute(run, target), name=f"simulation-{run.id}")
        self._tasks[run.id] = task
        task.add_done_callback(lambda _: self._execution_ended(run.id))
        if not self._accepting:  # shutdown began while the run was being stored
            await self._finish(run.id, "error", ERROR_SHUTDOWN)
            task.cancel()
            raise SimulationError(503, "Simulations are not available")
        return run

    async def get(self, run_id: str) -> SimulationRun:
        if not RUN_ID_RE.fullmatch(run_id):
            raise SimulationError(404, "Unknown run")
        run = await self.store.get(run_id)
        if run is None:
            raise SimulationError(404, "Unknown run")
        return run

    async def recent(self, limit: int) -> list[SimulationRun]:
        if not 1 <= limit <= MAX_RUNS_LIMIT:
            raise SimulationError(422, f"limit must be between 1 and {MAX_RUNS_LIMIT}")
        return await self.store.recent(limit)

    async def cancel(self, run_id: str) -> SimulationRun:
        """End a live run ``cancelled`` (a finished run is returned as it is)."""
        run = await self.get(run_id)
        if run.terminal:
            return run
        ended = await self.store.finish(run_id, "cancelled", None, self._clock())
        task = self._tasks.get(run_id)
        if task is not None:
            task.cancel()
        return ended if ended is not None else run

    # --- capacity bookkeeping ------------------------------------------------------------------

    def _execution_ended(self, run_id: str) -> None:
        self._tasks.pop(run_id, None)
        self._settle(run_id)

    def _straggler_ended(self, run_id: str, task: asyncio.Future[Any]) -> None:
        _retrieve(task)
        tasks = self._stragglers.get(run_id)
        if tasks is not None:
            tasks.discard(task)
        self._settle(run_id)

    def _settle(self, run_id: str) -> None:
        """Free the run's capacity once nothing it started is still running."""
        if run_id in self._tasks or self._stragglers.get(run_id):
            return
        self._stragglers.pop(run_id, None)
        if run_id in self._holding:
            self._holding.discard(run_id)
            if self._semaphore is not None:
                self._semaphore.release()
        self._live.discard(run_id)

    def _abandon(self, run_id: str, task: asyncio.Future[Any]) -> None:
        task.cancel()
        if task.done():
            _retrieve(task)
            return
        self._stragglers.setdefault(run_id, set()).add(task)
        task.add_done_callback(lambda done: self._straggler_ended(run_id, done))

    # --- execution -----------------------------------------------------------------------------

    async def _finish(self, run_id: str, status: RunStatus, error: str | None) -> None:
        try:
            await self.store.finish(run_id, status, error, self._clock())
        except Exception:
            logger.exception("could not record the end of simulation run %s", run_id)

    async def _execute(self, run: SimulationRun, target: SimulationTarget) -> None:
        semaphore = self._semaphore
        assert semaphore is not None
        try:
            await semaphore.acquire()
            self._holding.add(run.id)  # no await between acquiring and recording the permit
            current = await self.store.mark_running(run.id)
            if current is None or current.status != "running":
                return  # cancelled (or ended by shutdown) while queued
            status, error = await self._converse(run, target)
            await self._finish(run.id, status, error)
        except asyncio.CancelledError:
            # Whoever cancelled already wrote the verdict (cancel, shutdown); this only covers a
            # cancellation from elsewhere, and loses to theirs.
            await asyncio.shield(self._finish(run.id, "cancelled", None))
            raise
        except Exception:
            logger.exception("simulation run %s failed", run.id)
            await self._finish(run.id, "error", ERROR_INTERNAL)

    async def _call(
        self, run_id: str, party: str, callback: Callable[[Any], Any], request: Any, deadline: float
    ) -> Any:
        """One callback call as an owned task, waited for with a deadline — never awaited directly."""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _Stop("error", ERROR_RUN_TIMEOUT)
        bound = min(self.callback_timeout, remaining)
        task = asyncio.ensure_future(_invoke(callback, request))
        try:
            done, _ = await asyncio.wait({task}, timeout=bound)
        except asyncio.CancelledError:
            self._abandon(run_id, task)
            raise
        if not done:
            self._abandon(run_id, task)
            raise _Stop("error", ERROR_RUN_TIMEOUT if remaining <= self.callback_timeout else f"{party} timed out")
        if task.cancelled():
            raise _Stop("error", f"{party} was cancelled")
        exc = task.exception()
        if exc is not None:
            logger.warning("simulation %s raised", party.lower(), exc_info=exc)
            raise _Stop("error", f"{party} raised {type(exc).__name__}")
        return task.result()

    async def _converse(self, run: SimulationRun, target: SimulationTarget) -> tuple[RunStatus, str | None]:
        try:
            return await self._play(run, target)
        except _Stop as stop:
            return stop.status, stop.error

    async def _play(self, run: SimulationRun, target: SimulationTarget) -> tuple[RunStatus, str | None]:
        simulated_user = target.simulated_user or self._simulated_user
        assert simulated_user is not None
        deadline = time.monotonic() + self.run_timeout
        scenario = run.scenario
        conversation_id = uuid.uuid4().hex
        user_state: dict[str, Any] = {}
        target_state: dict[str, Any] = {}
        history: list[Exchange] = []

        for task_index, task in enumerate(scenario.tasks):
            task_turn = 0
            while True:
                index = len(history)
                if index >= run.max_turns:
                    return "failed", None
                message = await self._call(
                    run.id,
                    "Simulated user",
                    simulated_user,
                    UserRequest(
                        run_id=run.id,
                        persona=scenario.persona,
                        goal=task.goal,
                        task_index=task_index,
                        task_count=len(scenario.tasks),
                        turn_index=index,
                        task_turn=task_turn,
                        history=tuple(history),
                        state=user_state,
                    ),
                    deadline,
                )
                if not isinstance(message, str) or not message.strip():
                    raise _Stop("error", "Simulated user returned no message")
                message = _clip(message.strip())

                started = time.monotonic()
                raw = await self._call(
                    run.id,
                    "Target",
                    target.respond,
                    TargetRequest(
                        run_id=run.id,
                        conversation_id=conversation_id,
                        turn_index=index,
                        message=message,
                        history=tuple(history),
                        state=target_state,
                    ),
                    deadline,
                )
                latency_ms = int((time.monotonic() - started) * 1000)
                reply = _reply(raw)
                if reply is None:
                    raise _Stop("error", "Target returned an invalid reply")

                try:
                    passed = self._checker(task, reply.text)
                except Exception:
                    logger.warning("simulation checker raised", exc_info=True)
                    raise _Stop("error", "Checker failed") from None
                if not isinstance(passed, bool):
                    raise _Stop("error", "Checker returned a non-boolean verdict")

                turn = Turn(
                    index=index,
                    task_index=task_index,
                    user=message,
                    assistant=reply.text,
                    passed=passed,
                    latency_ms=latency_ms,
                    input_tokens=reply.input_tokens,
                    output_tokens=reply.output_tokens,
                    tool_calls=[ToolCall(name=name) for name in reply.tool_calls],
                )
                if not await self.store.append_turn(run.id, turn):
                    # The run ended while this turn was in flight (a cancel); its verdict stands.
                    raise _Stop("cancelled", None)
                history.append(Exchange(user=message, assistant=reply.text))
                task_turn += 1
                if passed:
                    break
        return "passed", None
