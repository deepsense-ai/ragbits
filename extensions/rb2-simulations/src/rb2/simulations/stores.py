"""Where runs and their transcripts are kept: the store protocol and its implementations.

By default runs live in the server's embedded database (:class:`DatabaseSimulationStore`), under
the extension's own ``simulations/...`` tables, so they replicate with the rest of the record and
sit behind the same at-rest codec. Simulation results are operator diagnostics run against
operator-registered targets, not any tenant's conversations: nothing here is tenant- or
user-scoped, so a tenant erase keeps them (``Erasure.retained``). Two explicit alternatives stay:
a separate SQLite file (:class:`SqliteSimulationStore`, deprecated) and, for tests and examples,
memory (:class:`MemorySimulationStore`).

**Terminal is final, and the store is what makes it so.** A run is written by its background task
(turns, then its verdict), by a cancel request, and by shutdown. Every state change is therefore a
conditional write — ``mark_running`` only moves a ``queued`` run, ``append_turn`` only extends a
``running`` one, ``finish`` only ends a non-terminal one — and whichever terminal write lands first
wins; every later one gets the stored run back unchanged.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol, TypeVar, runtime_checkable

from rb2.db import Database, KeyColumn, ModuleHandle, ReadView, Schema, WriteView

from .model import TERMINAL_STATUSES, RunStatus, Scenario, SimulationRun, Turn

try:  # POSIX advisory locks; absent on Windows, where the SQLite store refuses to open.
    import fcntl
except ImportError:  # pragma: no cover - exercised only off POSIX
    fcntl = None  # ty: ignore[invalid-assignment]

logger = logging.getLogger("rb2.simulations")

#: Transcripts are sensitive: files this store creates are readable by their owner only.
FILE_MODE = 0o600
DIRECTORY_MODE = 0o700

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


# --- sqlite --------------------------------------------------------------------------------------

#: Version 2 added ``simulation_runs.rerun_of``; a version-1 file gains the column on open.
_SCHEMA_VERSION = 2
_SCHEMA = """
CREATE TABLE IF NOT EXISTS simulation_runs (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    id          TEXT NOT NULL UNIQUE,
    target_id   TEXT NOT NULL,
    scenario    TEXT NOT NULL,
    max_turns   INTEGER NOT NULL,
    status      TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    finished_at TEXT,
    error       TEXT,
    rerun_of    TEXT
);
CREATE TABLE IF NOT EXISTS simulation_turns (
    run_id TEXT NOT NULL REFERENCES simulation_runs(id) ON DELETE CASCADE,
    idx    INTEGER NOT NULL,
    body   TEXT NOT NULL,
    PRIMARY KEY (run_id, idx)
);
"""
_TERMINAL_SQL = "('passed', 'failed', 'cancelled', 'error')"
_RUN_COLUMNS = "id, target_id, scenario, max_turns, status, created_at, finished_at, error, rerun_of"


class SqliteSimulationStore:
    """Runs and transcripts in their own SQLite file, owned by exactly one process.

    **Deprecated** — kept one release for applications that pass it explicitly. Its rows sit outside
    the server's embedded database, so they are neither replicated nor covered by its at-rest codec;
    the default :class:`DatabaseSimulationStore` keeps them in the record instead.

    **Single-worker ownership.** A run's execution lives in the process that accepted it, and on
    start the store ends every run a previous process left unfinished (``recover``). Both are only
    safe if one process owns the file, so :meth:`open` takes an exclusive, non-blocking advisory
    lock on ``<path>.lock`` (``fcntl.flock``) and fails with :class:`StoreOwnershipError` when
    another process — a second uvicorn worker, a second replica on a shared volume that honours
    ``flock`` — already holds it. The lock dies with its process, so a crashed owner never wedges
    the file. Serve the simulations extension from one worker per results file.

    **Fail closed.** Without ``fcntl`` (Windows) there is no lock to take, so :meth:`open` raises
    :class:`StoreOwnershipError` rather than recover runs another process may still be playing. A
    network filesystem that accepts but does not enforce ``flock`` gives no protection either; keep
    the file on local storage.

    **Permissions.** Transcripts are sensitive. The results file, its lock file and the directory
    (when this store creates it) are created owner-only (``0600`` / ``0700``), independent of the
    process umask; SQLite gives its ``-wal`` and ``-shm`` files the main file's mode. A file or
    directory that **already exists** keeps the permissions it has — securing those is the
    deployer's job.

    **Cancellation-safe lifecycle.** Opening runs in a worker thread that cannot be interrupted. If
    the awaiting :meth:`open` is cancelled (a startup that unwinds), the thread's result is
    abandoned: whatever it acquires — the lock, the connection — is released by the thread itself
    or by the cancelled call, never kept by a store the lifecycle already gave up on.

    Calls run in a worker thread over one connection guarded by a lock; every conditional write is
    one ``BEGIN IMMEDIATE`` transaction.
    """

    def __init__(self, path: str | Path, *, retain: int = DEFAULT_RETAIN) -> None:
        if retain < 1:
            raise ValueError("retain must be at least 1")
        self.path = Path(path)
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self._retain = retain
        self._conn: sqlite3.Connection | None = None
        self._lock_file: Any = None
        self._mutex = threading.Lock()
        #: Bumped by every open attempt and every close/abandon; an open thread only installs what
        #: it acquired while its generation is still current.
        self._generation = 0

    # --- lifecycle ---

    async def open(self) -> None:
        with self._mutex:
            if self._conn is not None:
                return
            self._generation += 1
            generation = self._generation
        try:
            await asyncio.to_thread(self._open_sync, generation)
        except asyncio.CancelledError:
            self._release()
            raise

    @staticmethod
    def _create_private(path: Path) -> None:
        """Create ``path`` owner-only if it does not exist yet; an existing file is left as is."""
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, FILE_MODE)
        except FileExistsError:
            return
        os.fchmod(fd, FILE_MODE)  # the umask may have masked bits off, never on — but be explicit
        os.close(fd)

    def _open_sync(self, generation: int) -> None:
        if fcntl is None:
            raise StoreOwnershipError(
                f"cannot lock simulation results file {self.path} on this platform; "
                "refusing to open it without single-process ownership"
            )
        if not self.path.parent.exists():
            self.path.parent.mkdir(mode=DIRECTORY_MODE, parents=True, exist_ok=True)
        self._create_private(self.lock_path)
        lock_file = open(self.lock_path, "r+")  # noqa: SIM115 - held open for the lock's lifetime
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            lock_file.close()
            raise StoreOwnershipError(
                f"simulation results file {self.path} is owned by another process; "
                "serve the simulations extension from a single worker"
            ) from exc
        try:
            self._create_private(self.path)
            conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA foreign_keys = ON")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > _SCHEMA_VERSION:
                conn.close()
                raise RuntimeError(
                    f"simulation results file {self.path} has schema version {version}; "
                    f"this build understands up to {_SCHEMA_VERSION}"
                )
            conn.executescript(_SCHEMA)
            columns = {row[1] for row in conn.execute("PRAGMA table_info(simulation_runs)")}
            if "rerun_of" not in columns:  # a version-1 file
                conn.execute("ALTER TABLE simulation_runs ADD COLUMN rerun_of TEXT")
            conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
        except BaseException:
            lock_file.close()
            raise
        with self._mutex:
            if generation == self._generation and self._conn is None:
                self._conn, self._lock_file = conn, lock_file
                return
        # Abandoned while opening (the awaiting open() was cancelled, or close() ran): give back
        # everything this thread acquired.
        conn.close()
        lock_file.close()

    async def close(self) -> None:
        # Synchronous on purpose: closing a connection and a file is quick, and there is no await
        # for a cancellation to land in between releasing the lock and forgetting it.
        self._release()

    def _release(self) -> None:
        """Abandon any open in flight and release the connection and the lock, if held."""
        with self._mutex:
            self._generation += 1
            conn, lock_file = self._conn, self._lock_file
            self._conn = self._lock_file = None
            if conn is not None:
                conn.close()
            if lock_file is not None:
                lock_file.close()  # releases the flock

    @property
    def is_open(self) -> bool:
        return self._conn is not None

    # --- plumbing ---

    async def _run(self, body: Callable[[sqlite3.Connection], T], *, write: bool = False) -> T:
        def perform() -> T:
            return self._run_sync(body, write)

        return await asyncio.to_thread(perform)

    def _run_sync(self, body: Callable[[sqlite3.Connection], T], write: bool) -> T:
        with self._mutex:
            conn = self._conn
            if conn is None:
                raise RuntimeError("SqliteSimulationStore is not open")
            if not write:
                return body(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                result = body(conn)
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
            return result

    @staticmethod
    def _load(conn: sqlite3.Connection, row: tuple[Any, ...]) -> SimulationRun:
        run_id, target_id, scenario, max_turns, status, created_at, finished_at, error, rerun_of = row
        turns = [
            Turn.model_validate_json(body)
            for (body,) in conn.execute("SELECT body FROM simulation_turns WHERE run_id = ? ORDER BY idx", (run_id,))
        ]
        return SimulationRun(
            id=run_id,
            target_id=target_id,
            scenario=Scenario.model_validate_json(scenario),
            max_turns=max_turns,
            status=status,
            created_at=datetime.fromisoformat(created_at),
            finished_at=datetime.fromisoformat(finished_at) if finished_at else None,
            turns=turns,
            error=error,
            rerun_of=rerun_of,
        )

    @classmethod
    def _get(cls, conn: sqlite3.Connection, run_id: str) -> SimulationRun | None:
        row = conn.execute(f"SELECT {_RUN_COLUMNS} FROM simulation_runs WHERE id = ?", (run_id,)).fetchone()
        return cls._load(conn, row) if row is not None else None

    # --- protocol ---

    async def add(self, run: SimulationRun) -> None:
        def body(conn: sqlite3.Connection) -> None:
            conn.execute(
                f"INSERT INTO simulation_runs ({_RUN_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run.id,
                    run.target_id,
                    run.scenario.model_dump_json(),
                    run.max_turns,
                    run.status,
                    run.created_at.isoformat(),
                    run.finished_at.isoformat() if run.finished_at else None,
                    run.error,
                    run.rerun_of,
                ),
            )
            for turn in run.turns:
                conn.execute(
                    "INSERT INTO simulation_turns (run_id, idx, body) VALUES (?, ?, ?)",
                    (run.id, turn.index, turn.model_dump_json()),
                )
            conn.execute(
                f"""DELETE FROM simulation_runs WHERE seq IN (
                        SELECT seq FROM simulation_runs WHERE status IN {_TERMINAL_SQL}
                        ORDER BY seq DESC LIMIT -1 OFFSET ?)""",
                (self._retain,),
            )

        await self._run(body, write=True)

    async def get(self, run_id: str) -> SimulationRun | None:
        return await self._run(lambda conn: self._get(conn, run_id))

    async def recent(self, limit: int) -> list[SimulationRun]:
        def body(conn: sqlite3.Connection) -> list[SimulationRun]:
            rows = conn.execute(
                f"SELECT {_RUN_COLUMNS} FROM simulation_runs ORDER BY seq DESC LIMIT ?", (limit,)
            ).fetchall()
            return [self._load(conn, row) for row in rows]

        return await self._run(body)

    async def mark_running(self, run_id: str) -> SimulationRun | None:
        def body(conn: sqlite3.Connection) -> SimulationRun | None:
            conn.execute("UPDATE simulation_runs SET status = 'running' WHERE id = ? AND status = 'queued'", (run_id,))
            return self._get(conn, run_id)

        return await self._run(body, write=True)

    async def append_turn(self, run_id: str, turn: Turn) -> bool:
        def body(conn: sqlite3.Connection) -> bool:
            cursor = conn.execute(
                """INSERT INTO simulation_turns (run_id, idx, body)
                   SELECT id, ?, ? FROM simulation_runs WHERE id = ? AND status = 'running'""",
                (turn.index, turn.model_dump_json(), run_id),
            )
            return cursor.rowcount == 1

        return await self._run(body, write=True)

    async def finish(
        self, run_id: str, status: RunStatus, error: str | None, finished_at: datetime
    ) -> SimulationRun | None:
        _check_terminal(status)

        def body(conn: sqlite3.Connection) -> SimulationRun | None:
            conn.execute(
                f"""UPDATE simulation_runs SET status = ?, error = ?, finished_at = ?
                    WHERE id = ? AND status NOT IN {_TERMINAL_SQL}""",
                (status, error, finished_at.isoformat(), run_id),
            )
            return self._get(conn, run_id)

        return await self._run(body, write=True)

    async def count(self) -> int:
        return await self._run(lambda conn: conn.execute("SELECT COUNT(*) FROM simulation_runs").fetchone()[0])

    async def recover(self, error: str, finished_at: datetime) -> int:
        def body(conn: sqlite3.Connection) -> int:
            cursor = conn.execute(
                f"""UPDATE simulation_runs SET status = 'error', error = ?, finished_at = ?
                    WHERE status NOT IN {_TERMINAL_SQL}""",
                (error, finished_at.isoformat()),
            )
            return cursor.rowcount

        return await self._run(body, write=True)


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
    "SqliteSimulationStore",
    "StoreOwnershipError",
]
