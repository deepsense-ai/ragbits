"""The DB-writing side of the replication outbox (ADR 0027, ADR 0033).

Every journaled write transaction ends with :func:`outbox_writer` putting its envelope(s) into
``core/replication_outbox`` *inside the same transaction*; an erase first drops the scope's
pending rows and then queues the command; ids are strictly increasing across the life of the
file. The drain side (``pending`` / ``acknowledge`` / ``depth``) is what ADR 0030's
background task consumes. The pure wire helpers (``tenant_of``, ``_wire_rows``,
``strip_blob_bytes``) are covered elsewhere.
"""

from __future__ import annotations

from datetime import datetime

import pytest
from rb2.db import Context, Database, apply_schemas
from rb2.history import replication
from rb2.history.replication import (
    DRAIN_BATCH_SIZE,
    KINDS,
    _next_id,
    acknowledge,
    depth,
    enqueue_envelope,
    enqueue_erase,
    install,
    pending,
)
from rb2.history.tables import (
    BLOBS,
    CONVERSATIONS,
    CORE,
    CORE_SCHEMA,
    MESSAGES,
    REPLICATION_OUTBOX,
    now_utc,
    to_us,
)


@pytest.fixture()
def installed(db: Database):
    """The shared database with the outbox writer installed, restored to whatever it had after."""
    previous = db.outbox_writer
    install(db)
    yield db
    db.outbox_writer = previous


@pytest.fixture()
def fresh_db(tmp_path) -> Database:
    """A private, empty database — for the shape of an *empty* outbox, which the shared
    session database never guarantees."""
    fresh = Database.open(tmp_path / "outbox.redb")
    apply_schemas(fresh, {"core": CORE_SCHEMA})
    install(fresh)
    return fresh


def _rows_of(db: Database, tenant: str) -> list[tuple[int, dict]]:
    with db.read() as view:
        return [(key[0], row) for key, row in view.prefix(REPLICATION_OUTBOX) if row["tenant"] == tenant]


def _conversation(tenant: str, conversation_id: str) -> dict:
    return {"tenant": tenant, "conversation_id": conversation_id, "created_at": now_utc()}


# --- install / outbox_writer ---------------------------------------------------------------


def test_install_binds_the_writer_with_the_database_specs(fresh_db):
    writer = fresh_db.outbox_writer
    assert writer is not None
    assert writer.func is replication.outbox_writer
    assert writer.keywords == {"specs": fresh_db.specs}


def test_turn_context_writes_one_envelope_under_the_context_scope(installed, tenant):
    with installed.write_sync(
        CORE.module_id, replicate=Context(tenant=tenant, conversation_id="c1", kind="turn")
    ) as txn:
        txn.put(CONVERSATIONS, (tenant, "c1"), _conversation(tenant, "c1"))
        txn.put(MESSAGES, (tenant, "c1", 1), {"role": "user", "content": "hi"})
        txn.put(BLOBS, (tenant, "blob://" + "a" * 64), {"media_type": "text/plain", "data": b"xyz"})

    rows = _rows_of(installed, tenant)
    assert len(rows) == 1
    _, envelope = rows[0]
    assert envelope["kind"] == "turn"
    assert envelope["conversation_id"] == "c1"
    assert [r["table"] for r in envelope["rows"]] == [CONVERSATIONS.full, MESSAGES.full, BLOBS.full]
    assert envelope["rows"][0]["key"] == [tenant, "c1"]
    # The blob ships as metadata only; its bytes are a blob_ref for the drain to upload first.
    assert "data" not in envelope["rows"][2]["value"]
    assert envelope["blob_refs"] == ["blob://" + "a" * 64]
    assert isinstance(envelope["created_at"], datetime)
    assert len(envelope["turn_id"]) == 32


def test_change_context_reads_the_tenant_off_each_row_and_splits_per_tenant(installed, tenant, tenant2):
    # An anonymous change (replicate=True) has no context tenant: the rows say who they belong to.
    with installed.write_sync(CORE.module_id) as txn:
        txn.put(CONVERSATIONS, (tenant, "c1"), _conversation(tenant, "c1"))
        txn.put(CONVERSATIONS, (tenant2, "c2"), _conversation(tenant2, "c2"))
        txn.delete(CONVERSATIONS, (tenant, "c1"))

    mine, theirs = _rows_of(installed, tenant), _rows_of(installed, tenant2)
    assert len(mine) == 1 and len(theirs) == 1
    assert mine[0][1]["kind"] == "change" and theirs[0][1]["kind"] == "change"
    assert mine[0][1]["conversation_id"] is None
    assert mine[0][1]["blob_refs"] == []
    # Write order kept, the delete as a None value, the other tenant's row not in it.
    assert mine[0][1]["rows"] == [
        {"table": CONVERSATIONS.full, "key": [tenant, "c1"], "value": mine[0][1]["rows"][0]["value"]},
        {"table": CONVERSATIONS.full, "key": [tenant, "c1"], "value": None},
    ]
    assert mine[0][1]["rows"][0]["value"] is not None
    assert theirs[0][1]["rows"] == [
        {"table": CONVERSATIONS.full, "key": [tenant2, "c2"], "value": theirs[0][1]["rows"][0]["value"]}
    ]


def test_change_context_carries_its_conversation_id_without_specs(installed, tenant):
    # Without specs the tenant falls back to the value, then the context — here the value's.
    with installed.write_sync(CORE.module_id, replicate=Context(tenant="ctx-tenant", conversation_id="c9")) as txn:
        txn.put(CONVERSATIONS, (tenant, "c9"), _conversation(tenant, "c9"))
    rows = _rows_of(installed, tenant)
    assert [r["conversation_id"] for _, r in rows] == ["c9"]

    # The bare writer, no specs: a key it cannot read by name, so the value's tenant wins.
    with installed.write_sync(CORE.module_id, replicate=False) as txn:
        journal = replication.ChangeJournal(frozenset({CONVERSATIONS.full}))
        journal.record(CONVERSATIONS.full, (tenant, "c10"), {"tenant": tenant})
        journal.record(CONVERSATIONS.full, ("other", "c11"), {})  # no tenant anywhere -> context's
        replication.outbox_writer(txn, journal, Context(tenant="ctx-tenant", conversation_id="c10"))
    assert [r["rows"][0]["key"] for _, r in _rows_of(installed, tenant) if r["conversation_id"] == "c10"] == [
        [tenant, "c10"]
    ]
    assert [r["rows"][0]["key"] for _, r in _rows_of(installed, "ctx-tenant") if r["conversation_id"] == "c10"] == [
        ["other", "c11"]
    ]


def test_replicate_false_and_non_replicating_tables_write_no_envelope(installed, tenant):
    with installed.write_sync(CORE.module_id, replicate=False) as txn:
        txn.put(CONVERSATIONS, (tenant, "silent"), _conversation(tenant, "silent"))
    assert _rows_of(installed, tenant) == []


# --- enqueue_envelope / _next_id ----------------------------------------------------------


def test_enqueue_envelope_refuses_an_unknown_kind(installed, tenant):
    with installed.write_sync(replicate=False) as txn:
        with pytest.raises(ValueError, match="envelope kind"):
            enqueue_envelope(txn, turn_id="t", tenant=tenant, conversation_id=None, rows=[], blob_refs=[], kind="nope")
    assert set(KINDS) == {"turn", "change", "erase"}


def test_enqueue_envelope_records_the_kind_and_copies_blob_refs(installed, tenant):
    refs = ["blob://1"]
    with installed.write_sync(replicate=False) as txn:
        row_id = enqueue_envelope(
            txn, turn_id="abc", kind="turn", tenant=tenant, conversation_id=None, rows=[{"x": 1}], blob_refs=refs
        )
    refs.append("blob://2")  # mutating the caller's list must not reach the stored row
    with installed.read() as view:
        row = view.get(REPLICATION_OUTBOX, (row_id,))
    assert row["kind"] == "turn" and row["turn_id"] == "abc" and row["conversation_id"] is None
    assert row["rows"] == [{"x": 1}] and row["blob_refs"] == ["blob://1"]


def test_next_id_on_an_empty_outbox_is_the_clock(fresh_db):
    before = to_us(now_utc())
    with fresh_db.write_sync(replicate=False) as txn:
        assert txn.last(REPLICATION_OUTBOX) is None
        row_id = _next_id(txn)
    assert before <= row_id <= to_us(now_utc())


def test_next_id_never_goes_backwards_past_a_future_row(fresh_db, tenant):
    far_future = to_us(now_utc()) + 10**12
    with fresh_db.write_sync(replicate=False) as txn:
        txn.put(REPLICATION_OUTBOX, (far_future,), {"tenant": tenant, "created_at": now_utc()})
        assert _next_id(txn) == far_future + 1
        # A queued envelope takes that id, and the next one follows it — strictly increasing.
        first = enqueue_envelope(
            txn, turn_id="a", kind="turn", tenant=tenant, conversation_id=None, rows=[], blob_refs=[]
        )
        second = enqueue_envelope(
            txn, turn_id="b", kind="turn", tenant=tenant, conversation_id=None, rows=[], blob_refs=[]
        )
    assert (first, second) == (far_future + 1, far_future + 2)


def test_ids_increase_in_commit_order_across_transactions(installed, tenant):
    ids = []
    for i in range(3):
        with installed.write_sync(replicate=False) as txn:
            ids.append(
                enqueue_envelope(
                    txn, turn_id=str(i), kind="turn", tenant=tenant, conversation_id=None, rows=[], blob_refs=[]
                )
            )
    assert ids == sorted(ids) and len(set(ids)) == 3
    assert [i for i, _ in _rows_of(installed, tenant)] == ids


# --- enqueue_erase -----------------------------------------------------------------------


def _queue(db: Database, tenant: str, conversation_id: str | None, n: int = 1) -> list[int]:
    ids = []
    with db.write_sync(replicate=False) as txn:
        for i in range(n):
            ids.append(
                enqueue_envelope(
                    txn,
                    turn_id=f"{tenant}-{conversation_id}-{i}",
                    tenant=tenant,
                    conversation_id=conversation_id,
                    rows=[],
                    blob_refs=[],
                    kind="change",
                )
            )
    return ids


def test_erase_of_a_conversation_drops_only_its_pending_rows_then_queues_the_command(installed, tenant, tenant2):
    _queue(installed, tenant, "c1", n=2)
    keep_mine = _queue(installed, tenant, "c2")
    keep_theirs = _queue(installed, tenant2, "c1")

    with installed.write_sync(replicate=False) as txn:
        erase_id = enqueue_erase(txn, tenant, "c1")

    mine = _rows_of(installed, tenant)
    assert [i for i, _ in mine] == keep_mine + [erase_id]
    assert mine[-1][1] == {
        **mine[-1][1],
        "kind": "erase",
        "tenant": tenant,
        "conversation_id": "c1",
        "rows": [],
        "blob_refs": [],
    }
    # The other tenant's same-named conversation is untouched.
    assert [i for i, _ in _rows_of(installed, tenant2)] == keep_theirs


def test_erase_of_a_tenant_drops_every_pending_row_of_it(installed, tenant, tenant2):
    _queue(installed, tenant, "c1")
    _queue(installed, tenant, None)
    theirs = _queue(installed, tenant2, None)

    with installed.write_sync(replicate=False) as txn:
        erase_id = enqueue_erase(txn, tenant)

    mine = _rows_of(installed, tenant)
    assert [(i, r["kind"], r["conversation_id"]) for i, r in mine] == [(erase_id, "erase", None)]
    assert [i for i, _ in _rows_of(installed, tenant2)] == theirs


def test_erase_without_an_aggregate_queues_nothing_unless_rows_were_pending(installed, tenant):
    with installed.write_sync(replicate=False) as txn:
        assert enqueue_erase(txn, tenant, replicating=False) is None
    assert _rows_of(installed, tenant) == []

    # Rows left from when an aggregate existed: the erase follows them out so a returning
    # aggregate never keeps what was erased.
    _queue(installed, tenant, "c1")
    with installed.write_sync(replicate=False) as txn:
        erase_id = enqueue_erase(txn, tenant, replicating=False)
    assert erase_id is not None
    assert [(i, r["kind"]) for i, r in _rows_of(installed, tenant)] == [(erase_id, "erase")]


# --- the drain side: pending / acknowledge / depth ------------------------------------------


def test_pending_returns_the_head_in_commit_order_up_to_the_batch_size(fresh_db, tenant):
    ids = _queue(fresh_db, tenant, "c1", n=DRAIN_BATCH_SIZE + 5)
    with fresh_db.read() as view:
        batch = pending(view)
        two = pending(view, limit=2)
    assert [i for i, _ in batch] == ids[:DRAIN_BATCH_SIZE]
    assert [i for i, _ in two] == ids[:2]
    assert all(row["tenant"] == tenant for _, row in batch)


def test_acknowledge_removes_rows_and_is_idempotent_for_ids_already_gone(fresh_db, tenant, tenant2):
    mine = _queue(fresh_db, tenant, "c1", n=3)
    theirs = _queue(fresh_db, tenant2, "c1", n=1)

    with fresh_db.write_sync(replicate=False) as txn:
        assert acknowledge(txn, mine[:2]) == 2
    with fresh_db.write_sync(replicate=False) as txn:
        # Already gone plus one never issued: nothing removed, nothing raised.
        assert acknowledge(txn, mine[:2] + [mine[-1] + 10**6]) == 0
    with fresh_db.read() as view:
        assert [i for i, _ in pending(view)] == [mine[2]] + theirs
    with fresh_db.write_sync(replicate=False) as txn:
        assert acknowledge(txn, []) == 0


def test_depth_is_the_count_and_the_oldest_created_at(fresh_db, tenant):
    with fresh_db.read() as view:
        assert depth(view) == (0, None)

    ids = _queue(fresh_db, tenant, "c1", n=3)
    with fresh_db.read() as view:
        count, oldest = depth(view)
        head = view.get(REPLICATION_OUTBOX, (ids[0],))
    assert count == 3
    assert oldest == head["created_at"]
    assert isinstance(oldest, datetime)

    with fresh_db.write_sync(replicate=False) as txn:
        acknowledge(txn, ids)
    with fresh_db.read() as view:
        assert depth(view) == (0, None)
