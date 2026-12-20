"""The Python face of one redb database file: views, namespaces, and the write discipline.

One process owns one file (redb takes an OS file lock, the SQLite backend a sidecar lock; a
second opener fails — see :class:`DatabaseLockedError`). Tables are named ``"<module_id>/<table>"``: a module (the core,
or a serve extension) writes only under its own prefix and may read every module's tables.
Enforcement lives here, in :class:`WriteView` — it is a guard against accidental coupling, not
a security boundary; extensions are in-process trusted code.

The write discipline (fundamental to the serving layer):

- redb has ONE writer at a time. A write transaction is opened, used, and committed within a
  single synchronous call frame — usually a worker thread in the loop's executor. **Never
  hold a WriteView across an ``await`` or any agent/network I/O**: it would stall every other
  writer in the process for an unbounded time.
- Reads are MVCC snapshots: never block, never blocked.
- Async callers go through :meth:`Database.awrite` / :meth:`Database.aread`, which run a sync
  function on a worker thread. The per-loop writer gate queues writers fairly on the event
  loop instead of parking threads inside Rust.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from . import keys, observe, values
from ._native import Database as _NativeDatabase
from ._native import StorageError
from .claims import ConversationClaim
from .tables import KeyColumn, TableRef, TableSpec
from .values import ValueCodec

if TYPE_CHECKING:
    from .sqlite import SqliteOptions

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


def _check_callback(fn: Callable[..., Any], method: str) -> None:
    if inspect.iscoroutinefunction(fn) or inspect.isasyncgenfunction(fn) or inspect.isgeneratorfunction(fn):
        raise TypeError(f"Database.{method} requires a synchronous callback that finishes inside the transaction")


def _sync_result(result: T) -> T:
    if inspect.isawaitable(result) or inspect.isasyncgen(result) or inspect.isgenerator(result):
        if inspect.iscoroutine(result) or inspect.isgenerator(result):
            result.close()
        raise TypeError("Database callbacks must be synchronous and must not return an awaitable or generator")
    return result


class DatabaseLockedError(RuntimeError):
    """The redb file is exclusively owned by another process."""


class NamespaceViolationError(RuntimeError):
    """A module tried to write outside its own table namespace."""


def _full_name(table: TableRef | str) -> str:
    return table.full if isinstance(table, TableRef) else table


def _owner(table: TableRef | str) -> str:
    if isinstance(table, TableRef):
        return table.module_id
    return table.split("/", 1)[0]


@dataclass(frozen=True)
class Context:
    """What the writer of a transaction knows about the scope of its writes.

    Handed to :meth:`Database.write_sync` as ``replicate=Context(...)`` and passed through to the
    installed :attr:`Database.outbox_writer`, which turns the transaction's change journal into
    its outbox envelope. ``kind`` is ``"turn"`` for the one transaction of ``HistoryStore.turn()``
    and ``"change"`` for everything else; a change names its ``conversation_id`` when the writer
    has one (carried on the envelope, never lease-checked) and ``None`` otherwise.
    """

    tenant: str | None = None
    conversation_id: str | None = None
    kind: str = "change"


#: ``writer(txn, journal, context)`` — installed once by the history layer; called inside every
#: write transaction that recorded at least one replicating change, with an **unrestricted** view
#: of the same transaction, right before commit. Must not do I/O.
OutboxWriter = Callable[["WriteView", "ChangeJournal", Context], None]


class ChangeJournal:
    """The rows one write transaction wrote to **replicating** tables.

    Attached to every :class:`WriteView` once a schema is applied (and carried through
    :meth:`WriteView.scoped`, so an extension's ``in_commit`` writes are captured too), it
    records every ``put`` as ``(table, key, value)`` and every delete as ``(table, key, None)``
    for tables in ``replicating`` — the full names :func:`~rb2.db.apply_schemas` collected from
    every module's declarations. Writes to tables that opt out (derived indexes, nonces) are not
    recorded. The recorder is what lets a transaction's outbox row be derived from what it
    actually wrote, rather than hand-listed per table.

    ``replicating=None`` means no schema has been applied to the database; nothing is recorded.
    """

    def __init__(self, replicating: frozenset[str] | None) -> None:
        self.replicating = replicating
        self.changes: list[tuple[str, tuple, dict | None]] = []

    def record(self, table: str, key: tuple, value: dict | None) -> None:
        if self.replicating is not None and table in self.replicating:
            self.changes.append((table, key, value))

    def __len__(self) -> int:
        return len(self.changes)


class ReadView:
    """Read access to every table, over one transaction (a consistent MVCC snapshot when the
    underlying transaction is a read transaction)."""

    def __init__(self, txn: Any, *, codec: ValueCodec | None = None) -> None:
        self._txn = txn
        self._codec = codec

    def get(self, table: TableRef | str, key: tuple) -> dict | None:
        name, packed = _full_name(table), keys.pack_key(*key)
        raw = self._txn.get(name, packed)
        return None if raw is None else self._decode(name, packed, raw)

    def _decode(self, name: str, packed: bytes, raw: bytes) -> dict:
        if self._codec is not None:
            raw = self._codec.decode(name, packed, raw)
        return values.loads(raw)

    def range(
        self,
        table: TableRef | str,
        *,
        lo: bytes | None = None,
        hi: bytes | None = None,
        reverse: bool = False,
        limit: int | None = None,
    ) -> list[tuple[tuple, dict]]:
        if limit is not None:
            if limit < 0:
                raise ValueError("limit must be nonnegative")
            if limit == 0:
                return []
        pairs = self._txn.range(_full_name(table), lo, hi, reverse, limit)
        return [(keys.unpack_key(k), self._decode(_full_name(table), k, v)) for k, v in pairs]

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

    def __init__(
        self,
        txn: Any,
        module_id: str | None = None,
        journal: ChangeJournal | None = None,
        *,
        codec: ValueCodec | None = None,
    ) -> None:
        super().__init__(txn, codec=codec)
        self.module_id = module_id
        #: Records replicating writes for the outbox; ``None`` on a
        #: ``replicate=False`` transaction or before any schema is applied.
        self.journal = journal

    def scoped(self, module_id: str) -> WriteView:
        """The same transaction (and change journal), re-scoped for another module (extension
        ``in_commit`` hooks)."""
        return WriteView(self._txn, module_id, self.journal, codec=self._codec)

    def read_only(self) -> ReadView:
        """The same transaction as a plain :class:`ReadView` — what a hook that must only read
        is handed inside a write transaction, so it sees uncommitted rows but can write none."""
        return ReadView(self._txn, codec=self._codec)

    def _check(self, table: TableRef | str) -> str:
        owner = _owner(table)
        if self.module_id is not None and owner != self.module_id:
            raise NamespaceViolationError(
                f"module {self.module_id!r} may not write table {_full_name(table)!r} — "
                "modules write only their own namespace and read the rest"
            )
        return _full_name(table)

    def put(self, table: TableRef | str, key: tuple, value: dict) -> None:
        name = self._check(table)
        packed, raw = keys.pack_key(*key), values.dumps(value)
        # A caller may reuse or mutate nested fields before commit. Capture the row
        # as readers will see it, before the codec transforms it for storage.
        journal = self.journal
        snapshot = None
        if journal is not None and journal.replicating is not None and name in journal.replicating:
            snapshot = values.loads(raw)
        if self._codec is not None:
            raw = self._codec.encode(name, packed, raw)
        self._txn.put(name, packed, raw)
        if journal is not None and snapshot is not None:
            journal.record(name, tuple(key), snapshot)

    def delete(self, table: TableRef | str, key: tuple) -> bool:
        name = self._check(table)
        deleted = self._txn.delete(name, keys.pack_key(*key))
        if deleted and self.journal is not None:
            self.journal.record(name, tuple(key), None)
        return deleted

    def delete_prefix(self, table: TableRef | str, *parts: keys.KeyPart) -> int:
        """Delete every row whose key extends ``parts``; returns the count."""
        name = self._check(table)
        if parts:
            lo, hi = keys.prefix_range(*parts)
        else:
            lo = hi = None
        if self.journal is not None and self.journal.replicating is not None and name in self.journal.replicating:
            # A journaled delete must name each key it removed, so read them first.
            for packed, _ in self._txn.range(name, lo, hi, False, None):
                self.journal.record(name, keys.unpack_key(packed), None)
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

    def table(
        self,
        name: str,
        *,
        key: tuple[KeyColumn | str, ...] | None = None,
        replicate: bool = True,
    ) -> TableRef:
        """Mint a ref; with ``key`` it is also the table's declaration (see :class:`TableSpec`).

        A module declares each of its tables once, here, with its key columns in key order and
        ``replicate=False`` only for a derived index or a single-use nonce table; the refs then
        go straight into its :class:`~rb2.db.Schema`. Without ``key`` the ref is identity only —
        for reading another module's table, or for tests.
        """
        spec = None if key is None else TableSpec(name, key, replicate=replicate)
        return TableRef(self.module_id, name, spec)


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


def _submit_worker(run: Callable[[], T]) -> asyncio.Future[T]:
    # asyncio.run() cancels every Task on shutdown, including a shielded to_thread Task.
    # Keep the executor Future directly so its result still tracks the actual worker.
    return asyncio.get_running_loop().run_in_executor(None, copy_context().run, run)


async def _joined_write(run: Callable[[], T]) -> T:
    """``run()`` on a worker thread, joined even when the caller is cancelled.

    Cancelling ``to_thread`` abandons the thread, not its transaction: the caller would release
    the write gate or close the database while the worker still holds a transaction, and closing
    under a live transaction deadlocks. So cancellation, repeated or not, waits for ``run()`` to
    return before it propagates.
    """
    task = _submit_worker(run)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                # Wait for completion without propagating a late worker failure over cancellation.
                await asyncio.wait({task})
            except asyncio.CancelledError:
                continue
        if not task.cancelled():
            task.exception()  # retrieved: the caller sees the cancellation, not this
        raise


@dataclass
class _WriteScope:
    # Copies of this context can outlive the transaction, e.g. a scheduled notification.
    active: bool = True


class Database:
    """One open redb file. Thread-safe; hand it around freely — views are cheap."""

    def __init__(self, native: Any, path: Path, *, codec: ValueCodec | None = None) -> None:
        self._native = native
        self._codec = codec
        self.path = path
        # A contended asyncio.Lock retains its loop. Keep the lock itself weak, so only
        # active writers and waiters keep the gate (and the loop) alive.
        self._gates: weakref.WeakValueDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._gates_guard = threading.Lock()
        self._writing: ContextVar[_WriteScope | None] = ContextVar("ragbits_writing", default=None)
        #: Full names of every replicating table, set by :func:`~rb2.db.apply_schemas` from the
        #: modules' declarations; ``None`` until a schema has been applied. What a
        #: :class:`ChangeJournal` filters on.
        self.replicating: frozenset[str] | None = None
        #: Every declared table's spec by full name, set alongside ``replicating`` — what an outbox
        #: writer needs to read a journaled key by column name.
        self.specs: dict[str, TableSpec] = {}
        #: The outbox writer, installed once by the history layer at boot. Until
        #: one is installed, journaled changes commit without an outbox row (a database opened
        #: by a tool, or before the history layer is up).
        self.outbox_writer: OutboxWriter | None = None
        #: Called after a write transaction that carried a journal with changes has committed
        #: (the commit, not a clock, triggers the replication drain). Runs on the
        #: committing thread after the transaction ends. Keep hooks short and avoid
        #: triggering another journalled commit recursively.
        self._commit_hooks: list[Callable[[ChangeJournal], None]] = []
        self._claim: ContextVar[ConversationClaim | None] = ContextVar("ragbits_conversation_claim", default=None)
        self._claimed: set[tuple[str, str]] = set()
        self._claims_guard = threading.Lock()

    @property
    def shared_across_processes(self) -> bool:
        """Whether other processes may be writing this same record store right now — a PostgreSQL
        schema several instances share. A redb or SQLite file is owned by one process, so anything one
        process keeps in memory about its own turns is the whole truth there and not here."""
        return bool(getattr(self._native, "shared_across_processes", False))

    @classmethod
    def open(cls, path: str | Path, *, codec: ValueCodec | None = None) -> Database:
        path = Path(path)
        path.parent.mkdir(parents=True, mode=DB_DIR_MODE, exist_ok=True)
        _claim_private_file(path)
        try:
            return cls(_NativeDatabase.open(str(path)), path, codec=codec)
        except StorageError as exc:
            message = str(exc)
            if "lock" in message.lower() or "already open" in message.lower():
                raise DatabaseLockedError(
                    f"another server owns this agent's database ({path}); stop it before starting a second one"
                ) from exc
            raise

    @classmethod
    def open_postgres(
        cls,
        dsn: str,
        *,
        schema: str = "ragbits",
        codec: ValueCodec | None = None,
        read_only: bool = False,
        **budget: Any,
    ) -> Database:
        """Open the optional PostgreSQL backend (install ``rb2-db[postgres]``).

        ``read_only=True`` skips bootstrap DDL and refuses writes and conversation
        claims. The destination must already exist.
        ``budget`` is the connection budget, forwarded to
        :class:`~rb2.db.postgres.PostgresBackend`: ``pool_size`` (record transactions),
        ``max_claims`` (leased claim sessions), ``acquire_timeout`` and ``max_idle_seconds``.
        The process holds at most ``pool_size + max_claims`` connections.
        The diagnostic path deliberately omits the DSN, which may contain credentials.
        """
        from .postgres import PostgresBackend

        return cls(PostgresBackend(dsn, schema, read_only=read_only, **budget), Path(f"postgres/{schema}"), codec=codec)

    @classmethod
    def open_sqlite(
        cls, path: str | Path, *, codec: ValueCodec | None = None, options: SqliteOptions | None = None
    ) -> Database:
        """Open the SQLite record backend: one local file, one trusted host owner.

        The file (and its directory) is created owner-only exactly as a redb file is. The
        opener takes exclusive ownership for as long as the handle is open; a second owner —
        another process or another handle in this one — is refused with
        :class:`DatabaseLockedError`, naming the current owner when the file records one.
        ``options.read_only`` opens an inspection handle instead, which does not own the file,
        refuses writes and claims, and never creates a database. A path that holds a redb file
        (or anything that is not SQLite) is refused rather than reinterpreted; import it into a
        new path instead. See :mod:`rb2.db.sqlite` for the semantics.
        """
        from .sqlite import DatabaseOwnedError, SqliteBackend, SqliteOptions, read_owner_info

        options = options or SqliteOptions()
        path = Path(path)
        if not options.read_only:
            path.parent.mkdir(parents=True, mode=DB_DIR_MODE, exist_ok=True)
            _claim_private_file(path)
        try:
            backend = SqliteBackend(path, options)
        except DatabaseOwnedError as exc:
            owner = read_owner_info(path)
            held_by = (
                f"; held by pid {owner['pid']} on {owner['host']}"
                + (f" ({owner['label']})" if owner.get("label") else "")
                if owner
                else ""
            )
            raise DatabaseLockedError(
                f"another server owns this agent's database ({path}){held_by}; stop it before starting a second one"
            ) from exc
        return cls(backend, path, codec=codec)

    def close(self) -> None:
        """Release this handle and refuse new transactions; repeated close is harmless.

        The owner must stop work using this database before closing it. Existing transaction
        views retain their native handles until they exit; closing does not interrupt or roll
        back a transaction in progress. The file lock is released once those views also exit.
        A server backend closes its idle pooled connections here; lent ones close on return.
        """
        native, self._native = self._native, None
        self._commit_hooks.clear()
        self.outbox_writer = None
        # The redb module releases its file lock when the last handle is dropped; a backend
        # that owns connections (SQLite) releases ownership explicitly, once open views exit.
        if native is not None and hasattr(native, "close"):
            native.close()

    def _require_native(self) -> Any:
        native = self._native
        if native is None:
            raise RuntimeError(f"database is closed ({self.path})")
        return native

    def try_claim_conversation(self, tenant: str, conversation_id: str) -> ConversationClaim | None:
        """Try admission without queueing behind another run; call on a worker thread."""
        self._check_write_slot()
        started = time.monotonic()
        native = self._require_native()
        if hasattr(native, "try_claim_conversation"):
            claim = native.try_claim_conversation(tenant, conversation_id)
            observe.emit(
                observe.CLAIM_ATTEMPT,
                outcome="granted" if claim is not None else "busy",
                wait_s=time.monotonic() - started,
                backend="redb",
            )
            return claim
        key = (tenant, conversation_id)
        with self._claims_guard:
            if key in self._claimed:
                observe.emit(observe.CLAIM_ATTEMPT, outcome="busy", wait_s=time.monotonic() - started, backend="redb")
                return None
            self._claimed.add(key)

        def release() -> None:
            with self._claims_guard:
                self._claimed.discard(key)
            observe.emit(observe.CLAIM_RELEASE, reused=False, backend="redb")

        observe.emit(observe.CLAIM_ATTEMPT, outcome="granted", wait_s=time.monotonic() - started, backend="redb")
        return ConversationClaim(release)

    async def aclaim_conversation(self, tenant: str, conversation_id: str) -> ConversationClaim | None:
        """Cancellable admission; a claim acquired after cancellation is immediately released."""
        task = _submit_worker(lambda: self.try_claim_conversation(tenant, conversation_id))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:

            def release_result(done: asyncio.Future[ConversationClaim | None]) -> None:
                if not done.cancelled() and done.exception() is None:
                    claim = done.result()
                    if claim is not None:
                        claim.close()

            task.add_done_callback(release_result)
            raise

    @contextmanager
    def claim_scope(self, claim: ConversationClaim | None) -> Iterator[None]:
        """Fence writes from this context and its child tasks/worker threads.

        ``None`` starts independent post-commit work without inheriting a run's claim.
        Such writers must enforce their own conversation/erasure checks.
        """
        token = self._claim.set(claim)
        try:
            yield
        finally:
            self._claim.reset(token)

    # -- sync (worker-thread) access ---------------------------------------------------------

    @contextmanager
    def read(self) -> Iterator[ReadView]:
        """A consistent MVCC snapshot. Safe from any thread; never blocks."""
        txn = self._require_native().begin_read()
        try:
            yield ReadView(txn, codec=self._codec)
        finally:
            txn.close()

    def on_commit(self, hook: Callable[[ChangeJournal], None]) -> Callable[[], None]:
        """Register ``hook(journal)`` to run right after a journalled write transaction commits
        with at least one replicating change; returns the function that unregisters it."""
        _check_callback(hook, "on_commit")
        self._commit_hooks.append(hook)

        def remove() -> None:
            if hook in self._commit_hooks:
                self._commit_hooks.remove(hook)

        return remove

    def _check_write_slot(self) -> None:
        scope = self._writing.get()
        if scope is not None and scope.active:
            raise RuntimeError("nested database write would deadlock. Use the existing WriteView instead")

    @contextmanager
    def write_sync(self, module_id: str | None = None, *, replicate: Context | bool = True) -> Iterator[WriteView]:
        """The exclusive write transaction: commit on clean exit, abort on exception.

        Must be entered and exited within one synchronous call frame — never across an
        ``await``. Blocks (GIL released) until the write slot frees.

        **Every transaction is journaled** once a schema is applied: on clean
        exit, if the view recorded any write to a replicating table and an
        :attr:`outbox_writer` is installed, the writer puts the outbox envelope into this same
        transaction, and only then does it commit — the rows and their envelope land together or
        not at all. ``replicate`` is the :class:`Context` the writer receives (``True`` is an
        anonymous change; ``HistoryStore.turn()`` passes ``kind="turn"``). ``replicate=False``
        switches the journal off for the transaction — the explicit and only exemption, for
        eviction, the body of an erasure, and a local purge when an aggregate is the record.
        """
        self._check_write_slot()
        started = time.monotonic()
        if replicate is False:
            journal, context = None, None
        else:
            journal = ChangeJournal(self.replicating)
            context = replicate if isinstance(replicate, Context) else Context()
        txn = self._require_native().begin_write()
        scope = _WriteScope()
        token = self._writing.set(scope)
        try:
            claim = self._claim.get()
            if claim is not None:
                claim.validate(txn)
            yield WriteView(txn, module_id, journal, codec=self._codec)
            if journal is not None and journal.changes and self.outbox_writer is not None:
                assert context is not None
                # The writer sees every namespace: the outbox is the core's table, the
                # transaction may be an extension's; its own puts are not journaled.
                _sync_result(self.outbox_writer(WriteView(txn, None, None, codec=self._codec), journal, context))
            if claim is not None:
                claim.validate(txn)
        except BaseException:
            txn.abort()
            raise
        else:
            txn.commit()
        finally:
            scope.active = False
            self._writing.reset(token)
            elapsed = time.monotonic() - started
            if elapsed > SLOW_WRITE_TXN_SECONDS:
                logger.warning(
                    "write transaction held for %.2fs (path=%s) — a writer this slow blocks "
                    "every other write in the process; check for I/O inside the transaction",
                    elapsed,
                    self.path,
                )

        if journal is not None and journal.changes:
            for hook in list(self._commit_hooks):
                try:
                    _sync_result(hook(journal))
                except Exception:  # a signalling hook never fails the committed write
                    logger.exception("commit hook failed (path=%s)", self.path)

    # -- async access ------------------------------------------------------------------------

    def _write_gate(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        with self._gates_guard:
            gate = self._gates.get(loop)
            if gate is None:
                gate = asyncio.Lock()
                self._gates[loop] = gate
            return gate

    async def awrite(
        self, fn: Callable[[WriteView], T], module_id: str | None = None, *, replicate: Context | bool = True
    ) -> T:
        """Run synchronous ``fn(view)`` inside one write transaction on a worker thread.

        The per-loop gate queues concurrent writers on the event loop (fair, cancellable)
        instead of stacking blocked threads inside Rust. ``replicate`` as in :meth:`write_sync`.
        Cancellation waits for a started transaction to finish before it propagates.
        """
        _check_callback(fn, "awrite")
        self._check_write_slot()
        async with self._write_gate():

            def run() -> T:
                with self.write_sync(module_id, replicate=replicate) as view:
                    return _sync_result(fn(view))

            return await _joined_write(run)

    async def aread(self, fn: Callable[[ReadView], T]) -> T:
        """Run synchronous ``fn(view)`` over one read snapshot on a worker thread."""

        _check_callback(fn, "aread")

        def run() -> T:
            with self.read() as view:
                return _sync_result(fn(view))

        return await asyncio.to_thread(run)

    def compact(self) -> bool:
        self._check_write_slot()
        return self._require_native().compact()
