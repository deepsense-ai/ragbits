"""Erasure over the embedded database: gravestone, sweeps, blob GC, extension seam.

Self-contained (a tmp redb file per test) — no external services, no shared fixtures. Builds a
small but complete conversation through the real stores (AguiStore turn + events + blob links,
RecordBlobStore bytes, memory journal, shares, pending shares) and then erases it.
"""

from __future__ import annotations

import pytest
from rb2.core.store import AguiStore, Permission
from rb2.history.blobs import RecordBlobStore
from rb2.history.memory_journal import MemoryJournalStore
from rb2.history.retention import erase_conversation
from rb2.history.stores.base import ConversationErasedError
from rb2.history.tables import (
    AGUI_EVENTS,
    BLOB_REFS,
    BLOBS,
    CONVERSATION_BLOBS,
    CONVERSATIONS,
    CONVERSATIONS_BY_UPDATED,
    CORE_SCHEMA,
    LLM_CALLS,
    MEMORY_JOURNAL,
    TURNS,
)
from rb2.db import Database, apply_schemas
from rb2.shares.store import (
    CONVERSATION_SHARES,
    PENDING_SHARES,
    PENDING_SHARES_BY_EMAIL,
    SHARES_BY_GRANTEE,
    ConversationShareStore,
)
from rb2.shares.store import erase_conversation as erase_shares

TENANT = "tenant-a"
OWNER = "alice"


@pytest.fixture()
def db(tmp_path) -> Database:
    database = Database.open(tmp_path / "test.redb")
    apply_schemas(database, {"core": CORE_SCHEMA})
    return database


def _build_conversation(db: Database, conversation_id: str, *, linked: bytes, mentioned: bytes | None = None) -> dict:
    """One realistic conversation: a turn with events, a linked attachment blob, an optional
    mention-only blob ref inside an event payload, memory journal rows, a grant, and a pending
    share. Returns the refs used."""
    blobs = RecordBlobStore(db)
    linked_ref = blobs.put(linked, "image/png", tenant_id=TENANT)
    mentioned_ref = blobs.put(mentioned, "image/png", tenant_id=TENANT) if mentioned is not None else None

    store = AguiStore(db)
    with store.turn(TENANT, conversation_id, owner_user_id=OWNER):
        turn_index = store.next_turn_index(TENANT, conversation_id)
        events = [
            {"type": "TEXT_MESSAGE_CONTENT", "delta": "hello"},
            {"type": "CUSTOM", "name": "artifact", "value": {"url": linked_ref}},
        ]
        if mentioned_ref is not None:
            events.append({"type": "TEXT_MESSAGE_CONTENT", "delta": f"see {mentioned_ref}"})
        store.append_events(TENANT, conversation_id, turn_index, "run-1", events)
        store.link_blobs(TENANT, conversation_id, [linked_ref])
        store.append_usage(
            TENANT,
            conversation_id,
            turn_index,
            "anthropic",
            "claude-haiku-4-5",
            {"input_tokens": 10, "output_tokens": 5},
            actor_user_id=OWNER,
        )
        store.append_llm_calls(
            TENANT,
            conversation_id,
            turn_index,
            [{"provider": "anthropic", "model": "claude-haiku-4-5", "input_tokens": 10, "output_tokens": 5}],
        )
    store.set_title_if_empty(TENANT, conversation_id, "hello world")

    journal = MemoryJournalStore(db)
    journal.append_entry(TENANT, conversation_id, b'[{"role": "user", "content": "hello"}]')
    journal.append_checkpoint(TENANT, conversation_id, b'[{"role": "user", "content": "hello"}]')

    shares = ConversationShareStore(db)
    assert shares.create_share(TENANT, conversation_id, "bob", OWNER, Permission.READ)
    assert shares.upsert_pending_share(TENANT, conversation_id, "Carol@Example.com", OWNER, Permission.WRITE)
    return {"linked": linked_ref, "mentioned": mentioned_ref}


def _prefix_empty(db: Database, table, *parts) -> bool:
    with db.read() as view:
        return not view.prefix(table, *parts)


def test_erase_leaves_gravestone_and_sweeps_everything(db: Database):
    refs = _build_conversation(db, "conv-1", linked=b"linked-bytes", mentioned=b"mentioned-bytes")

    # Sharing is an extension's now (ADR 0059): its rows are swept through the on_erase seam, in
    # this same transaction, and its own table names are what the report carries.
    counts = erase_conversation(db, TENANT, "conv-1", extension_erasers={"shares": erase_shares})
    assert counts["conversation"] == 1
    assert counts["agui_events"] == 3
    assert counts["memory_journal"] == 2
    assert counts[CONVERSATION_SHARES.name] == 1
    assert counts[PENDING_SHARES.name] == 1
    assert counts["turns"] == 1
    assert counts["llm_calls"] == 1

    with db.read() as view:
        grave = view.get(CONVERSATIONS, (TENANT, "conv-1"))
        assert grave is not None, "the registry row must survive as a gravestone"
        assert grave["status"] == "deleted"
        assert grave["title"] is None
        assert grave["user_id"] is None
        assert grave["agent_id"] is None
        assert grave["metadata"] is None
        assert grave["provider_session_id"] is None
        # The updated_at index entry moved with the erase bump — exactly one entry, matching it.
        index = [key for key, _ in view.prefix(CONVERSATIONS_BY_UPDATED, TENANT) if key[2] == "conv-1"]
        assert len(index) == 1

    assert _prefix_empty(db, AGUI_EVENTS, TENANT, "conv-1")
    assert _prefix_empty(db, MEMORY_JOURNAL, TENANT, "conv-1")
    assert _prefix_empty(db, CONVERSATION_SHARES, TENANT, "conv-1")
    assert _prefix_empty(db, SHARES_BY_GRANTEE, TENANT, "bob", "conv-1")
    assert _prefix_empty(db, PENDING_SHARES, TENANT, "conv-1")
    assert _prefix_empty(db, PENDING_SHARES_BY_EMAIL, TENANT, "carol@example.com")
    # Blob bookkeeping: forward links, mentions, and reverse-index rows are all gone.
    assert _prefix_empty(db, CONVERSATION_BLOBS, TENANT, "conv-1")
    assert _prefix_empty(db, BLOB_REFS, TENANT, refs["linked"])
    assert _prefix_empty(db, BLOB_REFS, TENANT, refs["mentioned"])


def test_erase_tombstones_usage_rows_scrubbed(db: Database):
    _build_conversation(db, "conv-1", linked=b"linked-bytes")
    erase_conversation(db, TENANT, "conv-1")

    with db.read() as view:
        assert not view.prefix(TURNS, TENANT, "conv-1")
        assert not view.prefix(LLM_CALLS, TENANT, "conv-1")
        turn_rows = [(key, row) for key, row in view.prefix(TURNS, TENANT) if key[1].startswith("deleted:")]
        call_rows = [(key, row) for key, row in view.prefix(LLM_CALLS, TENANT) if key[1].startswith("deleted:")]
    assert len(turn_rows) == 1 and len(call_rows) == 1
    _, turn_row = turn_rows[0]
    assert turn_row["input_tokens"] == 10  # billing survives...
    assert turn_row["error"] is None and turn_row["raw"] is None and turn_row["actor_user_id"] is None  # ...PII doesn't
    _, call_row = call_rows[0]
    assert call_row["raw"] is None and call_row["provider_response_id"] is None and call_row["agent_id"] is None


def test_erase_usage_delete_mode_removes_rows(db: Database):
    _build_conversation(db, "conv-1", linked=b"linked-bytes")
    counts = erase_conversation(db, TENANT, "conv-1", usage="delete")
    assert counts["turns"] == 1 and counts["llm_calls"] == 1
    with db.read() as view:
        assert not view.prefix(TURNS, TENANT)
        assert not view.prefix(LLM_CALLS, TENANT)


def test_blob_gc_unreferenced_deleted_shared_kept(db: Database):
    refs = _build_conversation(db, "conv-1", linked=b"shared-bytes", mentioned=b"only-mine")
    # A second conversation links the SAME bytes (content addressing dedups to the same ref).
    other = _build_conversation(db, "conv-2", linked=b"shared-bytes")
    assert other["linked"] == refs["linked"]

    counts = erase_conversation(db, TENANT, "conv-1")
    # The mention-only blob had no other referrer — GC'd; the shared one survives via conv-2.
    assert counts["attachment_blobs"] == 1
    with db.read() as view:
        assert view.get(BLOBS, (TENANT, refs["linked"])) is not None
        assert view.get(BLOBS, (TENANT, refs["mentioned"])) is None
        assert [key[2] for key, _ in view.prefix(BLOB_REFS, TENANT, refs["linked"])] == ["conv-2"]

    # Erasing the last referrer collects the shared blob too.
    counts = erase_conversation(db, TENANT, "conv-2")
    assert counts["attachment_blobs"] == 1
    with db.read() as view:
        assert view.get(BLOBS, (TENANT, refs["linked"])) is None


def test_extension_erasers_run_inside_the_erase_transaction(db: Database):
    _build_conversation(db, "conv-1", linked=b"linked-bytes")
    seen: list[tuple[str, str]] = []

    def on_erase(txn, tenant_id: str, conversation_id: str) -> dict[str, int]:
        seen.append((tenant_id, conversation_id))
        assert txn.module_id == "feedback"  # scoped to the extension's own namespace
        return {"feedback_ratings": 2}

    counts = erase_conversation(db, TENANT, "conv-1", extension_erasers={"feedback": on_erase})
    assert seen == [(TENANT, "conv-1")]
    assert counts["feedback_ratings"] == 2


def test_turn_on_erased_conversation_raises(db: Database):
    _build_conversation(db, "conv-1", linked=b"linked-bytes")
    erase_conversation(db, TENANT, "conv-1")

    store = AguiStore(db)
    with pytest.raises(ConversationErasedError), store.turn(TENANT, "conv-1", owner_user_id=OWNER):
        pass  # pragma: no cover — turn() must refuse before yielding


def test_repeated_erase_is_a_clean_noop(db: Database):
    _build_conversation(db, "conv-1", linked=b"linked-bytes")
    assert erase_conversation(db, TENANT, "conv-1")["conversation"] == 1
    again = erase_conversation(db, TENANT, "conv-1")
    assert again["conversation"] == 0
    assert all(count == 0 for count in again.values())
