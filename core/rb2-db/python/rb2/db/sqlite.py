"""The SQLite record backend: the byte transaction interface over one local file, one host owner.

This is the local-development counterpart of :mod:`rb2.db.postgres` (and the successor of the
redb native module for the host-owned storage of the storage/runtime migration): the same
ordered ``(namespace, key) -> value`` record model, the same codec seam above it, the same
``Database`` layer (namespaces, schema versions, journals, atomic outbox writes) around it.

What is specific to this backend:

- **Ordered keys.** Keys are stored as ``BLOB`` and SQLite compares blobs with ``memcmp``, so the
  packed-key order of :mod:`rb2.db.keys` is the on-disk order and every range scan is an
  index walk over the ``(namespace, key)`` primary key.
- **One host owner per file.** A local SQLite file serves exactly one trusted host process. The
  owner holds an OS lock on a sidecar ``<file>.lock`` for as long as it is open (what redb did
  with the database file itself); a second opener — another process *or* a second handle in
  the same process — is refused with :class:`~rb2.db.DatabaseLockedError`. A read-only handle
  (inspection tools, backups) does not own the file and may coexist with the owner.
- **One writer at a time, readers never blocked.** The file runs in WAL mode. A write
  transaction takes the process-wide writer lock, then ``BEGIN IMMEDIATE``; a read transaction
  is a WAL snapshot fixed at entry on its own connection. Writers therefore serialise, and a
  reader holding a snapshot neither blocks a commit nor sees it.
- **Conversation claims and fencing.** Admission is an in-process claim set (there is only one
  owner, so nothing else can hold a claim), and every claim stamps a fresh fencing token into
  the ``run_fences`` table. A write transaction under a claim checks that token before reading
  and again before committing: a run whose claim was released — or superseded by a successor —
  fails with :class:`~rb2.db.ConversationClaimLost` instead of committing a stale write. No
  transaction is held across agent I/O; the claim is a row and a set entry, not a connection.

This schema is the *record* schema and only that. The launcher's aggregate SQLite store
(``launcher/ragbits/src/aggregate/sqlite.rs``) is a typed read model with its own tables; the
two are not interchangeable and no import goes through this module.
"""

from __future__ import annotations

import logging
import os
import socket
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import observe
from .claims import ConversationClaim, ConversationClaimLost
from .keys import pack_key

logger = logging.getLogger("rb2.db.sqlite")

#: Bytes 0..15 of every SQLite 3 file. A file that exists, is non-empty and does not start with
#: this is not ours to open — in particular a redb file handed over in place of a SQLite one.
SQLITE_MAGIC = b"SQLite format 3\x00"
#: The redb file magic; recognised only to name the mistake precisely.
_REDB_MAGIC = b"redb\x1a\x0a\xa9\x0d\x0a"

#: Stamped into ``ragbits_meta`` when the file is first initialised; a later record layout is a
#: new value and an explicit upgrade, never an in-place reinterpretation.
RECORD_FORMAT = "ragbits-record/1"


class SqliteFormatError(RuntimeError):
    """The file at the configured path is not a SQLite record database."""


@dataclass(frozen=True)
class SqliteOptions:
    """Everything the host configuration decides about how the file is opened.

    ``read_only`` opens an inspection handle: no owner lock, writes and claims refused, the
    file must already exist. ``busy_timeout_s`` bounds how long a connection waits on SQLite's
    own file locks (the in-process writer lock normally makes that wait zero; it matters only
    when a read-only inspector runs a checkpoint). ``synchronous`` is the WAL durability trade:
    ``"FULL"`` fsyncs every commit, ``"NORMAL"`` fsyncs at checkpoints and is durable against
    process crash but may lose the last commits on power loss. ``owner`` is a free-form label
    recorded in the file for the operator-facing "who owns this" diagnostic.
    """

    read_only: bool = False
    busy_timeout_s: float = 5.0
    synchronous: str = "FULL"
    owner: str | None = None

    def __post_init__(self) -> None:
        if self.synchronous.upper() not in ("OFF", "NORMAL", "FULL", "EXTRA"):
            raise ValueError(f"unsupported synchronous mode {self.synchronous!r}")
        if self.busy_timeout_s < 0:
            raise ValueError("busy_timeout_s must be nonnegative")


class DatabaseOwnedError(RuntimeError):
    """Another host handle owns this file; raised by :func:`open_backend`, translated to
    :class:`~rb2.db.DatabaseLockedError` by ``Database.open_sqlite``."""


def _check_file_format(path: Path) -> None:
    try:
        with path.open("rb") as handle:
            head = handle.read(16)
    except FileNotFoundError:
        return
    if not head:
        return  # An empty file is a fresh database (as with redb).
    if head == SQLITE_MAGIC:
        return
    if head.startswith(_REDB_MAGIC):
        raise SqliteFormatError(
            f"{path} is a redb database, not a SQLite one — ragbits does not convert a file in place; "
            "import it into a new SQLite path instead"
        )
    raise SqliteFormatError(f"{path} is not a SQLite database")


def read_owner_info(path: str | Path) -> dict[str, Any] | None:
    """Who last opened this file as its owner (label, pid, host, opened_at), for diagnostics.

    Readable without owning the file, so a refused second opener can say who holds it.
    """
    path = Path(path)
    if not path.exists():
        return None
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, isolation_level=None, timeout=1.0)
    except sqlite3.Error:
        return None
    try:
        row = conn.execute("SELECT label, pid, host, opened_at FROM host_owner WHERE id = 1").fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if row is None:
        return None
    return {"label": row[0], "pid": row[1], "host": row[2], "opened_at": row[3]}


class _OwnerLock:
    """Exclusive host ownership of one database file, held on a sidecar lock file.

    A sidecar rather than the database file itself: SQLite uses POSIX byte-range locks on the
    database file, and mixing ``flock`` with those is undefined on some platforms. The lock is
    per open file description, so a second handle in the same process is refused exactly as a
    second process is.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None

    def acquire(self) -> None:
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if os.name == "posix":
                import fcntl

                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    raise DatabaseOwnedError(str(self.path)) from exc
            else:  # pragma: no cover - Windows
                import msvcrt

                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    raise DatabaseOwnedError(str(self.path)) from exc
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            if os.name == "posix":
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
            else:  # pragma: no cover - Windows
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)


_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS ragbits_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS namespaces (name TEXT PRIMARY KEY)",
    # WITHOUT ROWID: the composite primary key *is* the b-tree, so a range over
    # (namespace, key) is one ordered walk and there is no secondary index to keep in step.
    "CREATE TABLE IF NOT EXISTS records ("
    "namespace TEXT NOT NULL REFERENCES namespaces(name) ON DELETE CASCADE, "
    "key BLOB NOT NULL, value BLOB NOT NULL, PRIMARY KEY (namespace, key)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS run_fences (key BLOB PRIMARY KEY, token TEXT NOT NULL) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS host_owner ("
    "id INTEGER PRIMARY KEY CHECK (id = 1), label TEXT, pid INTEGER NOT NULL, host TEXT NOT NULL, "
    "opened_at REAL NOT NULL)",
)


class SqliteBackend:
    """One SQLite record file: connections, the writer lock, host ownership and claims.

    Construct through :meth:`rb2.db.Database.open_sqlite`; the ``Database`` layer owns
    file permissions and error translation.
    """

    def __init__(self, path: str | Path, options: SqliteOptions | None = None) -> None:
        self.path = Path(path)
        self.options = options or SqliteOptions()
        self.read_only = self.options.read_only
        _check_file_format(self.path)
        if self.read_only and not self.path.exists():
            raise FileNotFoundError(f"{self.path} does not exist; a read-only handle never creates a database")
        # Writers: one at a time, in process. Held from begin_write() to commit/abort/close of
        # that transaction. Fair enough for the Database layer's per-loop gate, which queues
        # async writers before they ever reach this lock.
        self._writer_lock = threading.Lock()
        self._writer_conn: sqlite3.Connection | None = None
        # Readers: each snapshot is its own connection; idle ones are kept for reuse.
        self._reader_pool: list[sqlite3.Connection] = []
        self._pool_guard = threading.Lock()
        # Claims: the in-process set that makes admission exclusive for this one owner.
        self._claims: dict[bytes, str] = {}
        self._claims_guard = threading.Lock()
        # Lifecycle: ``close()`` releases ownership once the last open transaction ends.
        self._active = 0
        self._closed = False
        self._lifecycle = threading.Lock()
        self._owner: _OwnerLock | None = None
        if not self.read_only:
            self._owner = _OwnerLock(self.path.with_name(self.path.name + ".lock"))
            self._owner.acquire()
            try:
                self._bootstrap()
            except BaseException:
                self._owner.release()
                raise

    # -- connections ---------------------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        if self.read_only:
            conn = sqlite3.connect(
                f"{self.path.resolve().as_uri()}?mode=ro",
                uri=True,
                isolation_level=None,
                check_same_thread=False,
                timeout=self.options.busy_timeout_s,
            )
        else:
            conn = sqlite3.connect(
                self.path,
                isolation_level=None,
                check_same_thread=False,
                timeout=self.options.busy_timeout_s,
            )
        conn.execute("PRAGMA foreign_keys = ON")
        if not self.read_only:
            conn.execute(f"PRAGMA synchronous = {self.options.synchronous.upper()}")
        return conn

    def _bootstrap(self) -> None:
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("BEGIN IMMEDIATE")
            for statement in _SCHEMA:
                conn.execute(statement)
            row = conn.execute("SELECT value FROM ragbits_meta WHERE key = 'format'").fetchone()
            if row is None:
                conn.execute("INSERT INTO ragbits_meta (key, value) VALUES ('format', ?)", (RECORD_FORMAT,))
            elif row[0] != RECORD_FORMAT:
                conn.execute("ROLLBACK")
                raise SqliteFormatError(
                    f"{self.path} holds record format {row[0]!r}; this build reads {RECORD_FORMAT!r}"
                )
            conn.execute(
                "INSERT OR REPLACE INTO host_owner (id, label, pid, host, opened_at) VALUES (1, ?, ?, ?, ?)",
                (self.options.owner, os.getpid(), socket.gethostname(), time.time()),
            )
            # A previous owner that died mid-run leaves its fences behind; they belong to no
            # live claim now, and a fresh owner starts every conversation unclaimed.
            conn.execute("DELETE FROM run_fences")
            conn.execute("COMMIT")
        except BaseException:
            conn.close()
            raise
        self._writer_conn = conn

    def _lease_reader(self) -> sqlite3.Connection:
        with self._pool_guard:
            if self._reader_pool:
                return self._reader_pool.pop()
        return self._connect()

    def _return_reader(self, conn: sqlite3.Connection) -> None:
        with self._pool_guard:
            if not self._closed and len(self._reader_pool) < 8:
                self._reader_pool.append(conn)
                return
        conn.close()

    # -- lifecycle -----------------------------------------------------------------------------

    def _enter(self) -> None:
        with self._lifecycle:
            if self._closed:
                raise RuntimeError(f"database is closed ({self.path})")
            self._active += 1

    def _exit(self) -> None:
        with self._lifecycle:
            self._active -= 1
            release = self._closed and self._active == 0
        if release:
            self._release_resources()

    def close(self) -> None:
        """Stop handing out transactions; ownership is released once open ones end."""
        with self._lifecycle:
            if self._closed:
                return
            self._closed = True
            release = self._active == 0
        with self._pool_guard:
            idle, self._reader_pool = self._reader_pool, []
        for conn in idle:
            conn.close()
        if release:
            self._release_resources()

    def _release_resources(self) -> None:
        conn, self._writer_conn = self._writer_conn, None
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:  # pragma: no cover - best effort at shutdown
                pass
        if self._owner is not None:
            self._owner.release()

    # -- transactions --------------------------------------------------------------------------

    def begin_read(self) -> SqliteTransaction:
        self._enter()
        try:
            return SqliteTransaction(self, write=False)
        except BaseException:
            self._exit()
            raise

    def begin_write(self) -> SqliteTransaction:
        if self.read_only:
            raise PermissionError("SQLite inspection handle is read-only")
        self._enter()
        try:
            return SqliteTransaction(self, write=True)
        except BaseException:
            self._exit()
            raise

    def compact(self) -> bool:
        """``VACUUM`` the file, then checkpoint the WAL. Waits for the writer slot."""
        if self.read_only:
            raise PermissionError("SQLite inspection handle is read-only")
        self._enter()
        try:
            with self._writer_lock:
                conn = self._writer_conn
                if conn is None:
                    raise RuntimeError(f"database is closed ({self.path})")
                conn.execute("VACUUM")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            return True
        finally:
            self._exit()

    # -- conversation claims -------------------------------------------------------------------

    def try_claim_conversation(self, tenant: str, conversation_id: str) -> ConversationClaim | None:
        """Admit a run to a conversation, or ``None`` if one is already running there.

        Admission is decided in process (this owner is the only writer of the file); the fencing
        token it stamps is what makes every later write of the run verifiable in the file itself.
        """
        if self.read_only:
            raise PermissionError("SQLite inspection handle cannot claim conversations")
        key = pack_key("ragbits-run", tenant, conversation_id)
        token = uuid.uuid4().hex
        started = time.monotonic()
        with self._claims_guard:
            if key in self._claims:
                # A conversation already running a turn — never a capacity fact, which is why it
                # is counted apart from the budget exhaustion PostgreSQL can also report (T20).
                observe.emit(observe.CLAIM_ATTEMPT, outcome="busy", wait_s=time.monotonic() - started, backend="sqlite")
                return None
            self._claims[key] = token
        try:
            # A successor must see any preceding commit before it starts reading history, and
            # once this stamp changes the old run can never commit again: the stamp goes in on
            # the writer slot, behind whatever transaction is in flight.
            txn = self.begin_write()
            try:
                txn._conn.execute("INSERT OR REPLACE INTO run_fences (key, token) VALUES (?, ?)", (key, token))
            except BaseException:
                txn.abort()
                raise
            txn.commit()
        except BaseException:
            with self._claims_guard:
                if self._claims.get(key) == token:
                    del self._claims[key]
            observe.emit(observe.CLAIM_ATTEMPT, outcome="error", wait_s=time.monotonic() - started, backend="sqlite")
            raise
        observe.emit(observe.CLAIM_ATTEMPT, outcome="granted", wait_s=time.monotonic() - started, backend="sqlite")
        return SqliteClaim(self, key, token)

    def _release_claim(self, key: bytes, token: str) -> None:
        with self._claims_guard:
            if self._claims.get(key) == token:
                del self._claims[key]
        # There is no leased connection to hand back on this backend, so a release is always
        # "reused": the series exists so the two backends answer the same question.
        observe.emit(observe.CLAIM_RELEASE, reused=True, backend="sqlite")


class SqliteClaim(ConversationClaim):
    """A run's admission to one conversation on this owner, fenced by a token in the file."""

    def __init__(self, backend: SqliteBackend, key: bytes, token: str) -> None:
        super().__init__(lambda: backend._release_claim(key, token))
        self._backend = backend
        self._key = key
        self._token = token

    def validate(self, txn: Any) -> None:
        super().validate(txn)
        # Called under the writer lock, before the transaction's reads and again before
        # commit. The row is the truth: a successor's stamp, or a lost one, fails closed.
        row = txn._conn.execute("SELECT token FROM run_fences WHERE key = ?", (self._key,)).fetchone()
        if row is None or row[0] != self._token:
            raise ConversationClaimLost("conversation claim was lost; refusing stale writes")


class SqliteTransaction:
    """One transaction on one connection: a WAL snapshot for reads, the exclusive writer for
    writes. Implements the byte-record interface the ``Database`` views drive."""

    def __init__(self, backend: SqliteBackend, *, write: bool) -> None:
        self._backend = backend
        self._write = write
        self._started = time.monotonic()
        self._open = False  # flipped once the connection and its BEGIN are in place
        if write:
            # T20: this process-wide lock is SQLite's equivalent of PostgreSQL's writer guard, and
            # the wait for it is reported under the same name so an operator comparing the two
            # backends across the cutover reads one series, not two.
            waited = time.monotonic()
            backend._writer_lock.acquire()
            observe.emit(observe.WRITE_GUARD, wait_s=time.monotonic() - waited, backend="sqlite")
            conn = backend._writer_conn
            if conn is None:
                backend._writer_lock.release()
                raise RuntimeError(f"database is closed ({backend.path})")
            self._conn = conn
            try:
                # IMMEDIATE takes SQLite's own write lock now, so a concurrent read-only
                # inspector can never make the commit fail later with "database is locked".
                conn.execute("BEGIN IMMEDIATE")
            except BaseException:
                backend._writer_lock.release()
                raise
        else:
            self._conn = backend._lease_reader()
            try:
                conn = self._conn
                conn.execute("BEGIN")
                # A deferred transaction fixes its WAL snapshot at the first read; take it now,
                # so the snapshot is "as of entry" and not "as of the first query".
                conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
            except BaseException:
                self._conn.close()
                raise
        self._open = True

    def __del__(self) -> None:  # a transaction dropped without commit rolls back
        try:
            self.close()
        except Exception:  # pragma: no cover - interpreter shutdown
            pass

    def _require_open(self) -> sqlite3.Connection:
        if not self._open:
            raise RuntimeError("transaction is closed")
        return self._conn

    # -- reads ---------------------------------------------------------------------------------

    def get(self, table: str, key: bytes) -> bytes | None:
        conn = self._require_open()
        if self._write:
            self.open_table(table)
        row = conn.execute("SELECT value FROM records WHERE namespace = ? AND key = ?", (table, key)).fetchone()
        return None if row is None else bytes(row[0])

    @staticmethod
    def _bounds(table: str, lo: bytes | None, hi: bytes | None) -> tuple[str, list[Any]]:
        clause = "namespace = ?"
        args: list[Any] = [table]
        if lo is not None:
            clause += " AND key >= ?"
            args.append(lo)
        if hi is not None:
            clause += " AND key < ?"
            args.append(hi)
        return clause, args

    def range(
        self,
        table: str,
        lo: bytes | None = None,
        hi: bytes | None = None,
        reverse: bool = False,
        limit: int | None = None,
    ) -> list[tuple[bytes, bytes]]:
        if limit is not None and limit < 0:
            raise ValueError("limit must be nonnegative")
        conn = self._require_open()
        if self._write:
            self.open_table(table)
        clause, args = self._bounds(table, lo, hi)
        query = f"SELECT key, value FROM records WHERE {clause} ORDER BY key {'DESC' if reverse else 'ASC'}"
        if limit is not None:
            query += " LIMIT ?"
            args.append(limit)
        return [(bytes(k), bytes(v)) for k, v in conn.execute(query, args).fetchall()]

    def list_tables(self) -> list[str]:
        conn = self._require_open()
        return [r[0] for r in conn.execute("SELECT name FROM namespaces").fetchall()]

    def len(self, table: str) -> int:
        conn = self._require_open()
        row = conn.execute("SELECT count(*) FROM records WHERE namespace = ?", (table,)).fetchone()
        assert row is not None
        return row[0]

    # -- writes --------------------------------------------------------------------------------

    def _require_write(self) -> sqlite3.Connection:
        conn = self._require_open()
        if not self._write:
            raise RuntimeError("read transaction cannot write")
        return conn

    def open_table(self, table: str) -> None:
        self._require_write().execute("INSERT OR IGNORE INTO namespaces (name) VALUES (?)", (table,))

    def put(self, table: str, key: bytes, value: bytes) -> None:
        conn = self._require_write()
        self.open_table(table)
        conn.execute(
            "INSERT INTO records (namespace, key, value) VALUES (?, ?, ?) "
            "ON CONFLICT (namespace, key) DO UPDATE SET value = excluded.value",
            (table, key, value),
        )

    def delete(self, table: str, key: bytes) -> bool:
        conn = self._require_write()
        return conn.execute("DELETE FROM records WHERE namespace = ? AND key = ?", (table, key)).rowcount > 0

    def delete_range(self, table: str, lo: bytes | None = None, hi: bytes | None = None) -> int:
        conn = self._require_write()
        clause, args = self._bounds(table, lo, hi)
        return conn.execute(f"DELETE FROM records WHERE {clause}", args).rowcount

    def delete_table(self, table: str) -> bool:
        conn = self._require_write()
        return conn.execute("DELETE FROM namespaces WHERE name = ?", (table,)).rowcount > 0

    # -- end -----------------------------------------------------------------------------------

    def commit(self) -> None:
        conn = self._require_open()
        if not self._write:
            raise RuntimeError("read transaction has nothing to commit")
        outcome = "commit"
        try:
            conn.execute("COMMIT")
        except BaseException:
            outcome = "error"
            conn.execute("ROLLBACK")
            raise
        finally:
            self._finish(outcome=outcome)

    def abort(self) -> None:
        self.close()

    def close(self) -> None:
        if not self._open:
            return
        try:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
        finally:
            self._finish()

    def _finish(self, *, outcome: str = "abort") -> None:
        if not self._open:
            return
        self._open = False
        observe.emit(
            observe.TXN_FINISH,
            mode="write" if self._write else "read",
            outcome=outcome,
            seconds=time.monotonic() - self._started,
            backend="sqlite",
        )
        if self._write:
            self._backend._writer_lock.release()
        else:
            self._backend._return_reader(self._conn)
        self._backend._exit()
