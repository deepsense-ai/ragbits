"""DB round-trips for the serve layer: AG-UI event log, memory refs, Claude session mirror.

Runs on the shared embedded ``db_conn`` fixture, synthetic events only.
"""

from __future__ import annotations

import pytest
from rb2.history.stores.base import ConversationOwnershipError
from rb2.history.tables import CONVERSATION_BLOBS
from rb2.serve.session_store import RedbSessionStore
from rb2.serve.store import AguiStore, owned_by


def _event(event_type: str, **fields) -> dict:
    return {"type": event_type, **fields}


def test_event_log_roundtrip_orders_and_groups_by_turn(db_conn, tenant):
    store = AguiStore(db_conn, sdk="pydantic_ai")
    with store.turn(tenant, "c1"):
        idx = store.next_turn_index(tenant, "c1")
        assert idx == 0
        store.append_events(tenant, "c1", idx, "run-1", [_event("RUN_STARTED"), _event("RUN_FINISHED")])
    with store.turn(tenant, "c1"):
        idx = store.next_turn_index(tenant, "c1")
        assert idx == 1
        store.append_events(tenant, "c1", idx, "run-2", [_event("RUN_STARTED")])

    rows = store.load_events(tenant, "c1")
    assert [r["seq"] for r in rows] == [0, 1, 2]
    assert [r["turn_index"] for r in rows] == [0, 0, 1]
    assert rows[0]["run_id"] == "run-1" and rows[2]["run_id"] == "run-2"
    assert rows[0]["event"] == {"type": "RUN_STARTED"}


def test_event_log_is_tenant_scoped(db_conn, tenant, tenant2):
    store = AguiStore(db_conn)
    with store.turn(tenant, "c1"):
        store.append_events(tenant, "c1", 0, None, [_event("RUN_STARTED")])
    assert store.load_events(tenant2, "c1") == []


def test_failed_turn_still_consumes_a_turn_index(db_conn, tenant):
    """A pre-stream failure writes only a turns row; the next turn must not reuse its index."""
    store = AguiStore(db_conn, sdk="claude_agent")
    with store.turn(tenant, "c1"):
        idx = store.next_turn_index(tenant, "c1")
        store.append_usage(tenant, "c1", idx, "anthropic", "m", {"status": "error", "error": "boom"})
    with store.turn(tenant, "c1"):
        assert store.next_turn_index(tenant, "c1") == 1


def test_first_turn_title_wins(db_conn, tenant):
    store = AguiStore(db_conn, sdk="pydantic_ai")
    store.ensure_conversation(tenant, "c1")
    store.set_title_if_empty(tenant, "c1", "What's the weather in Warsaw?")
    store.set_title_if_empty(tenant, "c1", "SECOND TURN MUST NOT WIN")
    assert store.get_conversation(tenant, "c1")["title"] == "What's the weather in Warsaw?"


def test_list_conversations_newest_activity_first(db_conn, tenant):
    store = AguiStore(db_conn, sdk="pydantic_ai")
    store.ensure_conversation(tenant, "c1", title="one", user_id="alice")
    store.ensure_conversation(tenant, "c2", title="two", user_id="alice")
    store.touch(tenant, "c1")  # c1 becomes the most recently active
    listed = store.list_conversations(tenant, "alice")
    assert [r["conversation_id"] for r in listed][:2] == ["c1", "c2"]
    assert listed[0]["sdk"] == "pydantic_ai"


# --- Claude session mirror -------------------------------------------------------------------------


async def test_claude_session_store_roundtrip_and_dedup(db_conn, tenant):
    sessions = RedbSessionStore(db_conn, tenant)
    key = {"project_key": "proj", "session_id": "sess-1"}

    assert await sessions.load(key) is None  # never written -> None, per the SDK contract

    entries = [
        {"type": "user", "uuid": "e1", "message": "hi"},
        {"type": "assistant", "uuid": "e2", "message": "hello"},
        {"type": "summary"},  # no uuid -> appended without dedup
    ]
    await sessions.append(key, entries)
    await sessions.append(key, entries[:2])  # retried batch -> deduped on uuid

    loaded = await sessions.load(key)
    assert [e.get("uuid") for e in loaded] == ["e1", "e2", None]

    # subagent transcripts list + isolation from the main transcript
    sub_key = {**key, "subpath": "subagents/agent-1"}
    await sessions.append(sub_key, [{"type": "user", "uuid": "s1"}])
    assert await sessions.list_subkeys(key) == ["subagents/agent-1"]
    assert len(await sessions.load(key)) == 3


async def test_claude_session_store_is_tenant_scoped(db_conn, tenant, tenant2):
    key = {"project_key": "proj", "session_id": "sess-1"}
    await RedbSessionStore(db_conn, tenant).append(key, [{"type": "user", "uuid": "e1"}])
    assert await RedbSessionStore(db_conn, tenant2).load(key) is None


# --- per-user isolation internals (@nb/task/0034) --------------------------------------------------


def test_owned_by_corner_cases():
    assert owned_by("alice", "alice", allow_null_owner=False)
    assert not owned_by("alice", "bob", allow_null_owner=True)  # allow_null admits NULL, never others
    assert owned_by(None, "anyone", allow_null_owner=True)  # ownerless row, auth currently off
    # The auth-enabled case the API fixtures can't reach: an ownerless row is nobody's.
    assert not owned_by(None, "anyone", allow_null_owner=False)


def test_turn_refuses_another_users_conversation(db_conn, tenant):
    """The under-the-lock backstop for the /agui ownership race: a conversation created (and
    owned) by someone else between the stream-start pre-check and the persist must raise, not
    silently absorb the turn."""
    store = AguiStore(db_conn, sdk="stub")
    store.ensure_conversation(tenant, "c-owned", user_id="bob")
    with pytest.raises(ConversationOwnershipError):
        with store.turn(tenant, "c-owned", owner_user_id="alice"):
            raise AssertionError("the turn body must never run")

    # A NULL-owner row passes any caller (the routes enforce the auth-disabled visibility rule
    # long before a persist), and a user_id=None caller (runners, retention) skips the check.
    store.ensure_conversation(tenant, "c-orphan")
    with store.turn(tenant, "c-orphan", owner_user_id="alice"):
        pass
    with store.turn(tenant, "c-owned"):
        pass


def test_link_blobs_is_idempotent_and_feeds_owns_blob(db_conn, tenant):
    store = AguiStore(db_conn, sdk="stub")
    ref = "blob://" + "a" * 64
    with store.turn(tenant, "c-links", owner_user_id="alice"):
        store.link_blobs(tenant, "c-links", [ref])
        store.link_blobs(tenant, "c-links", [ref])  # re-upload of the same bytes: no-op

    assert store.owns_blob(tenant, ref, "alice")
    assert not store.owns_blob(tenant, ref, "bob")
    with db_conn.read() as view:
        assert len(view.prefix(CONVERSATION_BLOBS, tenant)) == 1
