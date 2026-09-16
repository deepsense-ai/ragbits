"""PostgreSQL connection pooling and leased claim sessions (T06 of the storage migration).

Tests using the ``pooled`` fixture need a disposable PostgreSQL database in
``RAGBITS_TEST_POSTGRES_DSN`` and are skipped without one; the budgets are deliberately tiny so
exhaustion and reuse are observable. The last two tests need no server.
"""

from __future__ import annotations

import asyncio
import os
import threading
import uuid

import pytest
from rb2.db import ClaimBudgetExhausted, ConversationClaimLost, Database

DSN = os.environ.get("RAGBITS_TEST_POSTGRES_DSN", "")


@pytest.fixture
def pooled():
    """``(db, backend)`` over a fresh schema with ``pool_size=2`` and ``max_claims=2``."""
    if not DSN:
        pytest.skip("set RAGBITS_TEST_POSTGRES_DSN for PostgreSQL pooling")
    import psycopg
    from psycopg import sql

    schema = "test_" + uuid.uuid4().hex
    db = Database.open_postgres(DSN, schema=schema, pool_size=2, max_claims=2, acquire_timeout=0.2)
    try:
        yield db, db._native
    finally:
        db.close()
        with psycopg.connect(DSN) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def _server_connections(backend) -> int:
    with backend.connect() as conn:
        row = conn.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE application_name = %s AND pid <> pg_backend_pid()",
            (f"rb2-db:{backend.schema}",),
        ).fetchone()
        assert row is not None
        return int(row[0])


# -- budget ------------------------------------------------------------------------------------


def test_transactions_reuse_pooled_connections_and_stay_within_budget(pooled):
    db, backend = pooled
    assert backend.connection_count() <= 1  # bootstrap borrowed one and gave it back
    pids = set()
    for i in range(20):
        with db.write_sync("core") as txn:
            txn.put("core/rows", (i,), {"i": i})
            pids.add(txn._txn._conn.info.backend_pid)
        with db.read() as view:
            assert view.get("core/rows", (i,)) == {"i": i}
            pids.add(view._txn._conn.info.backend_pid)
    assert len(pids) <= backend.pool_size
    assert backend.connection_count() <= backend.pool_size
    assert _server_connections(backend) <= backend.pool_size + backend.max_claims


def test_concurrent_readers_never_exceed_the_pool_size(pooled):
    db, backend = pooled
    seen: list[int] = []
    guard = threading.Lock()
    barrier = threading.Barrier(6)

    def reader() -> None:
        barrier.wait()
        for _ in range(10):
            with db.read() as view:
                view.tables()
                with guard:
                    seen.append(backend.connection_count())

    threads = [threading.Thread(target=reader) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert seen and max(seen) <= backend.pool_size


def test_pool_exhaustion_fails_after_the_acquire_timeout_and_recovers(pooled):
    from rb2.db.postgres import PoolExhausted

    db, backend = pooled
    held = [backend.begin_read() for _ in range(backend.pool_size)]
    try:
        with pytest.raises(PoolExhausted):
            db.read().__enter__()
    finally:
        for txn in held:
            txn.close()
    with db.read() as view:  # the returned connections are lent again
        assert view.tables() == []
    assert backend.connection_count() <= backend.pool_size


# -- claim sessions ----------------------------------------------------------------------------


def test_each_claim_leases_its_own_session_and_returns_it_on_release(pooled):
    db, backend = pooled
    first = db.try_claim_conversation("tenant", "one")
    second = db.try_claim_conversation("tenant", "two")
    assert first is not None and second is not None
    assert first._pid != second._pid
    assert backend._claims.total == 2 and backend._claims.idle == 0
    first.close()
    assert backend._claims.idle == 1  # verifiably lock-free, so the session is reusable
    third = db.try_claim_conversation("tenant", "three")
    assert third is not None
    assert third._pid == first._pid  # the leased session came back for the next claim
    assert backend._claims.total == 2
    second.close()
    third.close()
    assert backend._claims.total == 2 and backend._claims.idle == 2


def test_a_busy_check_does_not_consume_a_claim_slot(pooled):
    db, backend = pooled
    holder = db.try_claim_conversation("tenant", "same")
    assert holder is not None
    try:
        for _ in range(5):
            assert db.try_claim_conversation("tenant", "same") is None
        assert backend._claims.total <= 2
        assert backend._claims.idle == 1  # the refused session went straight back
    finally:
        holder.close()


def test_claim_budget_exhaustion_is_reported_as_capacity_not_conflict(pooled):
    db, backend = pooled
    claims = [db.try_claim_conversation("tenant", f"c{i}") for i in range(backend.max_claims)]
    assert all(claims)
    try:
        with pytest.raises(ClaimBudgetExhausted):
            db.try_claim_conversation("tenant", "one-too-many")
    finally:
        claims[0].close()
    late = db.try_claim_conversation("tenant", "one-too-many")
    assert late is not None
    late.close()
    for claim in claims[1:]:
        claim.close()
    assert backend.connection_count() <= backend.pool_size + backend.max_claims


def test_claim_sessions_are_never_lent_to_record_transactions(pooled):
    db, backend = pooled
    claim = db.try_claim_conversation("tenant", "conversation")
    assert claim is not None
    try:
        with db.claim_scope(claim):
            with db.write_sync("core") as txn:
                assert txn._txn._conn.info.backend_pid != claim._pid
                txn.put("core/rows", ("k",), {"v": 1})
        with db.read() as view:
            assert view._txn._conn.info.backend_pid != claim._pid
    finally:
        claim.close()


def test_disconnected_claimant_cannot_commit_and_its_dead_session_is_discarded(pooled):
    db, backend = pooled
    claim = db.try_claim_conversation("tenant", "conversation")
    assert claim is not None
    before = backend._claims.total
    claim._conn.close()  # server-side session loss, claim not marked released
    with db.claim_scope(claim):
        with pytest.raises(ConversationClaimLost):
            with db.write_sync("core") as txn:
                txn.put("core/rows", ("k",), {"v": "stale"})
    with db.read() as view:
        assert view.get("core/rows", ("k",)) is None
    claim.close()
    assert backend._claims.total == before - 1  # the dead session left the budget, not the pool
    fresh = db.try_claim_conversation("tenant", "conversation")
    assert fresh is not None
    fresh.close()


# -- cancellation and shutdown -----------------------------------------------------------------


async def test_cancelled_admission_returns_its_late_session(pooled):
    db, backend = pooled
    started, release, acquired = threading.Event(), threading.Event(), threading.Event()
    original = db.try_claim_conversation

    def delayed(*args):
        started.set()
        assert release.wait(5)
        claim = original(*args)
        acquired.set()
        return claim

    db.try_claim_conversation = delayed  # type: ignore[method-assign]
    try:
        task = asyncio.create_task(db.aclaim_conversation("tenant", "conversation"))
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        assert await asyncio.to_thread(acquired.wait, 5)
        for _ in range(100):
            await asyncio.sleep(0.01)
            if backend._claims.idle == 1:
                break
        else:
            pytest.fail("the late claim's session was not returned to the claim pool")
        claim = await asyncio.to_thread(original, "tenant", "conversation")
        assert claim is not None
        claim.close()
    finally:
        db.try_claim_conversation = original  # type: ignore[method-assign]


def test_close_releases_idle_connections_and_outstanding_ones_on_return(pooled):
    db, backend = pooled
    with db.read() as view:
        view.tables()
    claim = db.try_claim_conversation("tenant", "conversation")
    assert claim is not None
    assert backend._pool.idle >= 1 and backend._claims.total == 1
    db.close()
    assert backend._pool.total == 0  # idle transaction connections are gone
    assert backend._claims.total == 1  # the live claim keeps its session until it is released
    with pytest.raises(RuntimeError):
        with db.read():
            pass
    claim.close()
    assert backend.connection_count() == 0
    assert _server_connections(backend) == 0
    db.close()  # idempotent


# -- server-free -------------------------------------------------------------------------------


class _Pool:
    def __init__(self):
        self.calls = []

    def release(self, conn, *, discard=False):
        self.calls.append(discard)


class _Info:
    def __init__(self, status):
        self.transaction_status = status


class _Conn:
    """A stub claim session that reports ``held`` advisory locks after ``pg_advisory_unlock_all``."""

    closed = False
    broken = False

    def __init__(self, held, *, fail=False):
        from psycopg.pq import TransactionStatus

        self.held, self.fail, self.autocommit = held, fail, False
        self.info = _Info(TransactionStatus.IDLE)
        self.statements = []

    def rollback(self):
        pass

    def execute(self, statement, *args):
        self.statements.append(statement)
        if self.fail:
            raise RuntimeError("socket gone")
        return self

    def fetchone(self):
        return (self.held,)


@pytest.mark.parametrize(("held", "fail", "discarded"), [(0, False, False), (1, False, True), (0, True, True)])
def test_a_claim_session_is_reused_only_when_it_provably_holds_no_lock(held, fail, discarded):
    from rb2.db.postgres import PostgresBackend

    backend = PostgresBackend.__new__(PostgresBackend)
    backend._claims = _Pool()
    conn = _Conn(held, fail=fail)
    backend._release_claim_session(conn)
    assert backend._claims.calls == [discarded]
    if not fail:
        assert any("pg_advisory_unlock_all" in st for st in conn.statements)


def test_budget_parameters_are_validated_before_connecting():
    for bad in ({"pool_size": 0}, {"max_claims": 0}, {"acquire_timeout": -1}):
        with pytest.raises(ValueError):
            Database.open_postgres("not a valid DSN", schema="valid_schema", **bad)
