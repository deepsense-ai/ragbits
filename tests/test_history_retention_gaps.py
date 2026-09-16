"""Retention gaps: eviction guards, the outbox acknowledgement check, tenant deletion, and the
async erase surface.

Complements ``test_history_retention`` (TTL purges) and ``test_retention_redb`` (erasure) on the
shared embedded-database fixtures. Outbox rows are queued by hand through ``enqueue_envelope`` —
the shape the drain reads — so the acknowledgement guard is exercised without a live aggregate.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from rb2.core.store import AguiStore, Permission
from rb2.history.memory_journal import MemoryJournalStore
from rb2.history.replication import enqueue_envelope
from rb2.history.retention import (
    RetentionPolicy,
    aerase_conversation,
    delete_tenant,
    erase_conversation,
    evict_conversation,
    purge,
    purge_conversation_data,
    unacknowledged,
)
from rb2.history.tables import (
    AGUI_EVENTS,
    BLOB_REFS,
    BLOBS,
    CONVERSATION_BLOBS,
    CONVERSATIONS,
    CONVERSATIONS_BY_UPDATED,
    CORE,
    MEMORY_JOURNAL,
    REPLICATION_OUTBOX,
    TENANT_KEYED,
    TURNS,
    now_utc,
    to_us,
)
from rb2.shares.store import SCHEMA as SHARES_SCHEMA
from rb2.shares.store import (
    SHARE_LINKS,
    SHARE_LINKS_BY_CONV,
    ConversationShareStore,
)
from rb2.shares.store import erase_conversation as erase_shares
from rb2.shares.store import erase_tenant as erase_shares_tenant


def _seed(db, tenant: str, cid: str, *, blob: bytes | None = None) -> str | None:
    """One turn: events + usage + a journal entry, optionally a linked attachment blob."""
    from rb2.history.blobs import RecordBlobStore

    ref = RecordBlobStore(db).put(blob, "image/png", tenant_id=tenant) if blob is not None else None
    store = AguiStore(db, sdk="pydantic_ai")
    with store.turn(tenant, cid, owner_user_id="alice") as txn:
        store.append_events(tenant, cid, 0, "r-0", [{"type": "RUN_STARTED"}, {"type": "RUN_FINISHED"}])
        store.append_usage(tenant, cid, 0, "openai", "m", {"input_tokens": 1, "output_tokens": 1})
        if ref is not None:
            store.link_blobs(tenant, cid, [ref])
        MemoryJournalStore(db).append_entry(tenant, cid, b'[{"role": "user", "content": "hi"}]', txn=txn)
    store.set_title_if_empty(tenant, cid, "a title the eviction must keep")
    return ref


def _age(db, tenant: str, cid: str, days: int) -> None:
    with db.write_sync(CORE.module_id) as txn:
        row = txn.get(CONVERSATIONS, (tenant, cid))
        txn.delete(CONVERSATIONS_BY_UPDATED, (tenant, to_us(row["updated_at"]), cid))
        row["updated_at"] = now_utc() - timedelta(days=days)
        txn.put(CONVERSATIONS_BY_UPDATED, (tenant, to_us(row["updated_at"]), cid), {})
        txn.put(CONVERSATIONS, (tenant, cid), row)


def _queue(db, tenant: str, cid: str | None, *, rows: list | None = None, kind: str = "turn") -> int:
    with db.write_sync(CORE.module_id, replicate=False) as txn:
        return enqueue_envelope(
            txn, turn_id=uuid.uuid4().hex, kind=kind, tenant=tenant, conversation_id=cid, rows=rows or [], blob_refs=[]
        )


def _unqueue(db, outbox_id: int) -> None:
    with db.write_sync(CORE.module_id, replicate=False) as txn:
        txn.delete(REPLICATION_OUTBOX, (outbox_id,))


def _counts(db, tenant: str, cid: str) -> dict:
    with db.read() as view:
        return {
            "events": len(view.prefix(AGUI_EVENTS, tenant, cid)),
            "links": len(view.prefix(CONVERSATION_BLOBS, tenant, cid)),
            "journal": len(view.prefix(MEMORY_JOURNAL, tenant, cid)),
            "turns": len(view.prefix(TURNS, tenant, cid)),
            "row": view.get(CONVERSATIONS, (tenant, cid)),
        }


@pytest.fixture
def outbox_ids(db):
    """Collects hand-queued outbox ids and drops them afterwards — the outbox is id-keyed and
    shared across the session's tenants, so a leftover envelope would leak into other tests."""
    ids: list[int] = []
    yield ids
    for outbox_id in ids:
        _unqueue(db, outbox_id)


def test_retention_policy_enabled_only_when_a_ttl_is_set():
    assert not RetentionPolicy().enabled()
    assert RetentionPolicy(replay_ttl_days=30).enabled()
    assert RetentionPolicy(memory_idle_days=0).enabled()
    assert RetentionPolicy(journal_idle_days=0).enabled()
    # K alone prunes nothing — it is the grain of a policy, not a policy.
    assert not RetentionPolicy(journal_keep_checkpoints=5).enabled()


def test_retention_policy_rejects_keeping_no_checkpoints():
    """Zero would take the checkpoint the head read restarts from — that is not retention."""
    with pytest.raises(ValueError, match="at least 1"):
        RetentionPolicy(journal_idle_days=30, journal_keep_checkpoints=0)


def test_retention_policy_rejects_a_journal_ttl_the_memory_class_would_pre_empt():
    """A longer idle time is an earlier cutoff, so a journal TTL at or above the memory one is a
    policy that can never run: every conversation it reaches has already lost the whole class."""
    for journal_idle_days in (30, 45):
        with pytest.raises(ValueError, match="must be shorter than memory_idle_days"):
            RetentionPolicy(memory_idle_days=30, journal_idle_days=journal_idle_days)

    RetentionPolicy(memory_idle_days=30, journal_idle_days=29)  # the shape that does run
    RetentionPolicy(journal_idle_days=365)  # and the journal knob alone is unconstrained


# --- unacknowledged -------------------------------------------------------------------------------


def test_unacknowledged_sees_only_this_conversations_envelopes(db, tenant, tenant2, outbox_ids):
    with db.read() as view:
        assert not unacknowledged(view, tenant, "c1")

    outbox_ids.append(_queue(db, tenant2, "c1"))  # same id, other tenant
    outbox_ids.append(_queue(db, tenant, "c2"))  # same tenant, other conversation
    with db.read() as view:
        assert not unacknowledged(view, tenant, "c1")

    outbox_ids.append(_queue(db, tenant, "c1"))
    with db.read() as view:
        assert unacknowledged(view, tenant, "c1")


def test_unacknowledged_matches_a_conversationless_change_by_its_row_keys(db, tenant, outbox_ids):
    """A ``change`` written outside a turn carries no conversation_id (ADR 0033); it still
    pins the conversation when one of its rows is keyed under it."""
    outbox_ids.append(
        _queue(db, tenant, None, kind="change", rows=[{"table": "core/agui_events", "key": [tenant, "c-other", 0, 0]}])
    )
    with db.read() as view:
        assert not unacknowledged(view, tenant, "c1")

    outbox_ids.append(
        _queue(db, tenant, None, kind="change", rows=[{"table": "core/conversations", "key": [tenant, "c1"]}])
    )
    with db.read() as view:
        assert unacknowledged(view, tenant, "c1")


# --- evict_conversation ----------------------------------------------------------------------------


def test_evict_removes_only_the_replay_class(db, tenant):
    ref = _seed(db, tenant, "c1", blob=b"attached-bytes")
    before = _counts(db, tenant, "c1")
    assert before["events"] == 2 and before["links"] == 1 and before["journal"] == 1

    counts = evict_conversation(db, tenant, "c1")

    assert counts == {
        "agui_events": 2,
        "messages": 0,
        "conversation_blobs": 1,
        "skipped_active": 0,
        "skipped_unacknowledged": 0,
    }
    after = _counts(db, tenant, "c1")
    assert after["events"] == 0 and after["links"] == 0  # replay gone
    assert after["journal"] == 1 and after["turns"] == 1  # memory and usage stay local
    assert after["row"] == before["row"]  # the conversation row is untouched — title included
    with db.read() as view:
        assert view.get(BLOBS, (tenant, ref)) is not None  # bytes stay, only erasure GCs them
        assert not view.prefix(BLOB_REFS, tenant, ref)  # ...but the link's reverse index goes
        # the shared session db carries other suites' rows, so scope the scan to this tenant
        assert not [
            r for _, r in view.prefix(REPLICATION_OUTBOX) if r["tenant"] == tenant
        ]  # nothing queued: journal off


def test_evict_skips_a_conversation_active_within_idle_days(db, tenant):
    _seed(db, tenant, "c1")
    _age(db, tenant, "c1", days=5)

    counts = evict_conversation(db, tenant, "c1", idle_days=10)
    assert counts["skipped_active"] == 1 and counts["agui_events"] == 0
    assert _counts(db, tenant, "c1")["events"] == 2

    counts = evict_conversation(db, tenant, "c1", idle_days=2.5)  # fractional days are fine
    assert counts["skipped_active"] == 0 and counts["agui_events"] == 2


def test_evict_waits_for_the_outbox_to_acknowledge(db, tenant, outbox_ids):
    _seed(db, tenant, "c1")
    outbox_id = _queue(db, tenant, "c1")
    outbox_ids.append(outbox_id)

    counts = evict_conversation(db, tenant, "c1", idle_days=0)
    assert counts["skipped_unacknowledged"] == 1 and counts["agui_events"] == 0
    assert _counts(db, tenant, "c1")["events"] == 2

    _unqueue(db, outbox_id)  # the drain acknowledged the turn
    outbox_ids.remove(outbox_id)
    assert evict_conversation(db, tenant, "c1", idle_days=0)["agui_events"] == 2


def test_evict_is_a_noop_for_missing_and_erased_conversations(db, tenant):
    zero = {"agui_events": 0, "messages": 0, "conversation_blobs": 0, "skipped_active": 0, "skipped_unacknowledged": 0}
    assert evict_conversation(db, tenant, "never-existed") == zero

    _seed(db, tenant, "c1")
    erase_conversation(db, tenant, "c1")
    assert evict_conversation(db, tenant, "c1") == zero


# --- purge_conversation_data / purge in eviction mode ----------------------------------------------


def test_local_only_purge_delegates_to_eviction(db, tenant, outbox_ids):
    _seed(db, tenant, "c1")
    outbox_ids.append(_queue(db, tenant, "c1"))

    with pytest.raises(ValueError, match="memory"):
        purge_conversation_data(db, tenant, "c1", replay=True, memory=True, local_only=True)

    # A memory-less, replay-less call touches nothing and reports nothing.
    counts = purge_conversation_data(db, tenant, "c1", local_only=True)
    assert all(n == 0 for n in counts.values())

    counts = purge_conversation_data(db, tenant, "c1", replay=True, local_only=True)
    assert counts["skipped_unacknowledged"] == 1
    assert counts["claude_sessions"] == 0 and counts["memory_journal"] == 0
    assert _counts(db, tenant, "c1")["events"] == 2


def test_purge_refuses_a_memory_ttl_as_eviction(db, tenant):
    with pytest.raises(ValueError, match="memory_idle_days"):
        purge(db, RetentionPolicy(replay_ttl_days=30, memory_idle_days=30), tenant_id=tenant, local_only=True)


def test_purge_refuses_journal_pruning_as_eviction(db, tenant):
    """Pruning under an aggregate deletes rows the local-first read supplements straight back
    (ADR 0027) — a write that buys nothing, so it is refused rather than quietly wasted."""
    with pytest.raises(ValueError, match="journal_idle_days"):
        purge(db, RetentionPolicy(replay_ttl_days=30, journal_idle_days=30), tenant_id=tenant, local_only=True)

    with pytest.raises(ValueError, match="pruned while an aggregate"):
        purge_conversation_data(db, tenant, "c1", prune_journal=1, local_only=True)


def test_purge_local_only_reports_unacknowledged_conversations(db, tenant, outbox_ids):
    _seed(db, tenant, "acked")
    _seed(db, tenant, "queued")
    _age(db, tenant, "acked", days=100)
    _age(db, tenant, "queued", days=100)
    outbox_ids.append(_queue(db, tenant, "queued"))

    report = purge(db, RetentionPolicy(replay_ttl_days=30), tenant_id=tenant, local_only=True)

    assert report["replay_conversations"] == 2
    assert report["skipped_unacknowledged"] == 1
    assert report["agui_events"] == 2
    assert _counts(db, tenant, "acked")["events"] == 0
    assert _counts(db, tenant, "queued")["events"] == 2
    assert _counts(db, tenant, "acked")["journal"] == 1  # eviction never reaches memory


def test_purge_skips_a_missing_conversation_without_counting_it_active(db, tenant):
    counts = purge_conversation_data(db, tenant, "ghost", replay=True)
    assert counts["skipped_active"] == 0
    counts = purge_conversation_data(db, tenant, "ghost", replay=True, idle_days=1)
    assert counts["skipped_active"] == 1


# --- delete_tenant --------------------------------------------------------------------------------


def test_delete_tenant_sweeps_every_core_table_of_that_tenant_only(db, tenant, tenant2, outbox_ids):
    _seed(db, tenant, "c1", blob=b"tenant-one-bytes")
    _seed(db, tenant, "c2")
    _seed(db, tenant2, "c1", blob=b"tenant-two-bytes")
    shares = ConversationShareStore(db)
    token = shares.upsert_org_link(tenant, "c1", "alice", Permission.READ)["token"]
    other_token = shares.upsert_org_link(tenant2, "c1", "alice", Permission.READ)["token"]
    outbox_ids.append(_queue(db, tenant, "c1"))
    outbox_ids.append(_queue(db, tenant2, "c1"))

    # Sharing is an extension's now (ADR 0059), so its tables are swept through on_tenant_erase —
    # in this same transaction — rather than from core's TENANT_KEYED list. The org link is the
    # reason this matters: it is token-keyed, so only a sweep that walks the by-conversation index
    # reaches it, and a link left behind stays redeemable by anyone holding the URL.
    counts = delete_tenant(db, tenant, extension_erasers={"shares": erase_shares_tenant})

    assert set(counts) == {t.name for t in TENANT_KEYED} | {t.name for t in SHARES_SCHEMA.tables}
    assert counts[CONVERSATIONS.name] == 2
    assert counts[AGUI_EVENTS.name] == 4
    assert counts[MEMORY_JOURNAL.name] == 2
    assert counts[BLOBS.name] == 1
    with db.read() as view:
        for table in TENANT_KEYED:
            assert not view.prefix(table, tenant), table.name
        assert view.get(SHARE_LINKS, (token,)) is None
        # the other tenant is whole
        assert view.get(CONVERSATIONS, (tenant2, "c1")) is not None
        assert len(view.prefix(AGUI_EVENTS, tenant2, "c1")) == 2
        assert view.prefix(SHARE_LINKS_BY_CONV, tenant2, "c1")
        assert view.get(SHARE_LINKS, (other_token,)) is not None
        assert len(view.prefix(BLOBS, tenant2)) == 1
        # The deleted tenant's queued turn is dropped and — because something of it WAS queued —
        # one ``erase`` command follows it even without an aggregate, so a returning aggregate
        # never keeps what was erased. The other tenant's envelope still ships.
        pending = [
            (key[0], row)
            for key, row in view.prefix(REPLICATION_OUTBOX)
            if row["tenant"] in (tenant, tenant2)  # shared session db: ignore other suites' rows
        ]
    outbox_ids.extend(key for key, row in pending if row["tenant"] == tenant)
    assert [(row["tenant"], row["kind"]) for _, row in pending] == [(tenant2, "turn"), (tenant, "erase")]

    # A repeated deletion finds no rows; its report is all zeros.
    again = delete_tenant(db, tenant)
    assert all(n == 0 for n in again.values())
    with db.read() as view:
        outbox_ids.extend(key[0] for key, row in view.prefix(REPLICATION_OUTBOX) if row["tenant"] == tenant)


def test_delete_tenant_queues_one_erase_command_when_replicating(db, tenant, outbox_ids, monkeypatch):
    _seed(db, tenant, "c1")
    monkeypatch.setattr(db, "outbox_writer", lambda *a, **k: None)  # "an aggregate is configured"

    delete_tenant(db, tenant)

    with db.read() as view:
        commands = [(key[0], row) for key, row in view.prefix(REPLICATION_OUTBOX) if row["tenant"] == tenant]
    outbox_ids.extend(key for key, _ in commands)
    assert len(commands) == 1
    (_, command) = commands[0]
    assert command["kind"] == "erase" and command["conversation_id"] is None and command["rows"] == []


# --- erase_conversation ---------------------------------------------------------------------------


def test_erase_revokes_the_org_share_link(db, tenant):
    """A share is access-control, not content: a TTL purge leaves it, an erase takes it — the
    token-keyed ``share_links`` row found through the by-conversation index."""
    _seed(db, tenant, "c1")
    shares = ConversationShareStore(db)
    token = shares.upsert_org_link(tenant, "c1", "alice", Permission.READ)["token"]
    assert shares.resolve_link(token, tenant) == "c1"

    counts = erase_conversation(db, tenant, "c1", extension_erasers={"shares": erase_shares})

    assert counts[SHARE_LINKS.name] == 1
    assert shares.resolve_link(token, tenant) is None
    with db.read() as view:
        assert view.get(SHARE_LINKS, (token,)) is None
        assert not view.prefix(SHARE_LINKS_BY_CONV, tenant, "c1")


def test_erase_rejects_an_unknown_usage_mode_before_writing(db, tenant):
    _seed(db, tenant, "c1")
    with pytest.raises(ValueError, match="usage must be one of"):
        erase_conversation(db, tenant, "c1", usage="shred")
    assert _counts(db, tenant, "c1")["events"] == 2


# --- aerase_conversation --------------------------------------------------------------------------


async def test_aerase_conversation_erases_from_the_event_loop(db, tenant):
    _seed(db, tenant, "c1")

    counts = await aerase_conversation(db, tenant, "c1", usage="delete")

    assert counts["conversation"] == 1 and counts["agui_events"] == 2 and counts["turns"] == 1
    after = _counts(db, tenant, "c1")
    assert after["events"] == 0 and after["journal"] == 0 and after["turns"] == 0
    assert after["row"]["status"] == "deleted" and after["row"]["user_id"] is None

    again = await aerase_conversation(db, tenant, "c1")
    assert again["conversation"] == 0


async def test_aerase_conversation_rejects_an_unknown_usage_mode_before_writing(db, tenant):
    _seed(db, tenant, "c1")
    with pytest.raises(ValueError, match="usage must be one of"):
        await aerase_conversation(db, tenant, "c1", usage="shred")
    assert _counts(db, tenant, "c1")["events"] == 2
