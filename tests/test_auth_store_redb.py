"""Smoke tests for the ragbits-db-backed ``AuthSessionStore`` against a tmp-file database.

Session CRUD, consume-once OAuth states, the upsert + ``users_by_email`` index maintenance, and
the TTL sweep — the exact behaviors the SQL version guaranteed with constraints and ``WHERE``
clauses, now stated as store semantics.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from rb2.auth import AUTH_SCHEMA, AuthSessionStore, Session, User
from rb2.auth.tables import OAUTH_STATES, SESSIONS, SESSIONS_BY_EXPIRY, USERS_BY_EMAIL, now_utc
from rb2.db import Database, apply_schemas


@pytest.fixture()
def db(tmp_path):
    database = Database.open(tmp_path / "auth-test.redb")
    apply_schemas(database, {"auth": AUTH_SCHEMA})
    return database


@pytest.fixture()
def store(db):
    return AuthSessionStore(db)


def make_session(session_id: str, *, user_id: str = "google_1", hours: float = 24.0) -> Session:
    now = now_utc()
    return Session(
        session_id=session_id,
        user=User(user_id=user_id, username="ada", email="ada@example.com"),
        provider="google",
        oauth_token="",
        token_type="Bearer",
        created_at=now,
        expires_at=now + timedelta(hours=hours),
    )


# -- sessions ----------------------------------------------------------------------------------


async def test_session_create_get_delete(store):
    session = make_session("s1")
    assert await store.create_session(session) == "s1"

    loaded = await store.get_session("s1")
    assert loaded is not None
    assert loaded.user.user_id == "google_1"
    assert loaded.provider == "google"
    assert loaded.expires_at == session.expires_at

    assert await store.delete_session("s1") is True
    assert await store.get_session("s1") is None
    assert await store.delete_session("s1") is False


async def test_expired_session_reads_as_absent(store):
    await store.create_session(make_session("stale", hours=-1))
    assert await store.get_session("stale") is None


async def test_delete_session_removes_expiry_index(db, store):
    await store.create_session(make_session("s1"))
    await store.delete_session("s1")
    with db.read() as view:
        assert view.prefix(SESSIONS_BY_EXPIRY) == []


# -- OAuth states ------------------------------------------------------------------------------


async def test_oauth_state_consumed_exactly_once(store):
    await store.save_oauth_state("state-1", return_to="/chat")
    assert await store.consume_oauth_state("state-1") == (True, "/chat")
    assert await store.consume_oauth_state("state-1") == (False, None)


async def test_expired_oauth_state_is_rejected_and_removed(db, store):
    await store.save_oauth_state("state-old")
    # Age the row past its TTL by rewriting expires_at directly.
    with db.write_sync("auth") as txn:
        row = txn.get(OAUTH_STATES, ("state-old",))
        row["expires_at"] = now_utc() - timedelta(minutes=1)
        txn.put(OAUTH_STATES, ("state-old",), row)

    assert await store.consume_oauth_state("state-old") == (False, None)
    with db.read() as view:
        assert view.get(OAUTH_STATES, ("state-old",)) is None


# -- user directory ----------------------------------------------------------------------------


async def test_upsert_user_and_get_by_email_picks_verified_newest(store):
    await store.upsert_user(
        user_id="u-old",
        email="Ada@Example.com",
        name="Old Ada",
        tenant_key="example.com",
        email_verified=True,
    )
    await store.upsert_user(
        user_id="u-new",
        email="ada@example.com",
        name="New Ada",
        tenant_key="example.com",
        email_verified=True,
    )
    await store.upsert_user(
        user_id="u-unverified",
        email="ada@example.com",
        name="Impostor",
        email_verified=False,
    )

    resolved = await store.get_user_by_email("ADA@example.COM")
    assert resolved is not None
    assert resolved.user_id == "u-new"  # newest verified row wins
    assert resolved.tenant_key == "example.com"
    assert resolved.email_verified is True

    assert await store.get_user_by_email("") is None
    assert await store.get_user_by_email("nobody@example.com") is None


async def test_upsert_email_change_moves_index_entry(db, store):
    await store.upsert_user(user_id="u1", email="old@example.com", name="Ada", email_verified=True)
    await store.upsert_user(user_id="u1", email="new@example.com", name="Ada", email_verified=True)

    assert await store.get_user_by_email("old@example.com") is None
    resolved = await store.get_user_by_email("new@example.com")
    assert resolved is not None and resolved.user_id == "u1"
    with db.read() as view:
        assert [key for key, _ in view.prefix(USERS_BY_EMAIL)] == [("new@example.com", "u1")]


async def test_project_admin_can_list_and_change_user_access(store):
    await store.upsert_user(user_id="u1", email="a@example.com", name="A", email_verified=True)

    users, truncated = await store.list_users()
    assert truncated is False
    assert users[0]["roles"] == []
    assert users[0]["disabled"] is False

    updated = await store.update_user_access("u1", roles=["reviewer", "admin", "admin"], disabled=True)
    assert updated is not None
    assert updated["roles"] == ["admin", "reviewer"]
    assert await store.get_user_access("u1") == (["admin", "reviewer"], True)
    assert await store.update_user_access("missing", roles=[], disabled=False) is None


async def test_a_capped_directory_listing_says_that_it_is_capped(store):
    """A prefix presented as the whole directory is the failure that matters: an operator scanning
    for a user past the cap concludes they are not in the project."""
    for index in range(5):
        await store.upsert_user(user_id=f"cap-u{index}", email=f"cap{index}@example.com", name=str(index))

    users, truncated = await store.list_users(limit=3)
    assert len(users) == 3
    assert truncated is True

    users, truncated = await store.list_users(limit=500)
    assert len(users) >= 5
    assert truncated is False


async def test_get_users_by_ids(store):
    await store.upsert_user(user_id="u1", email="a@example.com", name="A", email_verified=True)
    await store.upsert_user(user_id="u2", email="b@example.com", name="B", email_verified=False)

    out = await store.get_users_by_ids(["u1", "u2", "missing"])
    assert set(out) == {"u1", "u2"}
    assert out["u1"].email_verified is True
    assert out["u2"].email_verified is False


# -- TTL sweep ---------------------------------------------------------------------------------


async def test_cleanup_expired_sweeps_sessions_and_states(db, store):
    await store.create_session(make_session("live"))
    await store.create_session(make_session("dead", hours=-1))
    await store.save_oauth_state("state-live")
    await store.save_oauth_state("state-dead")
    with db.write_sync("auth") as txn:
        row = txn.get(OAUTH_STATES, ("state-dead",))
        row["expires_at"] = now_utc() - timedelta(minutes=1)
        txn.put(OAUTH_STATES, ("state-dead",), row)

    await store.cleanup_expired()

    assert await store.get_session("live") is not None
    with db.read() as view:
        assert view.get(SESSIONS, ("dead",)) is None
        assert len(view.prefix(SESSIONS_BY_EXPIRY)) == 1  # only the live session's index row
        assert view.get(OAUTH_STATES, ("state-dead",)) is None
        assert view.get(OAUTH_STATES, ("state-live",)) is not None
