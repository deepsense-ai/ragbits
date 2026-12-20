"""Foundation tests for rb2-db: key codec ordering, views, namespaces, schema versions.

These are the properties every store rewrite leans on; they run with no external services.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import stat
import string
import subprocess
import sys
import threading
from contextvars import copy_context

import pytest
from rb2.db import (
    ConversationClaimLost,
    Database,
    DatabaseLockedError,
    ModuleHandle,
    NamespaceViolationError,
    Schema,
    SchemaVersionError,
    SqliteFormatError,
    SqliteOptions,
    TableSpec,
    apply_schemas,
    pack_key,
    prefix_range,
    unpack_key,
)
from rb2.db.sqlite import SqliteBackend

CORE = ModuleHandle("core")
OTHER = ModuleHandle("feedback")


@pytest.fixture
def db(storage_db):
    return storage_db


# -- key codec ---------------------------------------------------------------------------------


def _random_part(rng: random.Random):
    kind = rng.choice(["int", "str", "bytes"])
    if kind == "int":
        return rng.randint(-(2**62), 2**62)
    if kind == "str":
        return "".join(rng.choice(string.printable) for _ in range(rng.randint(0, 12)))
    return bytes(rng.randbytes(rng.randint(0, 12)))


def test_pack_key_round_trips():
    rng = random.Random(7)
    for _ in range(500):
        parts = tuple(_random_part(rng) for _ in range(rng.randint(1, 4)))
        assert unpack_key(pack_key(*parts)) == parts


def test_pack_key_preserves_order_within_type():
    rng = random.Random(11)
    for kind in ("int", "str", "bytes"):
        vals = []
        for _ in range(200):
            while True:
                v = _random_part(rng)
                if type(v).__name__.startswith(kind[:3]):
                    break
            vals.append(v)
        by_tuple = sorted(("t", v, 3) for v in vals)
        by_bytes = sorted((("t", v, 3) for v in vals), key=lambda p: pack_key(*p))
        assert by_bytes == by_tuple


def test_pack_key_embedded_nul_ordering():
    # The escape must keep "a" < "a\x00b" < "ab" (tuple order == byte order).
    parts = ["a", "a\x00b", "ab", "a\x00", ""]
    assert sorted(parts) == [p for p in sorted(parts, key=lambda s: pack_key(s))]


def test_prefix_range_covers_exactly_the_prefix():
    lo, hi = prefix_range("tenant", "conv")
    inside = pack_key("tenant", "conv", 5)
    outside = pack_key("tenant", "convz")
    assert lo <= inside < hi
    assert not (lo <= outside < hi)


def test_pack_key_rejects_bool_and_range():
    with pytest.raises(TypeError):
        pack_key(True)
    with pytest.raises(ValueError):
        pack_key(2**63)


# -- database views ----------------------------------------------------------------------------


def test_put_get_prefix_last(db):
    t = CORE.table("events")
    with db.write_sync("core") as txn:
        for seq in range(5):
            txn.put(t, ("t1", "c1", seq), {"n": seq})
        txn.put(t, ("t1", "c2", 0), {"n": 99})
    with db.read() as view:
        assert view.get(t, ("t1", "c1", 3)) == {"n": 3}
        rows = view.prefix(t, "t1", "c1")
        assert [k[2] for k, _ in rows] == [0, 1, 2, 3, 4]
        key, row = view.last(t, "t1", "c1")
        assert key[2] == 4 and row == {"n": 4}
        assert view.prefix(t, "t1", "c1", reverse=True, limit=2)[0][0][2] == 4


def test_missing_table_reads_as_empty(db):
    with db.read() as view:
        assert view.get("core/nope", ("k",)) is None
        assert view.prefix("core/nope", "k") == []


def test_abort_on_exception(db):
    t = CORE.table("rows")
    with pytest.raises(RuntimeError, match="boom"):
        with db.write_sync("core") as txn:
            txn.put(t, ("k",), {"v": 1})
            raise RuntimeError("boom")
    with db.read() as view:
        assert view.get(t, ("k",)) is None


def test_namespace_enforcement(db):
    with db.write_sync("feedback") as txn:
        txn.put(OTHER.table("ratings"), ("t1", "c1", "m1"), {"rating": "up"})
        with pytest.raises(NamespaceViolationError):
            txn.put(CORE.table("conversations"), ("t1", "c1"), {})
        with pytest.raises(NamespaceViolationError):
            txn.delete_prefix(CORE.table("conversations"), "t1")
        # reads of foreign tables are allowed
        assert txn.get(CORE.table("conversations"), ("t1", "c1")) is None


def test_scoped_view_shares_the_transaction(db):
    with db.write_sync("core") as txn:
        txn.put(CORE.table("conversations"), ("t1", "c1"), {"status": "active"})
        hook_view = txn.scoped("feedback")
        assert hook_view.get(CORE.table("conversations"), ("t1", "c1")) == {"status": "active"}
        hook_view.put(OTHER.table("ratings"), ("t1", "c1", "m1"), {"rating": "up"})
        with pytest.raises(NamespaceViolationError):
            hook_view.put(CORE.table("conversations"), ("t1", "c2"), {})
    with db.read() as view:
        assert view.get(OTHER.table("ratings"), ("t1", "c1", "m1")) == {"rating": "up"}


def test_delete_prefix_counts(db):
    t = CORE.table("rows")
    with db.write_sync("core") as txn:
        for i in range(4):
            txn.put(t, ("a", i), {})
        txn.put(t, ("b", 0), {})
    with db.write_sync("core") as txn:
        assert txn.delete_prefix(t, "a") == 4
    with db.read() as view:
        assert view.prefix(t, "a") == []
        assert len(view.prefix(t, "b")) == 1


async def test_async_callbacks_are_rejected_before_commit(db):
    table = CORE.table("rows")

    async def invalid(view):
        raise AssertionError("an async callback must never run")

    def writes_then_returns_coroutine(txn):
        txn.put(table, ("key",), {"v": 1})
        return invalid(txn)

    with pytest.raises(TypeError, match="synchronous"):
        await db.awrite(invalid, "core")
    with pytest.raises(TypeError, match="synchronous"):
        await db.aread(invalid)
    with pytest.raises(TypeError, match="awaitable"):
        await db.aread(lambda view: invalid(view))
    with pytest.raises(TypeError, match="awaitable"):
        await db.awrite(writes_then_returns_coroutine, "core")
    assert await db.aread(lambda view: view.get(table, ("key",))) is None


async def test_generator_callbacks_cannot_defer_transaction_work(db):
    table = CORE.table("rows")

    def lazy(view):
        yield view.get(table, ("key",))

    def writes_then_returns_generator(txn):
        txn.put(table, ("key",), {"v": 1})
        return lazy(txn)

    with pytest.raises(TypeError, match="synchronous"):
        await db.awrite(lazy, "core")
    with pytest.raises(TypeError, match="synchronous"):
        await db.aread(lazy)
    with pytest.raises(TypeError, match="generator"):
        await db.aread(lambda view: lazy(view))
    with pytest.raises(TypeError, match="generator"):
        await db.awrite(writes_then_returns_generator, "core")
    assert await db.aread(lambda view: view.get(table, ("key",))) is None


async def test_awrite_and_aread(db):
    t = CORE.table("rows")
    await db.awrite(lambda txn: txn.put(t, ("k",), {"v": 1}), "core")
    assert await db.aread(lambda view: view.get(t, ("k",))) == {"v": 1}


async def test_a_cancelled_awrite_ends_only_after_its_worker_thread_does(db):
    # Cancelling `to_thread` abandons the thread, not the transaction: the caller would go on
    # (e.g. to close the database) while the worker still writes.
    t = CORE.table("rows")
    entered, release = threading.Event(), threading.Event()

    def slow(txn):
        entered.set()
        release.wait(5)
        txn.put(t, ("k",), {"v": 1})

    write = asyncio.create_task(db.awrite(slow, "core"))
    await asyncio.to_thread(entered.wait, 5)
    write.cancel()
    await asyncio.sleep(0.05)
    write.cancel()  # a second cancellation must not abandon the worker either
    await asyncio.sleep(0.05)
    assert not write.done()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await write
    assert await db.aread(lambda view: view.get(t, ("k",))) == {"v": 1}


async def test_cancelled_write_preserves_cancellation_when_the_worker_fails(db):
    table = CORE.table("rows")
    entered, release = threading.Event(), threading.Event()

    def fail(txn):
        txn.put(table, ("key",), {"v": 1})
        entered.set()
        release.wait(5)
        raise ValueError("late worker failure")

    write = asyncio.create_task(db.awrite(fail, "core"))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        write.cancel()
        await asyncio.sleep(0)
        assert not write.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await write
    assert await db.aread(lambda view: view.get(table, ("key",))) is None


async def test_cancelled_gate_waiter_never_writes_or_releases_the_next_writer_early(db):
    import gc

    entered, release = threading.Event(), threading.Event()
    calls = []

    def first(txn):
        entered.set()
        assert release.wait(5)
        calls.append("first")

    running = asyncio.create_task(db.awrite(first))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        gc.collect()  # The active writer must keep the weakly cached gate alive.
        waiter = asyncio.create_task(db.awrite(lambda txn: calls.append("cancelled")))
        last = asyncio.create_task(db.awrite(lambda txn: calls.append("last")))
        await asyncio.sleep(0)
        running.cancel()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert not running.done() and not last.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await running
    await last
    assert calls == ["first", "last"]


def test_loop_shutdown_joins_active_write_and_releases_late_claim(db, monkeypatch):
    # asyncio.run cancels every remaining task at once, including any shielded worker tasks.
    writing, claiming, release = threading.Event(), threading.Event(), threading.Event()
    original = db.try_claim_conversation
    finished = []

    def delayed_claim(*args):
        claiming.set()
        assert release.wait(5)
        return original(*args)

    def slow(txn):
        writing.set()
        assert release.wait(5)
        txn.put("core/rows", (1,), {})
        finished.append("worker")

    async def write():
        try:
            await db.awrite(slow)
        finally:
            finished.append("caller")

    async def main():
        tasks = [asyncio.create_task(write()), asyncio.create_task(db.aclaim_conversation("t", "c"))]
        assert await asyncio.to_thread(writing.wait, 5)
        assert await asyncio.to_thread(claiming.wait, 5)
        assert all(not task.done() for task in tasks)
        asyncio.get_running_loop().call_later(0.05, release.set)

    monkeypatch.setattr(db, "try_claim_conversation", delayed_claim)
    asyncio.run(main())
    assert finished == ["worker", "caller"]
    successor = original("t", "c")
    assert successor is not None
    successor.close()


def test_contended_writes_do_not_retain_closed_event_loops(db):
    import gc
    import weakref

    async def contend():
        await asyncio.gather(*(db.awrite(lambda txn: None) for _ in range(3)))
        return weakref.ref(asyncio.get_running_loop())

    loops = [asyncio.run(contend()) for _ in range(2)]
    gc.collect()
    assert all(loop() is None for loop in loops)


async def test_nested_writes_fail_before_waiting_for_the_same_writer(db, monkeypatch):
    # Refuse a second native begin in the test too, so a regression fails without hanging CI.
    native = db._native

    class GuardedBackend:
        def begin_write(self):
            pytest.fail("nested write reached the backend")

    def callback(txn):
        with monkeypatch.context() as patch:
            patch.setattr(db, "_native", GuardedBackend())
            with pytest.raises(RuntimeError, match="nested"):
                with db.write_sync():
                    pytest.fail("entered nested transaction")
            with pytest.raises(RuntimeError, match="nested"):
                asyncio.run(db.awrite(lambda inner: None))
        assert db._native is native
        return copy_context()

    copied = await db.awrite(callback)

    # Contexts captured by a signal or post-commit hook may run after this write has ended.
    def follow_up():
        with db.write_sync() as txn:
            txn.put("core/rows", (1,), {})

    copied.run(follow_up)


def test_second_process_open_fails(tmp_path):
    db = Database.open(tmp_path / "test.redb")
    try:
        with pytest.raises(DatabaseLockedError):
            Database.open(tmp_path / "test.redb")
    finally:
        db.close()


def test_snapshot_is_fixed_at_entry_and_does_not_block_writer(db):
    with db.write_sync("core") as txn:
        txn.put("core/rows", ("key",), {"v": 1})
    with db.read() as before:
        # Do not read before committing: snapshot must be fixed at view entry.
        with db.write_sync("core") as txn:
            txn.put("core/rows", ("key",), {"v": 2})
        assert before.get("core/rows", ("key",)) == {"v": 1}
    with db.read() as after:
        assert after.get("core/rows", ("key",)) == {"v": 2}


def test_outbox_failure_rolls_back_all_namespaces(db):
    apply_schemas(db, {"core": Schema(version=1, tables=[TableSpec("rows", key=("id",))])})

    def fail(view, journal, context):
        view.put("outbox/pending", (1,), {"changes": len(journal)})
        raise RuntimeError("outbox unavailable")

    db.outbox_writer = fail
    with pytest.raises(RuntimeError, match="outbox unavailable"):
        with db.write_sync("core") as txn:
            txn.put("core/rows", ("key",), {"value": 1})
            txn.scoped("feedback").put("feedback/ratings", ("key",), {"rating": 1})
    with db.read() as view:
        assert view.get("core/rows", ("key",)) is None
        assert view.get("feedback/ratings", ("key",)) is None
        assert view.get("outbox/pending", (1,)) is None


def test_outbox_commits_with_scoped_writes(db):
    apply_schemas(db, {"core": Schema(version=1, tables=[TableSpec("rows", key=("id",))])})
    db.outbox_writer = lambda view, journal, context: view.put("outbox/pending", (1,), {"changes": len(journal)})
    with db.write_sync("core") as txn:
        txn.put("core/rows", ("key",), {})
    with db.read() as view:
        assert view.get("core/rows", ("key",)) == {}
        assert view.get("outbox/pending", (1,)) == {"changes": 1}


def test_outbox_sees_each_serialized_row_when_a_value_is_reused(db):
    apply_schemas(db, {"core": Schema(version=1, tables=[TableSpec("rows", key=("id",))])})
    changes = []
    db.outbox_writer = lambda view, journal, context: changes.extend(journal.changes)
    row = {"nested": ["one"]}
    with db.write_sync("core") as txn:
        txn.put("core/rows", (1,), row)
        row["nested"].append("two")
        txn.put("core/rows", (2,), row)
        row["nested"].clear()
    with db.read() as view:
        assert changes == [("core/rows", key, value) for key, value in view.prefix("core/rows")]


def test_deferred_outbox_aborts_the_whole_transaction(db):
    apply_schemas(db, {"core": Schema(version=1, tables=[TableSpec("rows", key=("id",))])})

    async def deferred():
        raise AssertionError("deferred callback ran")

    def writer(view, journal, context):
        view.put("outbox/pending", (1,), {"changes": len(journal)})
        return deferred()

    db.outbox_writer = writer
    with pytest.raises(TypeError, match="awaitable"):
        with db.write_sync() as txn:
            txn.put("core/rows", (1,), {})
    with db.read() as view:
        assert view.get("core/rows", (1,)) is None
        assert view.get("outbox/pending", (1,)) is None


def test_deferred_commit_hook_is_rejected_at_registration(db):
    async def async_hook(journal):
        raise AssertionError("deferred callback ran")

    with pytest.raises(TypeError, match="synchronous"):
        db.on_commit(async_hook)


async def test_commit_hook_can_start_a_separate_sync_transaction(db):
    apply_schemas(db, {"core": Schema(version=1, tables=[TableSpec("rows", key=("id",))])})

    def follow_up(journal):
        with db.write_sync(replicate=False) as txn:
            txn.put("core/rows", (2,), txn.get("core/rows", (1,)))

    db.on_commit(follow_up)
    await db.awrite(lambda txn: txn.put("core/rows", (1,), {"value": 1}))
    with db.read() as view:
        assert view.get("core/rows", (2,)) == {"value": 1}


def test_ordered_binary_keys_and_empty_table_discovery(db):
    with db.write_sync("core") as txn:
        txn.create_table("core/empty")
        for key in [b"\xff", b"\x00", b"", b"\x00\xff"]:
            txn.put("core/rows", (key,), {})
    with db.read() as view:
        assert "core/empty" in view.tables()
        assert view.count("core/empty") == 0
        assert [key[0] for key, _ in view.prefix("core/rows")] == [b"", b"\x00", b"\x00\xff", b"\xff"]
        assert view.prefix("core/rows", limit=0) == []


def test_writers_serialize_across_threads(db):
    """Every backend has one writer at a time: concurrent read-modify-write never loses an
    increment (redb: the native write slot; SQLite: the writer lock; PostgreSQL: the guard)."""

    def worker():
        for _ in range(25):
            with db.write_sync("core") as txn:
                count = (txn.get("core/counter", ("key",)) or {"n": 0})["n"]
                txn.put("core/counter", ("key",), {"n": count + 1})

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    with db.read() as view:
        assert view.get("core/counter", ("key",)) == {"n": 100}


def test_concurrent_readers_see_whole_batches_while_a_writer_commits(db):
    """A snapshot is all-or-nothing: readers running alongside a writer that commits batches of
    rows never observe a partial batch, and never block the writer."""
    t = CORE.table("batches")
    batches, rows_per_batch = 20, 10
    stop = threading.Event()
    failures: list[str] = []

    def writer():
        for batch in range(batches):
            with db.write_sync("core") as txn:
                for i in range(rows_per_batch):
                    txn.put(t, (batch, i), {"batch": batch})
        stop.set()

    def reader():
        while not stop.is_set():
            with db.read() as view:
                count = view.count(t)
                rows = view.prefix(t)
                if count % rows_per_batch or len(rows) != count:
                    failures.append(f"partial batch visible: count={count} rows={len(rows)}")
                    return

    readers = [threading.Thread(target=reader) for _ in range(3)]
    w = threading.Thread(target=writer)
    for thread in [w, *readers]:
        thread.start()
    for thread in [w, *readers]:
        thread.join()
    assert not failures, failures[0]
    with db.read() as view:
        assert view.count(t) == batches * rows_per_batch


def test_postgres_process_writers_serialize_and_reopen(db):
    if db.path.parts[0] != "postgres":
        pytest.skip("redb excludes a second opener; PostgreSQL permits multiple workers")
    worker = """
import os, sys, time
from rb2.db import Database
db = Database.open_postgres(os.environ['RAGBITS_TEST_POSTGRES_DSN'], schema=sys.argv[1])
sys.stdin.readline()
for _ in range(15):
    with db.write_sync('core') as txn:
        count = (txn.get('core/counter', ('key',)) or {'n': 0})['n']
        time.sleep(0.01)
        txn.put('core/counter', ('key',), {'n': count + 1})
db.close()
"""
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", worker, db.path.name],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    try:
        for process in processes:
            process.stdin.write("start\n")
            process.stdin.flush()
        for process in processes:
            _, error = process.communicate(timeout=30)
            assert process.returncode == 0, error
        reopened = Database.open_postgres(os.environ["RAGBITS_TEST_POSTGRES_DSN"], schema=db.path.name)
        try:
            with reopened.read() as view:
                assert view.get("core/counter", ("key",)) == {"n": 30}
        finally:
            reopened.close()
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.communicate()


@pytest.mark.parametrize("schema", ["public", "pg_catalog", "information_schema", "a;DROP SCHEMA public", "a" * 64])
def test_postgres_rejects_unsafe_or_shared_schema_before_connecting(schema):
    with pytest.raises(ValueError):
        Database.open_postgres("not a valid DSN", schema=schema)


def test_conversation_claims_isolate_tenants_and_reject_released_writes(db):
    first = db.try_claim_conversation("a", "same")
    other = db.try_claim_conversation("b", "same")
    assert first is not None and other is not None
    try:
        assert db.try_claim_conversation("a", "same") is None
        with db.claim_scope(first):
            with db.write_sync("core") as txn:
                txn.put("core/rows", ("key",), {"v": 1})
            first.close()
            with pytest.raises(ConversationClaimLost):
                with db.write_sync("core") as txn:
                    txn.put("core/rows", ("key",), {"v": 2})
        with db.read() as view:
            assert view.get("core/rows", ("key",)) == {"v": 1}
    finally:
        first.close()
        other.close()
    next_claim = db.try_claim_conversation("a", "same")
    assert next_claim is not None
    next_claim.close()


def test_postgres_lost_connection_and_successor_fence_old_run(db):
    if db.path.parts[0] != "postgres":
        pytest.skip("PostgreSQL session loss")
    old = db.try_claim_conversation("tenant", "conversation")
    assert old is not None
    old._conn.close()  # Simulate server connection loss without marking the claim released.
    with db.claim_scope(old):
        with pytest.raises(ConversationClaimLost):
            with db.write_sync("core"):
                pass
    successor = db.try_claim_conversation("tenant", "conversation")
    assert successor is not None
    try:
        with db.claim_scope(successor):
            with db.write_sync("core") as txn:
                txn.put("core/rows", ("key",), {"v": "new"})
        with db.claim_scope(old):
            with pytest.raises(ConversationClaimLost):
                with db.write_sync("core") as txn:
                    txn.put("core/rows", ("key",), {"v": "stale"})
        with db.read() as view:
            assert view.get("core/rows", ("key",)) == {"v": "new"}
    finally:
        old.close()
        successor.close()


def test_claim_loss_inside_write_rolls_back_before_commit(db):
    claim = db.try_claim_conversation("tenant", "conversation")
    assert claim is not None
    with db.claim_scope(claim):
        with pytest.raises(ConversationClaimLost):
            with db.write_sync("core") as txn:
                txn.put("core/rows", ("key",), {})
                claim.close()
    with db.read() as view:
        assert view.get("core/rows", ("key",)) is None


# -- SQLite record backend: one local file, one host owner ----------------------------------------
# The shared contracts above run on SQLite through the ``storage_db`` fixture; this section is
# what is specific to the backend: host ownership, read-only inspection, file-format refusal,
# fencing of a superseded run, and the sidecar files' modes.

_SQLITE_OPENER = """
import sys
from rb2.db import Database, DatabaseLockedError
try:
    db = Database.open_sqlite(sys.argv[1])
except DatabaseLockedError:
    print('locked')
else:
    print('acquired')
    db.close()
"""


def _is_sqlite(db) -> bool:
    return isinstance(db._native, SqliteBackend)


def test_sqlite_second_owner_is_refused_in_process_and_across_processes(tmp_path):
    path = tmp_path / "host.sqlite"
    db = Database.open_sqlite(path, options=SqliteOptions(owner="host-a"))
    try:
        with pytest.raises(DatabaseLockedError, match=rf"held by pid {os.getpid()} on .*\(host-a\)"):
            Database.open_sqlite(path)
        result = subprocess.run([sys.executable, "-c", _SQLITE_OPENER, str(path)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "locked"
    finally:
        db.close()
    result = subprocess.run([sys.executable, "-c", _SQLITE_OPENER, str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "acquired"


def test_sqlite_ownership_outlives_close_until_open_views_exit(tmp_path):
    path = tmp_path / "views.sqlite"
    db = Database.open_sqlite(path)
    with db.write_sync("core") as txn:
        txn.put("core/rows", ("k",), {"v": 1})
    with db.read() as view:
        db.close()
        with pytest.raises(DatabaseLockedError):
            Database.open_sqlite(path)
        assert view.get("core/rows", ("k",)) == {"v": 1}  # the open snapshot is still served
    successor = Database.open_sqlite(path)
    successor.close()


def test_sqlite_read_only_handle_coexists_with_the_owner_and_refuses_writes_and_claims(tmp_path):
    path = tmp_path / "inspect.sqlite"
    with pytest.raises(FileNotFoundError):
        Database.open_sqlite(path, options=SqliteOptions(read_only=True))
    owner = Database.open_sqlite(path)
    inspector = Database.open_sqlite(path, options=SqliteOptions(read_only=True))
    try:
        with owner.write_sync("core") as txn:
            txn.put("core/rows", ("k",), {"v": 1})
        with inspector.read() as view:
            assert view.get("core/rows", ("k",)) == {"v": 1}
            assert view.tables() == ["core/rows"]
        with pytest.raises(PermissionError):
            with inspector.write_sync("core"):
                pass
        with pytest.raises(PermissionError):
            inspector.try_claim_conversation("tenant", "conversation")
        with pytest.raises(PermissionError):
            inspector.compact()
        # The inspector never took ownership: the owner's successor is refused, not the inspector.
        with pytest.raises(DatabaseLockedError):
            Database.open_sqlite(path)
    finally:
        inspector.close()
        owner.close()


def test_sqlite_refuses_a_redb_file_or_junk_in_place(tmp_path):
    redb_path = tmp_path / "old.redb"
    Database.open(redb_path).close()
    with pytest.raises(SqliteFormatError, match="redb database"):
        Database.open_sqlite(redb_path)
    junk = tmp_path / "junk.sqlite"
    junk.write_bytes(b"definitely not a database")
    with pytest.raises(SqliteFormatError, match="not a SQLite database"):
        Database.open_sqlite(junk)
    assert junk.read_bytes() == b"definitely not a database"  # refused, never rewritten


def test_sqlite_successor_claim_fences_a_run_the_owner_lost_track_of(db):
    """The in-process claim set decides admission; the fencing token in the file is what makes a
    stale run fail even if the owner's bookkeeping has already forgotten it."""
    if not _is_sqlite(db):
        pytest.skip("SQLite fencing tokens")
    old = db.try_claim_conversation("tenant", "conversation")
    assert old is not None
    with db.claim_scope(old):
        with db.write_sync("core") as txn:
            txn.put("core/rows", ("key",), {"v": "old"})
    # Simulate the owner losing the claim without the run noticing (the claim is not closed).
    db._native._claims.clear()
    successor = db.try_claim_conversation("tenant", "conversation")
    assert successor is not None
    try:
        with db.claim_scope(successor):
            with db.write_sync("core") as txn:
                txn.put("core/rows", ("key",), {"v": "new"})
        with db.claim_scope(old):
            with pytest.raises(ConversationClaimLost, match="stale"):
                with db.write_sync("core") as txn:
                    txn.put("core/rows", ("key",), {"v": "stale"})
        with db.read() as view:
            assert view.get("core/rows", ("key",)) == {"v": "new"}
    finally:
        old.close()
        successor.close()


def test_sqlite_claims_do_not_survive_a_new_owner(tmp_path):
    path = tmp_path / "claims.sqlite"
    db = Database.open_sqlite(path)
    claim = db.try_claim_conversation("tenant", "conversation")
    assert claim is not None
    db.close()  # the owner goes away with the claim still held — a crash, in effect
    reopened = Database.open_sqlite(path)
    try:
        fresh = reopened.try_claim_conversation("tenant", "conversation")
        assert fresh is not None
        fresh.close()
    finally:
        reopened.close()


def test_sqlite_options_are_validated():
    with pytest.raises(ValueError):
        SqliteOptions(synchronous="SOMETIMES")
    with pytest.raises(ValueError):
        SqliteOptions(busy_timeout_s=-1)


def test_sqlite_codec_survives_reopen_and_stores_only_encoded_bytes(tmp_path):
    from rb2.db import values

    class Reverse:
        def encode(self, table, key, value):
            return value[::-1]

        def decode(self, table, key, value):
            return value[::-1]

    path = tmp_path / "encoded.sqlite"
    db = Database.open_sqlite(path, codec=Reverse())
    with db.write_sync("core") as txn:
        txn.put("core/events", ("a",), {"text": "persisted secret"})
    with db.read() as view:
        raw = view._txn.get("core/events", pack_key("a"))
        assert b"persisted secret" not in raw
        assert values.loads(raw[::-1]) == {"text": "persisted secret"}
    db.close()
    reopened = Database.open_sqlite(path, codec=Reverse())
    try:
        with reopened.read() as view:
            assert view.get("core/events", ("a",)) == {"text": "persisted secret"}
    finally:
        reopened.close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_sqlite_file_and_sidecars_are_owner_only(tmp_path):
    path = tmp_path / "state" / "host.sqlite"
    db = Database.open_sqlite(path)
    try:
        with db.write_sync("core") as txn:
            txn.put("core/rows", ("k",), {"v": 1})
        for sidecar in (path, path.with_name("host.sqlite.lock"), path.with_name("host.sqlite-wal")):
            assert sidecar.exists(), sidecar
            assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600, sidecar
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    finally:
        db.close()


# -- at-rest access control --------------------------------------------------------------------
# With no database *server* in front of it, this one file's POSIX mode is the whole of its access
# control: it holds every conversation, message, agent-memory payload and blob for the server.


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_a_new_database_file_and_its_directory_are_owner_only(tmp_path):
    path = tmp_path / "state" / "ragbits.redb"
    db = Database.open(path)
    with db.write_sync("core") as txn:  # prove redb really adopted the pre-created empty file
        txn.put(CORE.table("rows"), ("k",), {"v": 1})
    with db.read() as view:
        assert view.get(CORE.table("rows"), ("k",)) == {"v": 1}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_an_already_readable_database_file_is_tightened_on_open(tmp_path, caplog):
    path = tmp_path / "loose.redb"
    Database.open(path)  # dropped: releases the file lock so it can be reopened below
    os.chmod(path, 0o644)  # as a pre-permissions build (or a loose umask) would have left it
    with caplog.at_level(logging.WARNING, logger="rb2.db"):
        Database.open(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert any("tightened" in r.message for r in caplog.records), "tightening must not be silent"


# -- schema versioning -------------------------------------------------------------------------


def test_apply_schemas_fresh_and_current(db):
    schemas = {"core": Schema(version=1, tables=[TableSpec("conversations", key=("tenant", "conversation_id"))])}
    assert apply_schemas(db, schemas) == {"core": "initialized at v1"}
    assert apply_schemas(db, schemas) == {"core": "current (v1)"}


def test_apply_schemas_upgrade_runs_and_stamps(db):
    apply_schemas(
        db,
        {"feedback": Schema(version=1, tables=[TableSpec("ratings", key=("tenant", "conversation_id", "message_id"))])},
    )
    t = OTHER.table("ratings")
    with db.write_sync("feedback") as txn:
        txn.put(t, ("t1", "c1", "m1"), {"rating": "up"})

    def upgrade(view, from_version):
        assert from_version == 1
        for key, row in view.prefix(t):
            row["schema"] = "v2"
            view.put(t, key, row)

    result = apply_schemas(
        db,
        {
            "feedback": Schema(
                version=2,
                tables=[TableSpec("ratings", key=("tenant", "conversation_id", "message_id"))],
                upgrade=upgrade,
            )
        },
    )
    assert result == {"feedback": "upgraded v1 -> v2"}
    with db.read() as view:
        assert view.get(t, ("t1", "c1", "m1")) == {"rating": "up", "schema": "v2"}


def test_apply_schemas_refuses_downgrade_and_missing_upgrade(db):
    apply_schemas(db, {"core": Schema(version=3, tables=[])})
    with pytest.raises(SchemaVersionError, match="newer"):
        apply_schemas(db, {"core": Schema(version=2, tables=[])})
    apply_schemas(db, {"auth": Schema(version=1, tables=[])})
    with pytest.raises(SchemaVersionError, match="no upgrade path"):
        apply_schemas(db, {"auth": Schema(version=2, tables=[])})


def test_deferred_upgrade_rolls_back_rows_and_version_stamp(db):
    initial = {"core": Schema(version=1)}
    apply_schemas(db, initial)

    def upgrade(view, from_version):
        view.put("core/rows", (1,), {})
        return (i for i in range(1))

    with pytest.raises(TypeError, match="generator"):
        apply_schemas(db, {"core": Schema(version=2, upgrade=upgrade)})
    assert apply_schemas(db, initial) == {"core": "current (v1)"}
    with db.read() as view:
        assert view.get("core/rows", (1,)) is None


def test_close_is_idempotent_and_releases_file_for_reopen(tmp_path):
    path = tmp_path / "closed.redb"
    database = Database.open(path)
    schema = Schema(version=1, tables=[TableSpec("rows", key=("id",))])
    apply_schemas(database, {"core": schema})
    with database.write_sync("core") as view:
        view.put("core/rows", ("one",), {"value": 1})
    database.close()
    database.close()
    with pytest.raises(RuntimeError, match="database is closed"):
        with database.read():
            pass
    with pytest.raises(RuntimeError, match="database is closed"):
        with database.write_sync():
            pass
    with pytest.raises(RuntimeError, match="database is closed"):
        database.compact()
    reopened = Database.open(path)
    try:
        with reopened.read() as view:
            assert view.get("core/rows", ("one",)) == {"value": 1}
    finally:
        reopened.close()


def test_close_releases_commit_hook_and_outbox_writer_owners(tmp_path):
    import weakref

    class Drain:
        def nudge(self, journal):
            pass

    class Writer:
        def __call__(self, *args):
            pass

    database = Database.open(tmp_path / "hooks.redb")
    drain, writer = Drain(), Writer()
    drain_ref, writer_ref = weakref.ref(drain), weakref.ref(writer)
    database.on_commit(drain.nudge)
    database.outbox_writer = writer
    del drain, writer
    assert drain_ref() is not None
    assert writer_ref() is not None
    database.close()
    assert drain_ref() is None
    assert writer_ref() is None


def test_hook_unregistration_remains_safe_after_close(tmp_path):
    database = Database.open(tmp_path / "unregister.redb")
    unregister = database.on_commit(lambda journal: None)
    database.close()
    unregister()
    unregister()
