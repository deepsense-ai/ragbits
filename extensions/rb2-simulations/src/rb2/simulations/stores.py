"""Where runs and their transcripts are kept: the store protocol and its implementations.

By default runs live in the server's embedded database (:class:`DatabaseSimulationStore`), under
the extension's own ``simulations/...`` tables, so they replicate with the rest of the record and
sit behind the same at-rest codec. Simulation results are operator diagnostics run against
operator-registered targets, not any tenant's conversations: nothing here is tenant- or
user-scoped, so a tenant erase keeps them (``Erasure.retained``). Tests and examples can also use
:class:`MemorySimulationStore`.

**Terminal is final, and the store is what makes it so.** A run is written by its background task
(turns, then its verdict), by a cancel request, and by shutdown. Every state change is therefore a
conditional write — ``mark_running`` only moves a ``queued`` run, ``append_turn`` only extends a
``running`` one, ``finish`` only ends a non-terminal one — and whichever terminal write lands first
wins; every later one gets the stored run back unchanged.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any, Protocol, TypeVar, runtime_checkable

from rb2.db import Database, KeyColumn, ModuleHandle, ReadView, Schema, WriteView

from .model import TERMINAL_STATUSES, RunStatus, Scenario, SimulationRun, Turn

T = TypeVar("T")

#: Terminal runs kept by default; older terminal runs are pruned as new runs are added.
DEFAULT_RETAIN = 200


#: The durable extension id: the disable key (`app.disable("simulations")`,
#: `RAGBITS_DISABLE_EXTENSIONS`), its database module id and the id its state is published under
#: (ADR 0256).
EXTENSION_ID = "simulations"


class StoreOwnershipError(RuntimeError):
    """This process cannot prove it is the only owner of the stored runs."""


@runtime_checkable
class SimulationStore(Protocol):
    async def open(self) -> None:
        """Acquire the store for this process. Called once, in the extension lifespan."""
        ...

    async def close(self) -> None: ...

    async def add(self, run: SimulationRun) -> None:
        """Insert a new ``queued`` run (ids are fresh ``uuid4`` hex, never reused)."""
        ...

    async def get(self, run_id: str) -> SimulationRun | None: ...

    async def recent(self, limit: int) -> list[SimulationRun]:
        """Newest first, at most ``limit``."""
        ...

    async def mark_running(self, run_id: str) -> SimulationRun | None:
        """Move a ``queued`` run to ``running``. Returns the run as stored afterwards."""
        ...

    async def append_turn(self, run_id: str, turn: Turn) -> bool:
        """Record ``turn`` if the run is still ``running``; ``False`` when it is not."""
        ...

    async def finish(
        self, run_id: str, status: RunStatus, error: str | None, finished_at: datetime
    ) -> SimulationRun | None:
        """End a non-terminal run; a terminal run is returned unchanged (first terminal wins)."""
        ...

    async def recover(self, error: str, finished_at: datetime) -> int:
        """End every non-terminal run left by a previous process with ``error``. Returns how many."""
        ...


def _check_terminal(status: str) -> None:
    if status not in TERMINAL_STATUSES:
        raise ValueError(f"finish() takes a terminal status, got {status!r}")


# --- memory --------------------------------------------------------------------------------------


class MemorySimulationStore:
    """Per-process and gone on restart — the reference store for tests and examples.

    Every method completes without awaiting anything, so each conditional write is atomic on the
    event loop. Runs are copied in and out: a caller holding a returned run cannot change the store.
    """

    def __init__(self, *, retain: int = DEFAULT_RETAIN) -> None:
        if retain < 1:
            raise ValueError("retain must be at least 1")
        self._retain = retain
        self._runs: dict[str, SimulationRun] = {}

    async def open(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def add(self, run: SimulationRun) -> None:
        if run.id in self._runs:
            raise ValueError(f"run {run.id} already exists")
        self._runs[run.id] = run.model_copy(deep=True)
        terminal = [key for key, stored in self._runs.items() if stored.terminal]
        for key in terminal[: max(0, len(terminal) - self._retain)]:
            del self._runs[key]

    async def get(self, run_id: str) -> SimulationRun | None:
        found = self._runs.get(run_id)
        return found.model_copy(deep=True) if found is not None else None

    async def recent(self, limit: int) -> list[SimulationRun]:
        return [run.model_copy(deep=True) for run in list(self._runs.values())[::-1][:limit]]

    async def mark_running(self, run_id: str) -> SimulationRun | None:
        found = self._runs.get(run_id)
        if found is None:
            return None
        if found.status == "queued":
            found = self._runs[run_id] = found.model_copy(update={"status": "running"})
        return found.model_copy(deep=True)

    async def append_turn(self, run_id: str, turn: Turn) -> bool:
        found = self._runs.get(run_id)
        if found is None or found.status != "running":
            return False
        self._runs[run_id] = found.model_copy(update={"turns": [*found.turns, turn]})
        return True

    async def finish(
        self, run_id: str, status: RunStatus, error: str | None, finished_at: datetime
    ) -> SimulationRun | None:
        _check_terminal(status)
        found = self._runs.get(run_id)
        if found is None:
            return None
        if not found.terminal:
            found = self._runs[run_id] = found.model_copy(
                update={"status": status, "error": error, "finished_at": finished_at}
            )
        return found.model_copy(deep=True)

    async def count(self) -> int:
        """How many runs the store holds (not part of the protocol; readiness reads it when present)."""
        return len(self._runs)

    async def recover(self, error: str, finished_at: datetime) -> int:
        live = [run_id for run_id, run in self._runs.items() if not run.terminal]
        for run_id in live:
            await self.finish(run_id, "error", error, finished_at)
        return len(live)


# --- rb2-db ------------------------------------------------------------------------------------

MODULE = ModuleHandle(EXTENSION_ID)
#: One row per run (everything but its turns), keyed by the run id.
RUNS = MODULE.table("runs", key=("id",))
#: The turns of a run, in order.
TURNS = MODULE.table("turns", key=("run_id", KeyColumn("idx", "int")))
#: Insertion order, newest last: ``seq -> {id}``. A derived index of ``runs.seq`` that the aggregate
#: can rebuild, so it does not replicate.
RUN_ORDER = MODULE.table("run_order", key=(KeyColumn("seq", "int"),), replicate=False)
SCHEMA = Schema(version=1, tables=[RUNS, TURNS, RUN_ORDER])


def _run_row(run: SimulationRun, seq: int) -> dict[str, Any]:
    return {
        "seq": seq,
        "target_id": run.target_id,
        "scenario": run.scenario.model_dump(mode="json"),
        "max_turns": run.max_turns,
        "status": run.status,
        "created_at": run.created_at.isoformat(),
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "error": run.error,
        "rerun_of": run.rerun_of,
    }


def _load_run(view: ReadView, run_id: str) -> SimulationRun | None:
    row = view.get(RUNS, (run_id,))
    if row is None:
        return None
    finished_at = row.get("finished_at")
    return SimulationRun(
        id=run_id,
        target_id=row["target_id"],
        scenario=Scenario.model_validate(row["scenario"]),
        max_turns=row["max_turns"],
        status=row["status"],
        created_at=datetime.fromisoformat(row["created_at"]),
        finished_at=datetime.fromisoformat(finished_at) if finished_at else None,
        turns=[Turn.model_validate(body) for _, body in view.prefix(TURNS, run_id)],
        error=row.get("error"),
        rerun_of=row.get("rerun_of"),
    )


def _drop_run(view: WriteView, run_id: str, seq: int) -> None:
    view.delete_prefix(TURNS, run_id)
    view.delete(RUN_ORDER, (seq,))
    view.delete(RUNS, (run_id,))


class DatabaseSimulationStore:
    """Runs and transcripts in the server's embedded database — the default store.

    ``simulations()`` without a ``store`` builds one with no database and binds it to the server's
    database in the extension lifespan; the extension then declares :data:`SCHEMA` so the tables
    exist before :meth:`open`. A store handed a ``db`` of its own expects that database to carry
    :data:`SCHEMA` already. Older terminal runs beyond ``retain`` are pruned as new runs are added.

    **Single-process ownership.** On start the store ends every run a previous process left
    unfinished (``recover``), which is only safe while one process owns the record. A redb or SQLite
    record is owned by one process already; a record several instances share (PostgreSQL —
    ``Database.shared_across_processes``) could hold runs another instance is still playing, so
    :meth:`open` fails closed there with :class:`StoreOwnershipError`.

    Every method is one ``Database.aread`` / ``Database.awrite`` over a synchronous body: no view is
    held across an ``await``, and every conditional write is one write transaction.
    """

    def __init__(self, db: Database | None = None, *, retain: int = DEFAULT_RETAIN) -> None:
        if retain < 1:
            raise ValueError("retain must be at least 1")
        self.db = db
        self._retain = retain

    def bind(self, db: Database) -> None:
        """Point the store at ``db`` — the extension lifespan's ``ctx.db`` for the default store."""
        self.db = db

    def _database(self) -> Database:
        if self.db is None:
            raise RuntimeError("DatabaseSimulationStore has no database; bind() it before open()")
        return self.db

    async def open(self) -> None:
        if self._database().shared_across_processes:
            raise StoreOwnershipError(
                "the server's record is shared across processes; DatabaseSimulationStore needs a "
                "single owner to recover interrupted runs — pass an explicit store to simulations()"
            )

    async def close(self) -> None:
        return None

    async def _write(self, body: Callable[[WriteView], T]) -> T:
        return await self._database().awrite(body, MODULE.module_id)

    async def _read(self, body: Callable[[ReadView], T]) -> T:
        return await self._database().aread(body)

    async def add(self, run: SimulationRun) -> None:
        def body(view: WriteView) -> None:
            if view.get(RUNS, (run.id,)) is not None:
                raise ValueError(f"run {run.id} already exists")
            last = view.last(RUN_ORDER)
            seq = last[0][0] + 1 if last is not None else 1
            view.put(RUNS, (run.id,), _run_row(run, seq))
            view.put(RUN_ORDER, (seq,), {"id": run.id})
            for turn in run.turns:
                view.put(TURNS, (run.id, turn.index), turn.model_dump(mode="json"))
            kept = 0
            for (older_seq,), entry in view.prefix(RUN_ORDER, reverse=True):
                row = view.get(RUNS, (entry["id"],))
                if row is None or row["status"] not in TERMINAL_STATUSES:
                    continue
                kept += 1
                if kept > self._retain:
                    _drop_run(view, entry["id"], older_seq)

        await self._write(body)

    async def get(self, run_id: str) -> SimulationRun | None:
        return await self._read(lambda view: _load_run(view, run_id))

    async def recent(self, limit: int) -> list[SimulationRun]:
        def body(view: ReadView) -> list[SimulationRun]:
            found = (_load_run(view, entry["id"]) for _, entry in view.prefix(RUN_ORDER, reverse=True, limit=limit))
            return [run for run in found if run is not None]

        return await self._read(body)

    async def mark_running(self, run_id: str) -> SimulationRun | None:
        def body(view: WriteView) -> SimulationRun | None:
            row = view.get(RUNS, (run_id,))
            if row is not None and row["status"] == "queued":
                view.put(RUNS, (run_id,), {**row, "status": "running"})
            return _load_run(view, run_id)

        return await self._write(body)

    async def append_turn(self, run_id: str, turn: Turn) -> bool:
        def body(view: WriteView) -> bool:
            row = view.get(RUNS, (run_id,))
            if row is None or row["status"] != "running":
                return False
            view.put(TURNS, (run_id, turn.index), turn.model_dump(mode="json"))
            return True

        return await self._write(body)

    async def finish(
        self, run_id: str, status: RunStatus, error: str | None, finished_at: datetime
    ) -> SimulationRun | None:
        _check_terminal(status)

        def body(view: WriteView) -> SimulationRun | None:
            row = view.get(RUNS, (run_id,))
            if row is not None and row["status"] not in TERMINAL_STATUSES:
                view.put(
                    RUNS,
                    (run_id,),
                    {**row, "status": status, "error": error, "finished_at": finished_at.isoformat()},
                )
            return _load_run(view, run_id)

        return await self._write(body)

    async def count(self) -> int:
        return await self._read(lambda view: sum(1 for _ in view.prefix(RUN_ORDER)))

    async def scan(self, stop: Callable[[], str | None]) -> tuple[list[SimulationRun], str | None]:
        """Every stored run, newest first, read in one transaction — for the analytics dataset.
        ``stop`` is polled between runs; a non-``None`` answer ends the scan early with that reason."""

        def body(view: ReadView) -> tuple[list[SimulationRun], str | None]:
            found: list[SimulationRun] = []
            for _, entry in view.prefix(RUN_ORDER, reverse=True):
                if (reason := stop()) is not None:
                    return found, reason
                run = _load_run(view, entry["id"])
                if run is not None:
                    found.append(run)
            return found, None

        return await self._read(body)

    async def recover(self, error: str, finished_at: datetime) -> int:
        def body(view: WriteView) -> int:
            ended = 0
            for (run_id,), row in view.prefix(RUNS):
                if row["status"] in TERMINAL_STATUSES:
                    continue
                view.put(
                    RUNS,
                    (run_id,),
                    {**row, "status": "error", "error": error, "finished_at": finished_at.isoformat()},
                )
                ended += 1
            return ended

        return await self._write(body)


__all__ = [
    "DEFAULT_RETAIN",
    "EXTENSION_ID",
    "SCHEMA",
    "DatabaseSimulationStore",
    "MemorySimulationStore",
    "SimulationStore",
    "StoreOwnershipError",
]
