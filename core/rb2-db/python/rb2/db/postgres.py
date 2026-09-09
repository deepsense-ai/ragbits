"""Optional PostgreSQL implementation of the byte transaction interface.

Each view owns a connection. Writers take a schema-local database lock before reading
anything, preserving redb's serial write discipline across processes. Readers establish
a repeatable-read snapshot on entry. The shared Database layer owns namespaces,
schema versions, journals and atomic outbox writes for both backends.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from typing import Any

import psycopg
from psycopg import sql

from .claims import ConversationClaim, ConversationClaimLost
from .keys import pack_key


class PostgresBackend:
    def __init__(self, dsn: str, schema: str = "ragbits", *, read_only: bool = False) -> None:
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema) or schema in {"public", "information_schema"}:
            raise ValueError("PostgreSQL requires a dedicated lowercase schema name (1–63 characters)")
        if schema.startswith("pg_"):
            raise ValueError("PostgreSQL system schemas are reserved")
        self._dsn = dsn
        self.read_only = read_only
        self.schema = schema
        self._rows = sql.Identifier(schema, "records")
        self._tables = sql.Identifier(schema, "namespaces")
        self._guard = sql.Identifier(schema, "writer_guard")
        self._fences = sql.Identifier(schema, "run_fences")
        if read_only:
            return  # Inspection never bootstraps a missing destination.
        # Serialise first-open DDL, including concurrent CREATE SCHEMA calls.
        bootstrap_key = int.from_bytes(
            hashlib.sha256(f"ragbits-bootstrap:{schema}".encode()).digest()[:8], "big", signed=True
        )
        with self.connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (bootstrap_key,))
            conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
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

    def connect(self) -> psycopg.Connection:
        return psycopg.connect(
            self._dsn,
            connect_timeout=10,
            **({"options": "-c default_transaction_read_only=on"} if self.read_only else {}),
        )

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
            hashlib.sha256(pack_key("ragbits-run", self.schema, tenant, conversation_id)).digest()[:8], "big", signed=True
        )
        conn = self.connect()
        conn.autocommit = True
        try:
            row = conn.execute("SELECT pg_try_advisory_lock(%s)", (key,)).fetchone()
            if not row or not row[0]:
                conn.close()
                return None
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
            return PostgresClaim(conn, self._fences, key, token)
        except BaseException:
            conn.close()
            raise


class PostgresClaim(ConversationClaim):
    def __init__(self, conn: psycopg.Connection, table: sql.Identifier, key: int, token: str) -> None:
        super().__init__(conn.close)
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
        self._conn = backend.connect()
        try:
            if write:
                # READ COMMITTED is intentional: a writer waiting for the lock must see
                # its predecessor's commit, not a snapshot taken before acquiring it.
                self._conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                self._conn.execute(sql.SQL("LOCK TABLE {} IN EXCLUSIVE MODE").format(backend._guard))
            else:
                self._conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                self._conn.execute("SELECT pg_current_snapshot()")
        except BaseException:
            self._conn.close()
            raise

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

    def commit(self) -> None:
        try:
            self._conn.commit()
        finally:
            self._conn.close()

    def abort(self) -> None:
        self.close()

    def close(self) -> None:
        self._conn.close()  # PostgreSQL rolls back an uncommitted transaction on disconnect.
