"""The async store surface: `a<name>` wrappers must behave exactly like their sync counterparts.

Runs on the shared embedded-database ``db_conn`` fixture. Each wrapper runs its sync body on a
worker thread (reads over MVCC snapshots, writes through the database's fair writer gate), so
these are thin round-trips — the sync behaviour itself is covered by ``test_serve_store.py`` /
``test_history_erasure.py``; here we pin the async API's contract: same results, awaitable from
the event loop, sync callers untouched.
"""

from __future__ import annotations

from rb2.core.store import AguiStore
from rb2.history.blobs import RecordBlobStore
from rb2.history.retention import aerase_conversation


def _event(event_type: str, **fields) -> dict:
    return {"type": event_type, **fields}


async def test_aget_conversation_and_aload_events_match_sync(db_conn, tenant):
    store = AguiStore(db_conn, sdk="pydantic_ai")
    with store.turn(tenant, "c1"):
        store.append_events(tenant, "c1", 0, "run-1", [_event("RUN_STARTED"), _event("RUN_FINISHED")])

    assert await store.aget_conversation(tenant, "c1") == store.get_conversation(tenant, "c1")
    assert await store.aload_events(tenant, "c1") == store.load_events(tenant, "c1")
    assert await store.aget_conversation(tenant, "missing") is None


async def test_alist_conversations_matches_sync(db_conn, tenant):
    store = AguiStore(db_conn)
    for cid in ("c1", "c2"):
        with store.turn(tenant, cid):
            store.append_events(tenant, cid, 0, None, [_event("RUN_STARTED")])

    listed = await store.alist_conversations(tenant, "someone", allow_null_owner=True)
    assert listed == store.list_conversations(tenant, "someone", allow_null_owner=True)
    assert {r["conversation_id"] for r in listed} == {"c1", "c2"}


async def test_arename_conversation(db_conn, tenant):
    store = AguiStore(db_conn)
    store.ensure_conversation(tenant, "c1")

    assert await store.arename_conversation(tenant, "c1", "Renamed async", "someone", allow_null_owner=True) is True
    assert store.get_conversation(tenant, "c1")["title"] == "Renamed async"
    assert await store.arename_conversation(tenant, "missing", "x", "someone", allow_null_owner=True) is False


async def test_blob_aput_aget_roundtrip(db_conn, tenant):
    blobs = RecordBlobStore(db_conn)
    ref = await blobs.aput(b"bytes", "application/octet-stream", tenant_id=tenant)

    assert ref == blobs.put(b"bytes", "application/octet-stream", tenant_id=tenant)  # content-addressed
    assert await blobs.aget(ref, tenant_id=tenant) == (b"bytes", "application/octet-stream")


async def test_concurrent_wrappers_on_one_database_are_safe(db_conn, tenant):
    """Many a* calls awaited concurrently against ONE Database must all come back correct: reads
    run over MVCC snapshots (never block), and the concurrent writes queue through the per-loop
    writer gate instead of interleaving. This is the new-model version of the old psycopg
    conn_lock test — the serialisation moved from a per-connection asyncio lock into rb2.db."""
    import asyncio

    store = AguiStore(db_conn)
    blobs = RecordBlobStore(db_conn)

    with store.turn(tenant, "c1"):
        store.append_events(tenant, "c1", 0, None, [_event("RUN_STARTED")])
    ref = blobs.put(b"locked", "text/plain", tenant_id=tenant)

    results = await asyncio.gather(
        store.aload_events(tenant, "c1"),
        blobs.aget(ref, tenant_id=tenant),
        store.aget_conversation(tenant, "c1"),
        store.alist_conversations(tenant, "someone", allow_null_owner=True),
        # writes racing the reads above: each is one short transaction behind the writer gate
        blobs.aput(b"written concurrently", "text/plain", tenant_id=tenant),
        store.arename_conversation(tenant, "c1", "Renamed under load", "someone", allow_null_owner=True),
    )
    assert [r["event"] for r in results[0]] == [{"type": "RUN_STARTED"}]
    assert results[1] == (b"locked", "text/plain")
    assert results[2]["conversation_id"] == "c1"
    assert {r["conversation_id"] for r in results[3]} == {"c1"}
    assert await blobs.aget(results[4], tenant_id=tenant) == (b"written concurrently", "text/plain")
    assert results[5] is True
    assert store.get_conversation(tenant, "c1")["title"] == "Renamed under load"


async def test_aerase_conversation_leaves_gravestone(db_conn, tenant):
    store = AguiStore(db_conn)
    with store.turn(tenant, "doomed"):
        store.append_events(tenant, "doomed", 0, None, [_event("RUN_STARTED")])

    counts = await aerase_conversation(db_conn, tenant, "doomed")
    assert counts["conversation"] == 1
    assert store.get_conversation(tenant, "doomed") is None  # gravestone reads as nonexistent
    assert (await aerase_conversation(db_conn, tenant, "doomed"))["conversation"] == 0  # idempotent
