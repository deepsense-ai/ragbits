"""Smoke tests for the ragbits-db-backed ``AuthSessionStore`` against a tmp-file database.

Session CRUD, consume-once OAuth states, the upsert + ``users_by_email`` index maintenance, and
the TTL sweep — the exact behaviors the SQL version guaranteed with constraints and ``WHERE``
clauses, now stated as store semantics.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from rb2.auth import AUTH_SCHEMA, AuthSessionStore, Session, User
from rb2.auth.session_store import pending_user_id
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
    assert await store.consume_oauth_state("state-1") == (True, "/chat", None)
    assert await store.consume_oauth_state("state-1") == (False, None, None)


async def test_expired_oauth_state_is_rejected_and_removed(db, store):
    await store.save_oauth_state("state-old")
    # Age the row past its TTL by rewriting expires_at directly.
    with db.write_sync("auth") as txn:
        row = txn.get(OAUTH_STATES, ("state-old",))
        row["expires_at"] = now_utc() - timedelta(minutes=1)
        txn.put(OAUTH_STATES, ("state-old",), row)

    assert await store.consume_oauth_state("state-old") == (False, None, None)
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


# ----------------------------------------------------------------------------
# Pre-created ("pending") directory rows and their adoption at first sign-in
# ----------------------------------------------------------------------------


async def test_create_pending_user_lists_as_a_directory_row(store):
    created = await store.create_pending_user(
        email="Ada@Example.com", name="Ada Lovelace", roles=["admin"], provider="google"
    )
    assert created is not None
    assert created["user_id"] == pending_user_id("ada@example.com", "google")
    assert created["roles"] == ["admin"]
    assert created["pending"] is True
    # Nobody has proved they own the address yet.
    assert created["email_verified"] is False

    users, truncated = await store.list_users()
    assert truncated is False
    assert [(user["user_id"], user["pending"]) for user in users] == [(created["user_id"], True)]


async def test_create_pending_user_normalizes_the_address_for_its_key(store):
    first = await store.create_pending_user(email="  ADA@example.com ", name="Ada", roles=[], provider="google")
    assert first is not None
    assert first["user_id"] == pending_user_id("ada@example.com", "google")
    # The display value keeps the operator's spelling, only trimmed.
    assert first["email"] == "ADA@example.com"


async def test_create_pending_user_conflicts_with_an_existing_pending_row(store):
    assert await store.create_pending_user(email="ada@example.com", name="Ada", roles=[], provider="google")
    assert await store.create_pending_user(email="ADA@EXAMPLE.COM", name="Ada", roles=[], provider="google") is None


async def test_create_pending_user_conflicts_with_someone_who_already_signed_in(store):
    await store.upsert_user(
        user_id="google_1", email="ada@example.com", name="Ada", provider="google", email_verified=True
    )
    assert await store.create_pending_user(email="ada@example.com", name="Ada", roles=[], provider="google") is None


async def test_create_pending_user_conflicts_even_when_the_existing_row_is_unverified(store):
    """An unverified signed-in row is still a row: a second one for the same address would give the
    operator two entries for one person, only one of which their next sign-in refreshes."""
    await store.upsert_user(
        user_id="google_1", email="ada@example.com", name="Ada", provider="google", email_verified=False
    )
    assert await store.create_pending_user(email="ada@example.com", name="Ada", roles=[], provider="google") is None


async def test_first_sign_in_adopts_the_pending_row_and_keeps_its_roles(store):
    """The heart of pre-provisioning: the provider's opaque id is unknowable in advance, so the
    pending row is what carries the operator's grant until a sign-in can claim it."""
    pending = await store.create_pending_user(
        email="ada@example.com", name="Ada Lovelace", roles=["admin", "reviewer"], provider="google"
    )
    assert pending is not None

    await store.upsert_user(
        user_id="google_sub_1",
        email="ada@example.com",
        name="Ada L",
        provider="google",
        email_verified=True,
    )

    users, _ = await store.list_users()
    assert len(users) == 1, "the pending row must be consumed, not left beside the real one"
    (adopted,) = users
    assert adopted["user_id"] == "google_sub_1"
    assert adopted["roles"] == ["admin", "reviewer"]
    assert adopted["pending"] is False
    # The profile is the IdP's now, not the operator's guess at it.
    assert adopted["name"] == "Ada L"
    assert adopted["email_verified"] is True
    # Access predates the sign-in, and the row says so.
    assert adopted["created_at"] == pending["created_at"]


async def test_adoption_matches_the_address_case_insensitively(store):
    await store.create_pending_user(email="Ada@Example.com", name="Ada", roles=["admin"], provider="google")
    await store.upsert_user(
        user_id="google_sub_1", email="ADA@EXAMPLE.COM", name="Ada", provider="google", email_verified=True
    )
    users, _ = await store.list_users()
    assert len(users) == 1
    assert users[0]["roles"] == ["admin"]


async def test_adoption_never_overrides_the_access_of_someone_already_in_the_directory(store):
    """A returning user's own row is authoritative. Nothing should be adopted onto it — and there is
    nothing to adopt, because pre-creating that address was refused in the first place."""
    await store.upsert_user(
        user_id="google_sub_1", email="ada@example.com", name="Ada", provider="google", email_verified=True
    )
    await store.update_user_access("google_sub_1", roles=["admin"], disabled=True)

    await store.upsert_user(
        user_id="google_sub_1", email="ada@example.com", name="Ada", provider="google", email_verified=True
    )
    roles, disabled = await store.get_user_access("google_sub_1")
    assert (roles, disabled) == (["admin"], True)


async def test_a_pending_row_is_not_resolvable_by_email(store):
    """The security half of the design. `get_user_by_email` widens conversation shares, so it must
    only ever resolve an address someone has *proved* they own. Typing an address into the console
    grants that address roles when its owner signs in — it must not, on its own, hand whoever
    eventually claims it anything a share was pointed at."""
    await store.create_pending_user(email="ada@example.com", name="Ada", roles=["admin"], provider="google")
    assert await store.get_user_by_email("ada@example.com") is None


async def test_a_pending_row_becomes_resolvable_only_once_it_is_adopted(store):
    await store.create_pending_user(email="ada@example.com", name="Ada", roles=["admin"], provider="google")
    await store.upsert_user(
        user_id="google_sub_1", email="ada@example.com", name="Ada", provider="google", email_verified=True
    )
    resolved = await store.get_user_by_email("ada@example.com")
    assert resolved is not None and resolved.user_id == "google_sub_1"


async def test_a_pending_row_takes_role_edits_like_any_other(store):
    """It is a real directory row, so the console's existing PATCH works on it unchanged."""
    created = await store.create_pending_user(email="ada@example.com", name="Ada", roles=[], provider="google")
    assert created is not None
    updated = await store.update_user_access(created["user_id"], roles=["admin"], disabled=True)
    assert updated is not None and updated["roles"] == ["admin"] and updated["disabled"] is True

    await store.upsert_user(
        user_id="google_sub_1", email="ada@example.com", name="Ada", provider="google", email_verified=True
    )
    roles, disabled = await store.get_user_access("google_sub_1")
    assert (roles, disabled) == (["admin"], True), "an edit made before sign-in must survive it"


async def test_pending_user_ids_do_not_collide_across_addresses(store):
    assert pending_user_id("ada@example.com", "google") != pending_user_id("grace@example.com", "google")


async def test_a_pending_id_is_safe_in_a_url_path(store):
    """The launcher relays `/admin/users/{user_id}` only for `[A-Za-z0-9_.-]`, so an id outside that
    set would produce a row the console lists and can never edit."""
    generated = pending_user_id("ada+tag@example.com", "google")
    assert all(char.isalnum() or char in "_-." for char in generated)


async def test_only_a_verified_address_claims_a_pending_grant(store):
    """The operator named an address, not a person, so the provider's assertion that this signer
    owns it is the entire basis of the match. Without it there is nothing tying the two together."""
    await store.create_pending_user(email="ada@example.com", name="Ada", roles=["admin"], provider="google")
    await store.upsert_user(
        user_id="google_sub_1", email="ada@example.com", name="Ada", provider="google", email_verified=False
    )

    roles, _ = await store.get_user_access("google_sub_1")
    assert roles == [], "an unverified sign-in must not inherit the grant"

    users, _ = await store.list_users()
    # The grant is still there, unclaimed, and still says so.
    pending = [user for user in users if user["pending"]]
    assert len(pending) == 1 and pending[0]["roles"] == ["admin"]


async def test_a_later_verified_sign_in_still_claims_the_grant(store):
    """Refusing an unverified claim must not burn the grant — it stays until someone proves the
    address, which is the point of keeping the row rather than deleting it."""
    await store.create_pending_user(email="ada@example.com", name="Ada", roles=["admin"], provider="google")
    await store.upsert_user(
        user_id="google_unverified", email="ada@example.com", name="Ada", provider="google", email_verified=False
    )
    await store.upsert_user(
        user_id="google_verified", email="ada@example.com", name="Ada", provider="google", email_verified=True
    )

    roles, _ = await store.get_user_access("google_verified")
    assert roles == ["admin"]
    assert not [user for user in (await store.list_users())[0] if user["pending"]]


async def test_a_grant_is_not_claimed_by_a_sign_in_from_another_provider(store):
    """The merge-by-email hazard, closed.

    An operator's grant names an address *on an issuer*. Keyed on the address alone it would be
    claimed by the first verified sign-in from anywhere — so a row written for `github` would hand
    its roles to whoever signs in with Google from the same address, which is a different person as
    far as this directory is concerned.
    """
    await store.create_pending_user(email="ada@example.com", name="Ada", roles=["admin"], provider="github")
    await store.upsert_user(
        user_id="google_sub_1", email="ada@example.com", name="Ada", provider="google", email_verified=True
    )

    roles, _ = await store.get_user_access("google_sub_1")
    assert roles == [], "a Google sign-in must not claim a grant written for another provider"

    # And the grant is still there for the provider it was actually written for.
    pending = [user for user in (await store.list_users())[0] if user["pending"]]
    assert len(pending) == 1 and pending[0]["roles"] == ["admin"]

    await store.upsert_user(
        user_id="github_sub_1", email="ada@example.com", name="Ada", provider="github", email_verified=True
    )
    assert (await store.get_user_access("github_sub_1"))[0] == ["admin"]


async def test_one_address_can_be_granted_on_two_providers(store):
    """Identities are provider-scoped, so these are two users who happen to share an address — and
    an operator pre-granting both is expressing exactly that, not making a mistake."""
    assert await store.create_pending_user(email="ada@example.com", name="Ada", roles=["admin"], provider="google")
    assert await store.create_pending_user(email="ada@example.com", name="Ada", roles=["reviewer"], provider="github")

    users, _ = await store.list_users()
    assert sorted(user["roles"][0] for user in users if user["pending"]) == ["admin", "reviewer"]


async def test_pending_ids_do_not_collide_across_providers(store):
    assert pending_user_id("ada@example.com", "google") != pending_user_id("ada@example.com", "github")


async def test_a_sign_in_with_no_provider_recorded_claims_nothing(store):
    """There is no address-only grant to claim any more, and guessing which one was meant is the
    merge this avoids."""
    await store.create_pending_user(email="ada@example.com", name="Ada", roles=["admin"], provider="google")
    await store.upsert_user(user_id="sub_1", email="ada@example.com", name="Ada", email_verified=True)
    assert (await store.get_user_access("sub_1"))[0] == []
