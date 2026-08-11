"""The Python face of one redb database file: views, namespaces, and the write discipline.

One process owns one file (redb takes an OS file lock; a second opener fails — see
:class:`DatabaseLockedError`). Tables are named ``"<module_id>/<table>"``: a module (the core,
or a serve extension) writes only under its own prefix and may read every module's tables.
Enforcement lives here, in :class:`WriteView` — it is a guard against accidental coupling, not
a security boundary; extensions are in-process trusted code.

The write discipline (constitutional for the serving layer):

- redb has ONE writer at a time. A write transaction is opened, used, and committed within a
  single synchronous call frame — usually a worker thread via ``asyncio.to_thread``. **Never
  hold a WriteView across an ``await`` or any agent/network I/O**: it would stall every other
  writer in the process for an unbounded time.
- Reads are MVCC snapshots: never block, never blocked.
- Async callers go through :meth:`Database.awrite` / :meth:`Database.aread`, which run a sync
  function on a worker thread. The per-loop writer gate queues writers fairly on the event
  loop instead of parking threads inside Rust.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

from . import keys, values
from ._native import Database as _NativeDatabase
from ._native import StorageError

logger = logging.getLogger("rb2.db")

T = TypeVar("T")

#: A write transaction outliving this is a bug (writer held across I/O); log loudly.
SLOW_WRITE_TXN_SECONDS = 1.0

#: Mode for the database file and the directory holding it. One file now holds every
#: conversation, message, agent-memory payload and blob for this server; with a database *server*
#: gone, POSIX file permissions are the whole of its at-rest access control, so they are set
#: explicitly rather than left to the process umask (which yields a world-readable 0644).
DB_FILE_MODE = 0o600
DB_DIR_MODE = 0o700


class DatabaseLockedError(RuntimeError):
    """The redb file is exclusively owned by another process."""


class NamespaceViolationError(RuntimeError):
    """A module tried to write outside its own table namespace."""


@dataclass(frozen=True)
class TableRef:
    """Identity of one table: the owning module and the bare table name."""

    module_id: str
    name: str

    @property
    def full(self) -> str:
        return f"{self.module_id}/{self.name}"


def _full_name(table: TableRef | str) -> str:
    return table.full if isinstance(table, TableRef) else table


def _owner(table: TableRef | str) -> str:
    if isinstance(table, TableRef):
        return table.module_id
    return table.split("/", 1)[0]


class ReadView:
    """Read access to every table, over one transaction (a consistent MVCC snapshot when the
    underlying transaction is a read transaction)."""

    def __init__(self, txn: Any) -> None:
        self._txn = txn

    def get(self, table: TableRef | str, key: tuple) -> dict | None:
        raw = self._txn.get(_full_name(table), keys.pack_key(*key))
        return None if raw is None else values.loads(raw)

    def range(
        self,
        table: TableRef | str,
        *,
        lo: bytes | None = None,
        hi: bytes | None = None,
        reverse: bool = False,
        limit: int | None = None,
    ) -> list[tuple[tuple, dict]]:
        pairs = self._txn.range(_full_name(table), lo, hi, reverse, limit)
        return [(keys.unpack_key(k), values.loads(v)) for k, v in pairs]

    def prefix(
        self,
        table: TableRef | str,
        *parts: keys.KeyPart,
        reverse: bool = False,
        limit: int | None = None,
    ) -> list[tuple[tuple, dict]]:
        """All rows whose key extends ``parts`` (the ``WHERE key-prefix ORDER BY key`` scan)."""
        if parts:
            lo, hi = keys.prefix_range(*parts)
        else:
            lo = hi = None
        return self.range(table, lo=lo, hi=hi, reverse=reverse, limit=limit)

    def last(self, table: TableRef | str, *parts: keys.KeyPart) -> tuple[tuple, dict] | None:
        """The greatest-keyed row under a prefix — what replaces ``SELECT MAX(...)``."""
        rows = self.prefix(table, *parts, reverse=True, limit=1)
        return rows[0] if rows else None

    def tables(self) -> list[str]:
        """Every table the *file* actually holds, ``"<module_id>/<table>"``, sorted.

        Discovery, not declaration: a :class:`~rb2.db.Schema` says what a build expects, this
        says what is on disk — including a table left behind by a module that is no longer
        installed. What an inspection tool needs, and the replacement for ``\\dt``.
        """
        return sorted(self._txn.list_tables())

    def count(self, table: TableRef | str) -> int:
        """Rows in the table, from its metadata rather than a scan — safe on a table too large
        to read. Replaces ``SELECT count(*)``."""
        return self._txn.len(_full_name(table))


class WriteView(ReadView):
    """Read everything, write only the scoped module's tables.

    ``module_id=None`` is the unrestricted infrastructure view (schema application, tenant
    erasure, tests) — store code must always use a scoped view.
    """

    def __init__(self, txn: Any, module_id: str | None = None) -> None:
        super().__init__(txn)
        self.module_id = module_id

    def scoped(self, module_id: str) -> WriteView:
        """The same transaction, re-scoped for another module (extension ``in_commit`` hooks)."""
        return WriteView(self._txn, module_id)

    def _check(self, table: TableRef | str) -> str:
        owner = _owner(table)
        if self.module_id is not None and owner != self.module_id:
            raise NamespaceViolationError(
                f"module {self.module_id!r} may not write table {_full_name(table)!r} — "
                "modules write only their own namespace and read the rest"
            )
        return _full_name(table)

    def put(self, table: TableRef | str, key: tuple, value: dict) -> None:
        self._txn.put(self._check(table), keys.pack_key(*key), values.dumps(value))

    def delete(self, table: TableRef | str, key: tuple) -> bool:
        return self._txn.delete(self._check(table), keys.pack_key(*key))

    def delete_prefix(self, table: TableRef | str, *parts: keys.KeyPart) -> int:
        """Delete every row whose key extends ``parts``; returns the count."""
        name = self._check(table)
        if parts:
            lo, hi = keys.prefix_range(*parts)
        else:
            lo = hi = None
        return self._txn.delete_range(name, lo, hi)

    def create_table(self, table: TableRef | str) -> None:
        """DDL: opening a table in a write transaction creates it."""
        self._txn.open_table(self._check(table))


class ModuleHandle:
    """What one module holds: its identity plus table-name minting."""

    def __init__(self, module_id: str) -> None:
        if "/" in module_id or not module_id:
            raise ValueError(f"invalid module id {module_id!r}")
        self.module_id = module_id

    def table(self, name: str) -> TableRef:
        return TableRef(self.module_id, name)


def _claim_private_file(path: Path) -> None:
    """Ensure the database file is owner-only before redb writes a byte into it.

    Policy, so it lives here rather than in the Rust binding (which stays mechanism-only). Two
    cases:

    - **missing** — create it empty with :data:`DB_FILE_MODE`, then let redb open it.
      ``redb::Database::create`` initializes a zero-length existing file as a fresh database, so
      this costs nothing and leaves no window in which the file exists world-readable.
    - **present with group/other bits** — tighten and say so. Files created before this (or under
      a loose umask) would otherwise stay readable by every account on the host forever, and the
      one moment an operator can act on that is at boot.

    Owner bits are preserved as-is; only group and other are stripped. No-op off POSIX, where
    there is no mode to set.
    """
    if os.name != "posix":
        return
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, DB_FILE_MODE))
    except FileExistsError:
        mode = path.stat().st_mode & 0o777
        if mode & 0o077:
            os.chmod(path, mode & 0o700)
            logger.warning(
                "tightened %s from %o to %o — it holds every conversation, message and "
                "agent-memory payload for this server, and was readable beyond its owner",
                path,
                mode,
                mode & 0o700,
            )


class Database:
    """One open redb file. Thread-safe; hand it around freely — views are cheap."""

    def __init__(self, native: Any, path: Path) -> None:
        self._native = native
        self.path = path
        # asyncio primitives bind to the loop they first wait on; a long-lived Database can
        # legitimately serve many consecutive loops (test sessions), so key them per loop,
        # weakly so dead loops don't accumulate. Same pattern the old psycopg conn_lock used.
        self._loop_state: weakref.WeakKeyDictionary[Any, dict[str, Any]] = weakref.WeakKeyDictionary()
        self._loop_state_guard = threading.Lock()

    @classmethod
    def open(cls, path: str | Path) -> Database:
        path = Path(path)
        path.parent.mkdir(parents=True, mode=DB_DIR_MODE, exist_ok=True)
        _claim_private_file(path)
        try:
            return cls(_NativeDatabase.open(str(path)), path)
        except StorageError as exc:
            message = str(exc)
            if "lock" in message.lower() or "already open" in message.lower():
                raise DatabaseLockedError(
                    f"another server owns this agent's database ({path}); stop it before starting a second one"
                ) from exc
            raise

    # -- sync (worker-thread) access ---------------------------------------------------------

    @contextmanager
    def read(self) -> Iterator[ReadView]:
        """A consistent MVCC snapshot. Safe from any thread; never blocks."""
        txn = self._native.begin_read()
        try:
            yield ReadView(txn)
        finally:
            txn.close()

    @contextmanager
    def write_sync(self, module_id: str | None = None) -> Iterator[WriteView]:
        """The exclusive write transaction: commit on clean exit, abort on exception.

        Must be entered and exited within one synchronous call frame — never across an
        ``await``. Blocks (GIL released) until the write slot frees.
        """
        started = time.monotonic()
        txn = self._native.begin_write()
        try:
            yield WriteView(txn, module_id)
        except BaseException:
            txn.abort()
            raise
        else:
            txn.commit()
        finally:
            elapsed = time.monotonic() - started
            if elapsed > SLOW_WRITE_TXN_SECONDS:
                logger.warning(
                    "write transaction held for %.2fs (path=%s) — a writer this slow blocks "
                    "every other write in the process; check for I/O inside the transaction",
                    elapsed,
                    self.path,
                )

    # -- async access ------------------------------------------------------------------------

    def _state(self) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        with self._loop_state_guard:
            state = self._loop_state.get(loop)
            if state is None:
                state = {"write_gate": asyncio.Lock()}
                self._loop_state[loop] = state
            return state

    async def awrite(self, fn: Callable[[WriteView], T], module_id: str | None = None) -> T:
        """Run ``fn(view)`` inside one write transaction on a worker thread.

        The per-loop gate queues concurrent writers on the event loop (fair, cancellable)
        instead of stacking blocked threads inside Rust.
        """
        async with self._state()["write_gate"]:

            def run() -> T:
                with self.write_sync(module_id) as view:
                    return fn(view)

            return await asyncio.to_thread(run)

    async def aread(self, fn: Callable[[ReadView], T]) -> T:
        """Run ``fn(view)`` over one read snapshot on a worker thread."""

        def run() -> T:
            with self.read() as view:
                return fn(view)

        return await asyncio.to_thread(run)

    def compact(self) -> bool:
        return self._native.compact()
