"""Optional PostgreSQL implementation of the byte transaction interface.

Connections are pooled and owned by the backend's lifecycle (ADR 0081, T06 of the storage
migration). Two bounded budgets, never mixed:

- the **transaction pool** lends a connection to one view for the life of that transaction;
  writers take the schema-local writer guard before reading anything, preserving redb's serial
  write discipline across processes, and readers establish a repeatable-read snapshot on entry;
- the **claim pool** leases a *session* connection to each active conversation claim. A session
  advisory lock lives and dies with its session, so the leased connection is not returned until
  the claim is released and ``pg_advisory_unlock_all`` has confirmed it holds nothing. If that
  confirmation cannot be obtained the connection is closed instead, which releases the lock on the
  server side. A leased connection is never handed to a record transaction.

The process never holds more than ``pool_size + max_claims`` connections to the schema
(bootstrap borrows a transaction connection). Every connection carries the application name
``rb2-db:<schema>`` so an operator can count them in ``pg_stat_activity``. The shared Database
layer owns namespaces, schema versions, journals and atomic outbox writes for both backends.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
import uuid
from collections import deque
from typing import Any

import psycopg
from psycopg import sql
from psycopg.pq import TransactionStatus

from . import observe
from .claims import ClaimBudgetExhausted, ConversationClaim, ConversationClaimLost
from .keys import pack_key

logger = logging.getLogger("rb2.db.postgres")

#: Record transactions the process may run at once. Writers serialise on the writer guard
#: anyway (and ``Database.awrite`` queues them on the loop), so this mostly bounds readers.
DEFAULT_POOL_SIZE = 8
#: Conversation claims the process may hold at once — one leased session connection each.
#: Should match the host's active-turn limit; a claim is held for the whole turn.
DEFAULT_MAX_CLAIMS = 32
#: How long a transaction waits for a pooled connection before failing with :class:`PoolExhausted`.
DEFAULT_ACQUIRE_TIMEOUT = 30.0
#: An idle pooled connection older than this is closed rather than reused.
DEFAULT_MAX_IDLE_SECONDS = 300.0


class PoolExhausted(RuntimeError):
    """Every pooled connection is lent out and none came back within the acquire timeout."""


class _ConnectionPool:
    """A bounded, thread-safe pool of psycopg connections.

    ``total`` counts idle *and* lent connections, so the budget holds however long a lease
    lasts. A connection is returned with :meth:`release`; a broken, closed or mid-transaction
    connection that cannot be rolled back is discarded (closed) rather than reused. After
    :meth:`close` no connection is lent and every returned one is closed.
    """

    def __init__(self, name: str, connect: Any, size: int, *, max_idle_seconds: float) -> None:
        if size < 1:
            raise ValueError(f"{name} pool size must be at least 1")
        self.name = name
        self.size = size
        self._connect = connect
        self._max_idle = max_idle_seconds
        self._idle: deque[tuple[psycopg.Connection, float]] = deque()
        self._total = 0
        self._closed = False
        self._cond = threading.Condition()

    @property
    def total(self) -> int:
        with self._cond:
            return self._total

    @property
    def idle(self) -> int:
        with self._cond:
            return len(self._idle)

    def acquire(self, timeout: float) -> tuple[psycopg.Connection, bool]:
        """Lend a connection; returns ``(conn, reused)``.

        Raises :class:`PoolExhausted` after ``timeout`` seconds, ``RuntimeError`` once closed.
        A ``timeout`` of zero fails immediately when nothing is available.
        """
        # T20: how long a caller waited here, and whether it waited in vain, is the difference
        # between "the store is slow" and "the store is out of connections" — two different
        # operator actions, so two different observations.
        started = time.monotonic()
        try:
            conn, reused = self._acquire(timeout)
        except PoolExhausted:
            observe.emit(
                observe.POOL_ACQUIRE,
                pool=self.name,
                wait_s=time.monotonic() - started,
                reused=False,
                outcome="exhausted",
            )
            self._observe_state()
            raise
        observe.emit(
            observe.POOL_ACQUIRE,
            pool=self.name,
            wait_s=time.monotonic() - started,
            reused=reused,
            outcome="acquired",
        )
        self._observe_state()
        return conn, reused

    def _observe_state(self) -> None:
        with self._cond:
            total, idle = self._total, len(self._idle)
        observe.emit(observe.POOL_STATE, pool=self.name, size=self.size, total=total, idle=idle)

    def _acquire(self, timeout: float) -> tuple[psycopg.Connection, bool]:
        deadline = time.monotonic() + timeout
        stale: list[psycopg.Connection] = []
        with self._cond:
            while True:
                if self._closed:
                    raise RuntimeError(f"PostgreSQL {self.name} pool is closed")
                while self._idle:
                    conn, returned_at = self._idle.pop()
                    if conn.closed or conn.broken or time.monotonic() - returned_at > self._max_idle:
                        stale.append(conn)
                        self._total -= 1
                        continue
                    self._close_all(stale)
                    return conn, True
                if self._total < self.size:
                    self._total += 1  # reserve the slot before connecting, outside the lock
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._close_all(stale)
                    raise PoolExhausted(
                        f"PostgreSQL {self.name} pool exhausted: all {self.size} connections are in use"
                    )
                self._cond.wait(remaining)
        self._close_all(stale)
        try:
            return self._connect(), False
        except BaseException:
            with self._cond:
                self._total -= 1
                self._cond.notify()
            raise

    def release(self, conn: psycopg.Connection, *, discard: bool = False) -> None:
        """Take a connection back. It is reused only if healthy and outside any transaction."""
        if not discard and not conn.closed and not conn.broken:
            try:
                if conn.info.transaction_status != TransactionStatus.IDLE:
                    conn.rollback()
            except Exception:
                discard = True
        kept = False
        with self._cond:
            if discard or self._closed or conn.closed or conn.broken:
                self._total -= 1
                self._cond.notify()
            else:
                self._idle.append((conn, time.monotonic()))
                self._cond.notify()
                kept = True
        if not kept:
            _quiet_close(conn)
        self._observe_state()

    def close(self) -> None:
        """Refuse further lending and close every idle connection; lent ones close on return."""
        with self._cond:
            self._closed = True
            idle = [conn for conn, _ in self._idle]
            self._idle.clear()
            self._total -= len(idle)
            self._cond.notify_all()
        self._close_all(idle)

    @staticmethod
    def _close_all(conns: list[psycopg.Connection]) -> None:
        for conn in conns:
            _quiet_close(conn)
        conns.clear()


def _quiet_close(conn: psycopg.Connection) -> None:
    try:
        conn.close()
    except Exception:  # closing a dead socket must never mask the caller's error
        logger.debug("ignoring error while closing a PostgreSQL connection", exc_info=True)


class PostgresBackend:
    #: Several instances may run against one schema (``Database.shared_across_processes``).
    shared_across_processes = True

    def __init__(
        self,
        dsn: str,
        schema: str = "ragbits",
        *,
        read_only: bool = False,
        pool_size: int = DEFAULT_POOL_SIZE,
        max_claims: int = DEFAULT_MAX_CLAIMS,
        acquire_timeout: float = DEFAULT_ACQUIRE_TIMEOUT,
        max_idle_seconds: float = DEFAULT_MAX_IDLE_SECONDS,
        connect_timeout: int = 10,
    ) -> None:
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema) or schema in {"public", "information_schema"}:
            raise ValueError("PostgreSQL requires a dedicated lowercase schema name (1–63 characters)")
        if schema.startswith("pg_"):
            raise ValueError("PostgreSQL system schemas are reserved")
        if pool_size < 1:
            raise ValueError("pool_size must be at least 1")
        if max_claims < 1:
            raise ValueError("max_claims must be at least 1")
        if acquire_timeout < 0:
            raise ValueError("acquire_timeout must be nonnegative")
        self._dsn = dsn
        self._connect_timeout = connect_timeout
        self.read_only = read_only
        self.schema = schema
        self.pool_size = pool_size
        self.max_claims = max_claims
        self.acquire_timeout = acquire_timeout
        self._rows = sql.Identifier(schema, "records")
        self._tables = sql.Identifier(schema, "namespaces")
        self._guard = sql.Identifier(schema, "writer_guard")
        self._fences = sql.Identifier(schema, "run_fences")
        self._pool = _ConnectionPool("transaction", self.connect, pool_size, max_idle_seconds=max_idle_seconds)
        self._claims = _ConnectionPool("claim", self.connect, max_claims, max_idle_seconds=max_idle_seconds)
        self._closed = False
        if read_only:
            return  # Inspection never bootstraps a missing destination.
        try:
            self._bootstrap()
        except BaseException:
            self.close()
            raise

    def _bootstrap(self) -> None:
        # Serialise first-open DDL, including concurrent CREATE SCHEMA calls.
        bootstrap_key = int.from_bytes(
            hashlib.sha256(f"ragbits-bootstrap:{self.schema}".encode()).digest()[:8], "big", signed=True
        )
        conn, _ = self._pool.acquire(self.acquire_timeout)
        try:
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (bootstrap_key,))
            conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(self.schema)))
            conn.execute(sql.SQL("CREATE TABLE IF NOT EXISTS {} (id boolean PRIMARY KEY)").format(self._guard))
            conn.execute(sql.SQL("CREATE TABLE IF NOT EXISTS {} (name text PRIMARY KEY)").format(self._tables))
            conn.execute(
                sql.SQL("CREATE TABLE IF NOT EXISTS {} (key bigint PRIMARY KEY, token text NOT NULL)").format(
                    self._fences
                )
            )
            conn.execute(
                sql.SQL(
                    "CREATE TABLE IF NOT EXISTS {} ("
                    "namespace text NOT NULL REFERENCES {}(name) ON DELETE CASCADE, "
                    "key bytea NOT NULL, value bytea NOT NULL, PRIMARY KEY (namespace, key))"
                ).format(self._rows, self._tables)
            )
            conn.commit()
        except BaseException:
            self._pool.release(conn, discard=True)
            raise
        else:
            self._pool.release(conn)

    def connect(self) -> psycopg.Connection:
        """Open one raw connection outside the pools (the pools call this; tests may too)."""
        return psycopg.connect(
            self._dsn,
            connect_timeout=self._connect_timeout,
            application_name=f"rb2-db:{self.schema}",
            **({"options": "-c default_transaction_read_only=on"} if self.read_only else {}),
        )

    def connection_count(self) -> int:
        """Connections this backend currently holds, idle or lent, across both pools."""
        return self._pool.total + self._claims.total

    def close(self) -> None:
        """Stop lending connections and close the idle ones; repeated close is harmless.

        A transaction or claim still holding a connection keeps it until it finishes; that
        connection is then closed instead of returned. Nothing waits: shutdown never blocks on a
        run that is still holding its claim.
        """
        self._closed = True
        self._pool.close()
        self._claims.close()

    def begin_read(self) -> PostgresTransaction:
        return PostgresTransaction(self, write=False)

    def begin_write(self) -> PostgresTransaction:
        if self.read_only:
            raise PermissionError("PostgreSQL inspection handle is read-only")
        return PostgresTransaction(self, write=True)

    def compact(self) -> bool:
        # PostgreSQL owns physical reclamation through autovacuum.
        return False

    def try_claim_conversation(self, tenant: str, conversation_id: str) -> ConversationClaim | None:
        if self.read_only:
            raise PermissionError("PostgreSQL inspection handle cannot claim conversations")
        key = int.from_bytes(
            hashlib.sha256(pack_key("ragbits-run", self.schema, tenant, conversation_id)).digest()[:8],
            "big",
            signed=True,
        )
        # A claim is held for a whole turn, so waiting for a slot is pointless: fail fast and let
        # the runtime report capacity rather than park a request behind a stranger's turn.
        #
        # T20: the three ways this ends are three different operator facts — a busy conversation
        # (the user is talking to themselves twice), an exhausted claim budget (the deployment is
        # at capacity) and an error (the store is unwell) — so they are three outcomes, never one
        # "claim failed".
        started = time.monotonic()
        try:
            conn, locked = self._try_advisory_lock(key)
        except ClaimBudgetExhausted:
            observe.emit(
                observe.CLAIM_ATTEMPT,
                outcome="budget_exhausted",
                wait_s=time.monotonic() - started,
                backend="postgres",
            )
            raise
        except BaseException:
            observe.emit(observe.CLAIM_ATTEMPT, outcome="error", wait_s=time.monotonic() - started, backend="postgres")
            raise
        if not locked:
            self._claims.release(conn)  # busy: nothing held, the session goes straight back
            observe.emit(observe.CLAIM_ATTEMPT, outcome="busy", wait_s=time.monotonic() - started, backend="postgres")
            return None
        observe.emit(observe.CLAIM_ATTEMPT, outcome="granted", wait_s=time.monotonic() - started, backend="postgres")
        try:
            token = uuid.uuid4().hex
            # A successor must wait for any preceding commit before it starts reading
            # history. Once this stamp changes, the old run cannot commit again.
            with conn.transaction():
                conn.execute(sql.SQL("LOCK TABLE {} IN EXCLUSIVE MODE").format(self._guard))
                conn.execute(
                    sql.SQL(
                        "INSERT INTO {} VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET token = EXCLUDED.token"
                    ).format(self._fences),
                    (key, token),
                )
            return PostgresClaim(conn, self._fences, key, token, release=self._release_claim_session)
        except BaseException:
            # The lock is granted: drop the session so the server releases it. A possibly-locked
            # connection never goes back to the pool.
            self._claims.release(conn, discard=True)
            raise

    def _lease_claim_session(self) -> tuple[psycopg.Connection, bool]:
        try:
            return self._claims.acquire(0)
        except PoolExhausted as exc:
            raise ClaimBudgetExhausted(f"all {self.max_claims} conversation-claim connections are in use") from exc

    def _try_advisory_lock(self, key: int) -> tuple[psycopg.Connection, bool]:
        """Lease a claim session and try the session lock on it; ``(conn, granted)``."""
        conn, reused = self._lease_claim_session()
        try:
            return conn, self._try_lock_on(conn, key)
        except psycopg.OperationalError:
            self._claims.release(conn, discard=True)
            if not reused:
                raise
            # A pooled session died while idle (server restart): replace it once.
            conn, _ = self._lease_claim_session()
            try:
                return conn, self._try_lock_on(conn, key)
            except BaseException:
                self._claims.release(conn, discard=True)
                raise
        except BaseException:
            self._claims.release(conn, discard=True)
            raise

    @staticmethod
    def _try_lock_on(conn: psycopg.Connection, key: int) -> bool:
        conn.autocommit = True
        row = conn.execute("SELECT pg_try_advisory_lock(%s)", (key,)).fetchone()
        return bool(row and row[0])

    def _release_claim_session(self, conn: psycopg.Connection) -> None:
        """Return a claim's session to the claim pool once it verifiably holds no lock."""
        if conn.closed or conn.broken:
            self._claims.release(conn, discard=True)
            observe.emit(observe.CLAIM_RELEASE, reused=False, backend="postgres")
            return
        try:
            if conn.info.transaction_status != TransactionStatus.IDLE:
                conn.rollback()
            conn.autocommit = True
            conn.execute("SELECT pg_advisory_unlock_all()")
            row = conn.execute(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
            ).fetchone()
            held = 0 if row is None else int(row[0])
        except Exception:
            held = -1
        # Only a session that provably holds nothing is reused; otherwise closing it makes the
        # server drop whatever it held. A deployment where that is the common case is losing a
        # connection per turn, which is why the two outcomes are counted apart (T20).
        self._claims.release(conn, discard=held != 0)
        observe.emit(observe.CLAIM_RELEASE, reused=held == 0, backend="postgres")


class PostgresClaim(ConversationClaim):
    def __init__(
        self,
        conn: psycopg.Connection,
        table: sql.Identifier,
        key: int,
        token: str,
        *,
        release: Any = None,
    ) -> None:
        # ``release`` returns the leased session to its pool (default: just close it, for a
        # claim built over a raw connection).
        super().__init__((lambda: release(conn)) if release is not None else conn.close)
        self._conn = conn
        self._table = table
        self._key = key
        self._token = token
        self._pid = conn.info.backend_pid

    def validate(self, txn: Any) -> None:
        super().validate(txn)
        # Called under the writer guard, before reads and again before commit. Check
        # both fencing token and actual lock ownership: connection loss fails closed.
        row = txn._conn.execute(
            sql.SQL(
                "SELECT token = %s AND EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' "
                "AND pid = %s AND classid = %s AND objid = %s AND objsubid = 1 AND granted) "
                "FROM {} WHERE key = %s"
            ).format(self._table),
            (self._token, self._pid, (self._key >> 32) & 0xFFFFFFFF, self._key & 0xFFFFFFFF, self._key),
        ).fetchone()
        if row is None or not row[0]:
            raise ConversationClaimLost("conversation claim was lost; refusing stale writes")


class PostgresTransaction:
    def __init__(self, backend: PostgresBackend, *, write: bool) -> None:
        self._backend = backend
        self._write = write
        self._pool = backend._pool
        self._started = time.monotonic()
        self._conn_or_none: psycopg.Connection | None = None
        conn, reused = self._pool.acquire(backend.acquire_timeout)
        try:
            self._begin(conn)
        except psycopg.OperationalError:
            self._pool.release(conn, discard=True)
            if not reused:
                raise
            # A pooled connection died while idle (server restart): replace it once.
            conn, _ = self._pool.acquire(backend.acquire_timeout)
            try:
                self._begin(conn)
            except BaseException:
                self._pool.release(conn, discard=True)
                raise
        except BaseException:
            self._pool.release(conn, discard=True)
            raise
        self._conn_or_none = conn

    def _begin(self, conn: psycopg.Connection) -> None:
        conn.autocommit = False
        if self._write:
            # READ COMMITTED is intentional: a writer waiting for the lock must see
            # its predecessor's commit, not a snapshot taken before acquiring it.
            conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            # T20: the guard is schema-wide, so the time spent inside this one statement is the
            # time every other writer in the deployment was also waiting. It is the first number
            # to look at when commits are slow and nothing else is.
            waited = time.monotonic()
            conn.execute(sql.SQL("LOCK TABLE {} IN EXCLUSIVE MODE").format(self._backend._guard))
            observe.emit(observe.WRITE_GUARD, wait_s=time.monotonic() - waited, backend="postgres")
        else:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            conn.execute("SELECT pg_current_snapshot()")

    @property
    def _conn(self) -> psycopg.Connection:
        conn = self._conn_or_none
        if conn is None:
            raise RuntimeError("PostgreSQL transaction is finished; its connection went back to the pool")
        return conn

    def get(self, table: str, key: bytes) -> bytes | None:
        if self._write:
            self.open_table(table)
        row = self._conn.execute(
            sql.SQL("SELECT value FROM {} WHERE namespace = %s AND key = %s").format(self._backend._rows),
            (table, key),
        ).fetchone()
        return None if row is None else bytes(row[0])

    @staticmethod
    def _bounds(table: str, lo: bytes | None, hi: bytes | None) -> tuple[sql.Composable, list[Any]]:
        clause = sql.SQL("namespace = %s")
        args: list[Any] = [table]
        if lo is not None:
            clause += sql.SQL(" AND key >= %s")
            args.append(lo)
        if hi is not None:
            clause += sql.SQL(" AND key < %s")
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
        if self._write:
            self.open_table(table)
        clause, args = self._bounds(table, lo, hi)
        query = sql.SQL("SELECT key, value FROM {} WHERE {} ORDER BY key {}").format(
            self._backend._rows, clause, sql.SQL("DESC" if reverse else "ASC")
        )
        if limit is not None:
            query += sql.SQL(" LIMIT %s")
            args.append(limit)
        return [(bytes(k), bytes(v)) for k, v in self._conn.execute(query, args).fetchall()]

    def list_tables(self) -> list[str]:
        return [r[0] for r in self._conn.execute(sql.SQL("SELECT name FROM {}").format(self._backend._tables))]

    def len(self, table: str) -> int:
        row = self._conn.execute(
            sql.SQL("SELECT count(*) FROM {} WHERE namespace = %s").format(self._backend._rows), (table,)
        ).fetchone()
        assert row is not None
        return row[0]

    def open_table(self, table: str) -> None:
        self._conn.execute(
            sql.SQL("INSERT INTO {} (name) VALUES (%s) ON CONFLICT DO NOTHING").format(self._backend._tables), (table,)
        )

    def put(self, table: str, key: bytes, value: bytes) -> None:
        self.open_table(table)
        self._conn.execute(
            sql.SQL(
                "INSERT INTO {} (namespace, key, value) VALUES (%s, %s, %s) "
                "ON CONFLICT (namespace, key) DO UPDATE SET value = EXCLUDED.value"
            ).format(self._backend._rows),
            (table, key, value),
        )

    def delete(self, table: str, key: bytes) -> bool:
        return (
            self._conn.execute(
                sql.SQL("DELETE FROM {} WHERE namespace = %s AND key = %s").format(self._backend._rows), (table, key)
            ).rowcount
            > 0
        )

    def delete_range(self, table: str, lo: bytes | None = None, hi: bytes | None = None) -> int:
        clause, args = self._bounds(table, lo, hi)
        return self._conn.execute(sql.SQL("DELETE FROM {} WHERE {}").format(self._backend._rows, clause), args).rowcount

    def delete_table(self, table: str) -> bool:
        return (
            self._conn.execute(
                sql.SQL("DELETE FROM {} WHERE name = %s").format(self._backend._tables), (table,)
            ).rowcount
            > 0
        )

    def _finish(self, *, commit: bool) -> None:
        conn = self._conn_or_none
        if conn is None:
            return  # already finished; commit/abort/close are idempotent
        self._conn_or_none = None
        discard = False
        outcome = "commit" if commit else "abort"
        try:
            if commit:
                conn.commit()
            else:
                conn.rollback()
        except BaseException:
            # The server rolls back whatever this session had open once it is closed; a
            # connection whose commit or rollback failed is never trusted again.
            discard = True
            outcome = "error"
            raise
        finally:
            self._pool.release(conn, discard=discard)
            observe.emit(
                observe.TXN_FINISH,
                mode="write" if self._write else "read",
                outcome=outcome,
                seconds=time.monotonic() - self._started,
                backend="postgres",
            )

    def commit(self) -> None:
        self._finish(commit=True)

    def abort(self) -> None:
        self._finish(commit=False)

    def close(self) -> None:
        self._finish(commit=False)
