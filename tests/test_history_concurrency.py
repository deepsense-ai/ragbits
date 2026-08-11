"""Concurrency tests for the write path: two clients driving the same conversation at once.

The durability contract changed shape with the embedded database: concurrent turns serialise on
redb's ONE exclusive writer (``store.turn(...)`` holds a write transaction end-to-end), which is
what makes the last-key+1 seq/turn_index allocation race-free; retried persists dedup on the
SDK-native id; and ``claude_sessions`` appends dedup on ``entry_uuid`` inside the same exclusive
writer. These tests prove each claim under real contention: every writer runs in its own thread
with its own store instance over the ONE shared Database (a store must not be shared by
concurrent turns), and a barrier lines the writers up so they hit the conversation together on
every round. Synthetic records only — no agent SDK, no network.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from rb2.history.retention import purge_conversation_data
from rb2.history.stores import OpenAIAgentsStore
from rb2.history.tables import (
    AGUI_EVENTS,
    CLAUDE_SESSIONS,
    CONVERSATIONS,
    CONVERSATIONS_BY_UPDATED,
    CORE,
    CORE_SCHEMA,
    MESSAGES,
    TURNS,
    now_utc,
    to_us,
)
from rb2.serve.session_store import RedbSessionStore
from rb2.serve.store import AguiStore
from rb2.db import Database, apply_schemas

WRITERS = 2
ROUNDS = 5


def _run_writers(worker) -> list:
    """Run ``worker(writer_index)`` in WRITERS threads, re-raising any worker exception."""
    with ThreadPoolExecutor(max_workers=WRITERS) as pool:
        return [f.result() for f in [pool.submit(worker, w) for w in range(WRITERS)]]


def test_concurrent_turns_get_distinct_seq_and_turn_index(db_conn, tenant):
    """Two clients persisting turns to the same conversation never collide on seq or turn_index.

    Round 0 also exercises the bootstrap race: both writers ensure_conversation() the same brand-new
    conversation inside their first turn() transaction.
    """
    barrier = threading.Barrier(WRITERS)

    def worker(writer: int) -> None:
        store = OpenAIAgentsStore(db_conn)
        for round_no in range(ROUNDS):
            barrier.wait()
            with store.turn(tenant, "c1"):
                turn_index = store.next_turn_index(tenant, "c1")
                store.append_items(
                    tenant,
                    "c1",
                    turn_index,
                    [
                        {"role": "user", "content": f"hi {writer}/{round_no}"},
                        {
                            "type": "message",
                            "role": "assistant",
                            "id": f"m-{writer}-{round_no}",
                            "content": [{"type": "output_text", "text": "hello"}],
                        },
                    ],
                )
                store.append_usage(
                    tenant, "c1", turn_index, "m", {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
                )

    _run_writers(worker)

    with db_conn.read() as view:
        turn_indexes = [key[2] for key, _ in view.prefix(TURNS, tenant, "c1")]
        seqs = [key[2] for key, _ in view.prefix(MESSAGES, tenant, "c1")]
    assert len(turn_indexes) == WRITERS * ROUNDS
    assert len(set(turn_indexes)) == WRITERS * ROUNDS  # no two turns share an index
    assert sorted(turn_indexes) == list(range(WRITERS * ROUNDS))  # gap-free allocation
    assert len(seqs) == WRITERS * ROUNDS * 2
    assert sorted(seqs) == list(range(WRITERS * ROUNDS * 2))  # no seq collisions, gap-free


def test_concurrent_retry_of_same_turn_dedups_on_native_id(db_conn, tenant):
    """Two clients replaying the *same* turn (crash-retry race) write it exactly once.

    Both persist identical native items concurrently; the native-id dedup index must let exactly
    one copy through, whichever writer wins the exclusive writer first.
    """
    barrier = threading.Barrier(WRITERS)
    items = [
        {"type": "message", "role": "assistant", "id": "msg_dup", "content": [{"type": "output_text", "text": "a"}]},
        {"type": "function_call", "name": "t", "call_id": "c", "id": "fc_dup"},
    ]

    def worker(writer: int) -> int:
        store = OpenAIAgentsStore(db_conn)
        barrier.wait()
        with store.turn(tenant, "c1"):
            return store.append_items(tenant, "c1", 0, items)

    written = _run_writers(worker)

    assert sorted(written) == [0, 2]  # one writer lands the turn, the other's retry is a no-op
    with db_conn.read() as view:
        assert len(view.prefix(MESSAGES, tenant, "c1")) == len(items)


def test_concurrent_agui_event_turns_get_distinct_seq(db_conn, tenant):
    """The serve path's event log has the same guarantee: (tenant, conversation, seq) is the key,
    so a seq race between two concurrent turns would overwrite rows — distinct seqs prove the
    exclusive writer serialised the allocation."""
    barrier = threading.Barrier(WRITERS)
    events_per_turn = 10

    def worker(writer: int) -> None:
        store = AguiStore(db_conn, sdk="pydantic_ai")
        for round_no in range(ROUNDS):
            barrier.wait()
            with store.turn(tenant, "c1"):
                turn_index = store.next_turn_index(tenant, "c1")
                events = [
                    {"type": "TEXT_MESSAGE_CONTENT", "delta": f"{writer}/{round_no}/{i}"}
                    for i in range(events_per_turn)
                ]
                store.append_events(tenant, "c1", turn_index, f"run-{writer}-{round_no}", events)

    _run_writers(worker)

    with db_conn.read() as view:
        rows = view.prefix(AGUI_EVENTS, tenant, "c1")
    seqs = [key[2] for key, _ in rows]
    assert len(rows) == WRITERS * ROUNDS * events_per_turn
    assert len(set(seqs)) == len(rows)
    assert len({row["turn_index"] for _, row in rows}) == WRITERS * ROUNDS


def test_rename_serialises_with_an_inflight_purge(db_conn, tenant):
    """A rename racing a retention purge must wait out the purge's write transaction instead of
    writing concurrently with it — proving ``rename_conversation`` participates in the same
    serialisation discipline (the one exclusive writer) as every other lifecycle operation."""
    store = AguiStore(db_conn, sdk="pydantic_ai")
    with store.turn(tenant, "c1"):
        store.append_events(tenant, "c1", 0, "r-0", [{"type": "RUN_STARTED"}])
    assert store.rename_conversation(tenant, "c1", "Old title", "someone", allow_null_owner=True)

    barrier = threading.Barrier(2)

    def purger() -> None:
        # Holds the exclusive writer across the barrier + sleep, then clears the title — the
        # shape of a purge's replay class taking the derived title with the transcript.
        with db_conn.write_sync(CORE.module_id) as txn:
            barrier.wait()  # renamer is now blocked behind the exclusive writer
            time.sleep(0.3)
            row = txn.get(CONVERSATIONS, (tenant, "c1"))
            row["title"] = None
            txn.put(CONVERSATIONS, (tenant, "c1"), row)

    def renamer() -> bool:
        barrier.wait()  # fires while the purger holds the writer
        # "c1" was created via store.turn() with no principal, so it has no owner (None) —
        # allow_null_owner=True is what an auth-disabled dev server would pass here.
        return AguiStore(db_conn, sdk="pydantic_ai").rename_conversation(
            tenant, "c1", "New title", "someone", allow_null_owner=True
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        p, r = pool.submit(purger), pool.submit(renamer)
        p.result()
        renamed = r.result()

    assert renamed is True
    with db_conn.read() as view:
        # The renamer blocked on the purger's transaction and ran after it committed — its title wins.
        assert view.get(CONVERSATIONS, (tenant, "c1"))["title"] == "New title"


def test_purge_serialises_with_inflight_turn_and_skips_revived_conversation(db_conn, tenant):
    """A retention purge racing a turn of the same conversation must wait out the turn's write
    transaction — and once it has the writer, the re-checked ``updated_at`` (bumped by the turn)
    fails the TTL, so the just-revived conversation is skipped, not purged."""
    store = AguiStore(db_conn, sdk="pydantic_ai")
    with store.turn(tenant, "c1"):
        store.append_events(tenant, "c1", 0, "r-0", [{"type": "RUN_STARTED"}, {"type": "RUN_FINISHED"}])
    with db_conn.write_sync(CORE.module_id) as txn:  # age it far past any TTL
        row = txn.get(CONVERSATIONS, (tenant, "c1"))
        txn.delete(CONVERSATIONS_BY_UPDATED, (tenant, to_us(row["updated_at"]), "c1"))
        row["updated_at"] = now_utc() - timedelta(days=100)
        txn.put(CONVERSATIONS_BY_UPDATED, (tenant, to_us(row["updated_at"]), "c1"), {})
        txn.put(CONVERSATIONS, (tenant, "c1"), row)

    barrier = threading.Barrier(2)

    def writer() -> None:
        s = AguiStore(db_conn, sdk="pydantic_ai")
        with s.turn(tenant, "c1"):  # holds the exclusive writer across the barrier + sleep
            barrier.wait()
            time.sleep(0.3)
            s.append_events(tenant, "c1", 1, "r-1", [{"type": "RUN_STARTED"}])

    def purger() -> dict:
        barrier.wait()  # fires while the writer holds the transaction
        return purge_conversation_data(db_conn, tenant, "c1", replay=True, memory=True, idle_days=90)

    with ThreadPoolExecutor(max_workers=2) as pool:
        w, p = pool.submit(writer), pool.submit(purger)
        w.result()
        counts = p.result()

    assert counts["skipped_active"] == 1  # blocked on the writer, then saw the fresh updated_at
    assert counts["agui_events"] == 0
    with db_conn.read() as view:
        assert len(view.prefix(AGUI_EVENTS, tenant, "c1")) == 3  # both turns intact — nothing purged mid-race


def test_concurrent_claude_session_appends_dedup_on_entry_uuid(db_conn, tenant):
    """Two machines mirroring the same Claude session transcript dedup without any extra lock.

    ``claude_sessions`` has no conversation lock — idempotency rests entirely on the per-entry
    uuid index (``claude_sessions_by_uuid``), whose get-before-put is race-free under the
    exclusive writer. Entries without a uuid (titles, tags) are contractually append-happy,
    so both writers' copies of those land.
    """
    barrier = threading.Barrier(WRITERS)
    key = {"project_key": "proj", "session_id": "sess-1", "subpath": ""}
    uuid_entries = [{"uuid": f"e-{i}", "type": "message", "n": i} for i in range(20)]
    free_entries = [{"type": "title", "text": "no uuid"}]

    def worker(writer: int) -> None:
        store = RedbSessionStore(db_conn, tenant)
        barrier.wait()
        with db_conn.write_sync(CORE.module_id) as txn:
            store._append_in(txn, key, uuid_entries + free_entries)

    _run_writers(worker)

    with db_conn.read() as view:
        rows = [row for _, row in view.prefix(CLAUDE_SESSIONS, tenant)]
    with_uuid = [r for r in rows if r["entry_uuid"] is not None]
    without_uuid = [r for r in rows if r["entry_uuid"] is None]
    assert len(with_uuid) == len(uuid_entries)  # every uuid entry exactly once, whoever wrote it
    assert len(without_uuid) == WRITERS * len(free_entries)


def test_concurrent_apply_schemas_boots_do_not_race(tmp_path):
    """Several lifespans applying the schema at once (a rolling deploy against one file cannot
    happen — redb locks the file — but concurrent applies within one process can, e.g. tests):
    ``apply_schemas`` runs inside one write transaction, so the exclusive writer serialises them
    and every boot must succeed — the first stamps the format version, the rest see 'current'."""
    db = Database.open(tmp_path / "boot.redb")

    def worker(_: int) -> dict[str, str]:
        return apply_schemas(db, {"core": CORE_SCHEMA})

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = [f.result() for f in [pool.submit(worker, i) for i in range(4)]]  # raises if any boot crashed

    assert sorted(r["core"] for r in results) == sorted(
        [f"initialized at v{CORE_SCHEMA.version}"] + [f"current (v{CORE_SCHEMA.version})"] * 3
    )
