"""Where runs and their transcripts are kept: the store protocol and its two implementations.

Simulation results are operator diagnostics, not conversation content, so they live **outside** the
server's embedded database: in a separate SQLite file (:class:`SqliteSimulationStore`) or, for
tests and examples, in memory (:class:`MemorySimulationStore`). Nothing here is tenant- or
user-scoped and nothing is replicated.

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


class StoreOwnershipError(RuntimeError):
    """This process cannot prove it is the only owner of the results file."""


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

    async def recover(self, error: str, finished_at: datetime) -> int:
        live = [run_id for run_id, run in self._runs.items() if not run.terminal]
        for run_id in live:
            await self.finish(run_id, "error", error, finished_at)
        return len(live)


# --- sqlite --------------------------------------------------------------------------------------

_SCHEMA_VERSION = 1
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
    error       TEXT
);
CREATE TABLE IF NOT EXISTS simulation_turns (
    run_id TEXT NOT NULL REFERENCES simulation_runs(id) ON DELETE CASCADE,
    idx    INTEGER NOT NULL,
    body   TEXT NOT NULL,
    PRIMARY KEY (run_id, idx)
);
"""
_TERMINAL_SQL = "('passed', 'failed', 'cancelled', 'error')"
_RUN_COLUMNS = "id, target_id, scenario, max_turns, status, created_at, finished_at, error"


class SqliteSimulationStore:
    """Runs and transcripts in their own SQLite file, owned by exactly one process.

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
        run_id, target_id, scenario, max_turns, status, created_at, finished_at, error = row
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
        )

    @classmethod
    def _get(cls, conn: sqlite3.Connection, run_id: str) -> SimulationRun | None:
        row = conn.execute(f"SELECT {_RUN_COLUMNS} FROM simulation_runs WHERE id = ?", (run_id,)).fetchone()
        return cls._load(conn, row) if row is not None else None

    # --- protocol ---

    async def add(self, run: SimulationRun) -> None:
        def body(conn: sqlite3.Connection) -> None:
            conn.execute(
                f"INSERT INTO simulation_runs ({_RUN_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run.id,
                    run.target_id,
                    run.scenario.model_dump_json(),
                    run.max_turns,
                    run.status,
                    run.created_at.isoformat(),
                    run.finished_at.isoformat() if run.finished_at else None,
                    run.error,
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

    async def recover(self, error: str, finished_at: datetime) -> int:
        def body(conn: sqlite3.Connection) -> int:
            cursor = conn.execute(
                f"""UPDATE simulation_runs SET status = 'error', error = ?, finished_at = ?
                    WHERE status NOT IN {_TERMINAL_SQL}""",
                (error, finished_at.isoformat()),
            )
            return cursor.rowcount

        return await self._run(body, write=True)


__all__ = [
    "DEFAULT_RETAIN",
    "MemorySimulationStore",
    "SimulationStore",
    "SqliteSimulationStore",
    "StoreOwnershipError",
]
