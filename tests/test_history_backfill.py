"""The backfill walk (``history/backfill.py``): rows on disk re-read as the turn envelopes the
aggregate expects (ADR 0032).

Every test seeds its own fresh file so the counts in a :class:`BackfillReport` are exact: scoped
rows become per-turn envelopes plus one snapshot per conversation, scope-less rows become per-tenant
chunks shipped first, blob bytes reach the sink before the envelope that references them, and the
deterministic turn ids make a re-run idempotent. ``JsonlSink`` is checked against the bundle it
writes; ``OutboxSink`` against the outbox rows it enqueues.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from rb2.auth import AUTH_SCHEMA
from rb2.auth.tables import SESSIONS, USERS
from rb2.core.schemas import installed_schemas
from rb2.db import Database, Schema, TableRef, TableSpec, apply_schemas
from rb2.history import backfill as bf
from rb2.history.backfill import (
    BackfillReport,
    Envelope,
    JsonlSink,
    OutboxSink,
    backfill,
)
from rb2.history.host_schema import HOST_SCHEMA
from rb2.history.replication import pending
from rb2.history.tables import (
    AGUI_EVENTS,
    BLOBS,
    CONVERSATION_BLOBS,
    CONVERSATIONS,
    CORE_SCHEMA,
    LLM_CALLS,
    MESSAGES,
    TURNS,
)

SCHEMAS = {"core": CORE_SCHEMA, "auth": AUTH_SCHEMA}
BLOB_REF = "blob://" + "a" * 64
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


class ListSink:
    """Records what it is handed, in order — the sink a unit test diffs against."""

    def __init__(self) -> None:
        self.batches: list[list[Envelope]] = []
        self.blobs: list[tuple[str, str, str, bytes]] = []

    def ship(self, envelopes: list[Envelope]) -> None:
        self.batches.append(envelopes)

    def put_blob(self, tenant: str, blob_ref: str, media_type: str, data: bytes) -> None:
        self.blobs.append((tenant, blob_ref, media_type, data))

    @property
    def envelopes(self) -> list[Envelope]:
        return [env for batch in self.batches for env in batch]


@pytest.fixture()
def fresh_db(tmp_path) -> Database:
    db = Database.open(tmp_path / "backfill.redb")
    apply_schemas(db, SCHEMAS)
    return db


def seed_conversation(db: Database, tenant: str, conversation_id: str, *, with_blob: bool = True) -> None:
    """One conversation with two turns spread over every scoped table shape, plus a linked blob."""
    with db.write_sync() as txn:
        txn.put(CONVERSATIONS, (tenant, conversation_id), {"title": "hi", "created_at": T0})
        txn.put(TURNS, (tenant, conversation_id, 0, 0), {"status": "ok"})
        txn.put(TURNS, (tenant, conversation_id, 1, 0), {"status": "ok"})
        txn.put(LLM_CALLS, (tenant, conversation_id, 1, 0), {"model": "m"})
        txn.put(AGUI_EVENTS, (tenant, conversation_id, 1), {"turn_index": 0, "event_type": "x"})
        txn.put(AGUI_EVENTS, (tenant, conversation_id, 2), {"turn_index": 1, "event_type": "y"})
        txn.put(MESSAGES, (tenant, conversation_id, 1), {"turn_index": 0, "role": "user"})
        # A message without a turn index belongs to the conversation as a whole.
        txn.put(MESSAGES, (tenant, conversation_id, 2), {"turn_index": None, "role": "system"})
        if with_blob:
            txn.put(
                BLOBS,
                (tenant, BLOB_REF),
                {"media_type": "text/plain", "byte_size": 3, "storage": "redb", "data": b"abc", "created_at": T0},
            )
            txn.put(CONVERSATION_BLOBS, (tenant, conversation_id, BLOB_REF), {"link": True, "mention": False})


def seed_users(db: Database, *user_ids: str) -> None:
    with db.write_sync() as txn:
        for uid in user_ids:
            txn.put(USERS, (uid,), {"email": f"{uid}@example.com"})


# --- end to end ----------------------------------------------------------------------------------


def test_backfill_reconstructs_turns_snapshot_and_chunks(fresh_db):
    seed_conversation(fresh_db, "t1", "c1")
    seed_users(fresh_db, "u1", "u2")
    sink = ListSink()

    report = backfill(fresh_db, sink, schemas=SCHEMAS)

    assert report.tenants == [None, "t1"]
    assert report.conversations == 1
    assert report.orphan_conversations == 0
    assert report.turn_envelopes == 2
    assert report.snapshot_envelopes == 1
    assert report.chunk_envelopes == 2  # auth/users (global) and core/blobs (t1)
    assert report.blobs == 1
    assert report.missing_tables == []
    assert report.envelopes == 5
    assert report.rows == 12
    assert report.as_dict()["envelopes"] == 5

    # Blob bytes reach the sink before any envelope.
    assert sink.blobs == [("t1", BLOB_REF, "text/plain", b"abc")]

    ids = [env.turn_id for env in sink.envelopes]
    assert ids == [
        "backfill:-:auth/users:0",
        "backfill:t1:core/blobs:0",
        "backfill:t1:c1:0",
        "backfill:t1:c1:1",
        "backfill:t1:c1:snapshot",
    ]
    users, blobs, turn0, turn1, snapshot = sink.envelopes

    assert users.tenant is None and users.conversation_id is None and users.kind == "change"
    assert [r["key"] for r in users.rows] == [{"user_id": "u1"}, {"user_id": "u2"}]
    assert blobs.tenant == "t1" and blobs.rows[0]["key"] == {"tenant": "t1", "blob_ref": BLOB_REF}

    assert turn0.kind == "turn" and turn0.lease_generation == 0 and turn0.conversation_id == "c1"
    assert sorted(r["table"] for r in turn0.rows) == ["core/agui_events", "core/messages", "core/turns"]
    assert sorted(r["table"] for r in turn1.rows) == ["core/agui_events", "core/llm_calls", "core/turns"]
    assert {"tenant": "t1", "conversation_id": "c1", "turn_index": 1, "call_index": 0} in [r["key"] for r in turn1.rows]

    assert snapshot.kind == "change"
    snapshot_tables = sorted(r["table"] for r in snapshot.rows)
    assert snapshot_tables == ["core/conversation_blobs", "core/conversations", "core/messages"]
    assert snapshot.blob_refs == [BLOB_REF]
    assert snapshot.as_dict()["turn_id"] == "backfill:t1:c1:snapshot"


def test_backfill_dry_run_counts_without_touching_the_sink(fresh_db):
    seed_conversation(fresh_db, "t1", "c1")
    sink = ListSink()
    report = backfill(fresh_db, sink, schemas=SCHEMAS, dry_run=True)
    assert report.envelopes == 4 and report.blobs == 1
    assert sink.batches == [] and sink.blobs == []


def test_backfill_scoped_to_one_tenant_ignores_the_other(fresh_db):
    seed_conversation(fresh_db, "t1", "c1")
    seed_conversation(fresh_db, "t2", "c2")
    seed_users(fresh_db, "u1")
    sink = ListSink()

    report = backfill(fresh_db, sink, schemas=SCHEMAS, tenant="t2")

    assert report.conversations == 1
    assert report.blobs == 1 and sink.blobs[0][0] == "t2"
    # Global rows still ship — a tenant's conversations refer to users — but t1's never do.
    tenants = {env.tenant for env in sink.envelopes}
    assert tenants == {None, "t2"}
    assert sorted(report.tenants, key=str) == [None, "t2"]
    assert {env.conversation_id for env in sink.envelopes} == {None, "c2"}


def test_backfill_walks_both_tenants_in_key_order(fresh_db):
    seed_conversation(fresh_db, "t2", "c2", with_blob=False)
    seed_conversation(fresh_db, "t1", "c1", with_blob=False)
    sink = ListSink()
    report = backfill(fresh_db, sink, schemas=SCHEMAS)
    assert report.tenants == ["t1", "t2"]
    assert report.conversations == 2 and report.blobs == 0 and report.chunk_envelopes == 0
    assert [env.turn_id for env in sink.envelopes] == [
        "backfill:t1:c1:0",
        "backfill:t1:c1:1",
        "backfill:t1:c1:snapshot",
        "backfill:t2:c2:0",
        "backfill:t2:c2:1",
        "backfill:t2:c2:snapshot",
    ]


def test_backfill_reports_orphans_and_missing_tables(fresh_db):
    # A turn row whose conversation has no ``core/conversations`` row ships all the same.
    with fresh_db.write_sync() as txn:
        txn.put(TURNS, ("t1", "ghost", 0, 0), {"status": "ok"})
    extra = Schema(version=1, tables=[TableSpec("later", key=("tenant", "k"))])
    sink = ListSink()

    report = backfill(fresh_db, sink, schemas={**SCHEMAS, "ext": extra})

    assert report.missing_tables == ["ext/later"]
    assert report.conversations == 1 and report.orphan_conversations == 1
    assert report.turn_envelopes == 1 and report.snapshot_envelopes == 0
    assert [env.turn_id for env in sink.envelopes] == ["backfill:t1:ghost:0"]


def test_backfill_skips_blobs_stored_off_database(fresh_db):
    with fresh_db.write_sync() as txn:
        txn.put(BLOBS, ("t1", BLOB_REF), {"media_type": "x", "storage": "gcs", "uri": "gs://b/k", "data": None})
    sink = ListSink()
    report = backfill(fresh_db, sink, schemas=SCHEMAS)
    assert report.blobs == 0 and sink.blobs == []
    assert report.chunk_envelopes == 1  # the metadata row still replicates


def test_backfill_flushes_in_batches(fresh_db, monkeypatch):
    monkeypatch.setattr(bf, "BATCH_ENVELOPES", 2)
    seed_conversation(fresh_db, "t1", "c1")  # 4 envelopes: blobs chunk, 2 turns, snapshot
    sink = ListSink()
    backfill(fresh_db, sink, schemas=SCHEMAS)
    assert [len(b) for b in sink.batches] == [2, 2]


def test_backfill_pages_through_a_table(fresh_db, monkeypatch):
    monkeypatch.setattr(bf, "PAGE_ROWS", 2)
    seed_users(fresh_db, *[f"u{i}" for i in range(5)])
    sink = ListSink()
    report = backfill(fresh_db, sink, schemas=SCHEMAS)
    assert report.rows == 5
    assert [r["key"]["user_id"] for r in sink.envelopes[0].rows] == ["u0", "u1", "u2", "u3", "u4"]


# --- the resolvers -------------------------------------------------------------------------------


def test_chunk_envelopes_split_at_the_chunk_boundary_per_tenant(fresh_db, monkeypatch):
    monkeypatch.setattr(bf, "CHUNK_ROWS", 2)
    with fresh_db.write_sync() as txn:
        for tenant, n in (("t1", 3), ("t2", 2)):
            for i in range(n):
                txn.put(BLOBS, (tenant, f"blob://{i}"), {"storage": "gcs", "data": None})
    spec = BLOBS.spec
    with fresh_db.read() as view:
        envs = list(bf._chunk_envelopes(view, BLOBS, spec, None))
    assert [(e.turn_id, len(e.rows)) for e in envs] == [
        ("backfill:t1:core/blobs:0", 2),
        ("backfill:t2:core/blobs:0", 2),
        ("backfill:t1:core/blobs:1", 1),
    ]
    with fresh_db.read() as view:
        only_t2 = list(bf._chunk_envelopes(view, BLOBS, spec, "t2"))
    assert [e.turn_id for e in only_t2] == ["backfill:t2:core/blobs:0"]


def test_chunk_envelopes_filter_by_value_tenant_when_the_key_has_none(fresh_db):
    """A global-keyed table whose value names a tenant is filtered row by row under ``--tenant``."""
    with fresh_db.write_sync() as txn:
        txn.put(SESSIONS, ("s1",), {"user_id": "u", "tenant_id": "t1"})
        txn.put(SESSIONS, ("s2",), {"user_id": "u", "tenant_id": "t2"})
        txn.put(SESSIONS, ("s3",), {"user_id": "u"})
    with fresh_db.read() as view:
        envs = list(bf._chunk_envelopes(view, SESSIONS, SESSIONS.spec, "t1"))
    # The t1 session and the tenant-less one; t2's is skipped.
    assert [(e.tenant, [r["key"]["session_id"] for r in e.rows]) for e in envs] == [("t1", ["s1"]), (None, ["s3"])]


def test_tenant_of_prefers_key_columns_then_value_then_none():
    keyed = TableSpec("a", key=("tenant", "x"))
    assert bf._tenant_of(keyed, ("t1", "x"), {"tenant_id": "other"}) == "t1"
    keyed_id = TableSpec("b", key=("x", "tenant_id"))
    assert bf._tenant_of(keyed_id, ("x", "t2"), {}) == "t2"
    unkeyed = TableSpec("c", key=("x",))
    assert bf._tenant_of(unkeyed, ("x",), {"tenant_id": 7}) == "7"
    assert bf._tenant_of(unkeyed, ("x",), {"tenant": "t3"}) == "t3"
    assert bf._tenant_of(unkeyed, ("x",), {"tenant_id": None}) is None
    assert bf._tenant_of(unkeyed, ("x",), {}) is None


def test_turn_index_of_reads_key_column_or_value_field():
    assert bf._turn_index_of(TURNS.spec, ("t", "c", 4, 0), {}) == 4
    assert bf._turn_index_of(MESSAGES.spec, ("t", "c", 1), {"turn_index": 2}) == 2
    assert bf._turn_index_of(MESSAGES.spec, ("t", "c", 1), {"turn_index": None}) is None
    assert bf._turn_index_of(MESSAGES.spec, ("t", "c", 1), {"turn_index": "2"}) is None
    assert bf._turn_index_of(MESSAGES.spec, ("t", "c", 1), {"turn_index": True}) is None
    assert bf._turn_index_of(CONVERSATIONS.spec, ("t", "c"), {}) is None


def test_conversation_envelopes_walk_and_filter_a_non_prefixable_table(fresh_db):
    """A scoped table keyed (conversation_id, ...) without a leading tenant column, or a tenant-less
    walk, can't be prefix-scanned: it is read whole and filtered by conversation and tenant."""
    ext = Schema(version=1, tables=[TableSpec("state", key=("conversation_id", "k"))])
    apply_schemas(fresh_db, {"ext": ext})
    state = TableRef("ext", "state", spec=ext.tables[0])
    with fresh_db.write_sync() as txn:
        txn.put(state, ("c1", "a"), {"tenant_id": "t1"})
        txn.put(state, ("c1", "b"), {"tenant_id": "t2"})
        txn.put(state, ("c2", "a"), {"tenant_id": "t1"})
        txn.put(state, ("c1", "z"), {})  # tenant-less
    scoped = [(state, state.spec)]
    with fresh_db.read() as view:
        turns, snapshot = bf._conversation_envelopes(view, scoped, "t1", "c1")
        _, global_snapshot = bf._conversation_envelopes(view, scoped, None, "c1")
    assert turns == []
    assert [r["key"] for r in snapshot.rows] == [{"conversation_id": "c1", "k": "a"}]
    assert [r["key"] for r in global_snapshot.rows] == [{"conversation_id": "c1", "k": "z"}]
    assert global_snapshot.turn_id == "backfill:-:c1:snapshot" and global_snapshot.tenant is None


def test_conversations_lists_known_rows_first_then_orphans(fresh_db):
    with fresh_db.write_sync() as txn:
        txn.put(CONVERSATIONS, ("t1", "c2"), {})
        txn.put(CONVERSATIONS, ("t1", "c1"), {})
        txn.put(TURNS, ("t1", "c1", 0, 0), {})
        txn.put(TURNS, ("t1", "orphan", 0, 0), {})
        txn.put(TURNS, ("t2", "orphan", 0, 0), {})
    scoped = [(CONVERSATIONS, CONVERSATIONS.spec), (TURNS, TURNS.spec)]
    with fresh_db.read() as view:
        everything = list(bf._conversations(view, scoped, None))
        t2_only = list(bf._conversations(view, scoped, "t2"))
    assert everything == [("t1", "c1", True), ("t1", "c2", True), ("t1", "orphan", False), ("t2", "orphan", False)]
    assert t2_only == [("t2", "orphan", False)]


def test_conversations_filter_a_non_prefixable_table_by_value_tenant(fresh_db):
    ext = Schema(version=1, tables=[TableSpec("state", key=("conversation_id", "k"))])
    apply_schemas(fresh_db, {"ext": ext})
    state = TableRef("ext", "state", spec=ext.tables[0])
    with fresh_db.write_sync() as txn:
        txn.put(state, ("c1", "a"), {"tenant_id": "t1"})
        txn.put(state, ("c2", "a"), {"tenant_id": "t2"})
    with fresh_db.read() as view:
        assert list(bf._conversations(view, [(state, state.spec)], "t2")) == [("t2", "c2", False)]


def test_note_tenant_dedups_in_first_seen_order():
    report = BackfillReport()
    for t in ("b", None, "a", "b", None):
        bf._note_tenant(report, t)
    assert report.tenants == ["b", None, "a"]


def test_installed_schemas_is_core_plus_whatever_declares_one():
    """``auth`` used to be named here beside ``core``. It is an extension like any other now
    (ADR 0039), so it arrives by discovery — which is why a *pinned* set that does not include
    it gets no ``auth`` tables, and the default (entry-point discovery) does."""

    class Ext:
        def __init__(self, id, schema):
            self.id, self.schema = id, schema

    ext_schema = Schema(version=1, tables=[TableSpec("t", key=("k",))])
    schemas = installed_schemas({"x": Ext("x", ext_schema), "y": Ext("y", None)})
    assert schemas == {"core": CORE_SCHEMA, "host": HOST_SCHEMA, "x": ext_schema}

    # Entry-point discovery is the default: core always, and auth because rb2-auth is installed
    # in this workspace — through the same door as every other extension, not a special case.
    discovered = installed_schemas()
    assert discovered["core"] is CORE_SCHEMA
    assert discovered["auth"] is AUTH_SCHEMA


# --- sinks ---------------------------------------------------------------------------------------


def test_jsonl_sink_writes_a_bundle_with_blobs_beside_it(fresh_db, tmp_path):
    seed_conversation(fresh_db, "t1", "c1")
    out = tmp_path / "bundle" / "backfill.jsonl"
    sink = JsonlSink(out)
    try:
        report = backfill(fresh_db, sink, schemas=SCHEMAS)
    finally:
        sink.close()

    lines = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == report.envelopes == 4
    assert [line["turn_id"] for line in lines] == [
        "backfill:t1:core/blobs:0",
        "backfill:t1:c1:0",
        "backfill:t1:c1:1",
        "backfill:t1:c1:snapshot",
    ]
    blob_row = lines[0]["rows"][0]["value"]
    # Datetimes travel as ISO-8601 and bytes as ``{"$bytes": ...}`` — the wire format.
    assert blob_row["created_at"] == T0.isoformat()
    assert blob_row["data"] == {"$bytes": "YWJj"}
    assert lines[3]["blob_refs"] == [BLOB_REF] and lines[3]["lease_generation"] == 0

    blob_file = out.with_name("backfill.jsonl.blobs") / "t1" / BLOB_REF.replace("/", "_")
    assert blob_file.read_bytes() == b"abc"
    assert json.loads(blob_file.with_suffix(blob_file.suffix + ".json").read_text()) == {
        "blob_ref": BLOB_REF,
        "media_type": "text/plain",
        "byte_size": 3,
    }


def test_outbox_sink_enqueues_each_batch_as_outbox_rows(db, tenant):
    sink = OutboxSink(db)
    env = Envelope(
        turn_id=f"backfill:{tenant}:c1:0",
        tenant=tenant,
        conversation_id="c1",
        rows=[
            {
                "table": "core/turns",
                "key": {"tenant": tenant, "conversation_id": "c1", "turn_index": 0, "sub": 0},
                "value": {"status": "ok"},
            }
        ],
    )
    chunk = Envelope(turn_id=f"backfill:{tenant}:core/blobs:0", tenant=tenant, conversation_id=None, kind="change")
    sink.ship([env, chunk])
    sink.put_blob(tenant, BLOB_REF, "text/plain", b"abc")  # a no-op: the bytes are already in the file
    sink.close()
    assert sink.enqueued == 2

    with db.read() as view:
        mine = [row for _, row in pending(view, limit=10_000) if row["tenant"] == tenant]
    assert [(r["turn_id"], r["kind"], r["conversation_id"]) for r in mine] == [
        (env.turn_id, "turn", "c1"),
        (chunk.turn_id, "change", None),
    ]
    # Keys are re-flattened into the outbox's positional form, in key-column order.
    assert mine[0]["rows"] == [{"table": "core/turns", "key": [tenant, "c1", 0, 0], "value": {"status": "ok"}}]
    assert mine[0]["blob_refs"] == []
