"""Smoke tests for the ragbits-db-backed ``AuthSessionStore`` against a tmp-file database.

Session CRUD, consume-once OAuth states, the upsert + ``users_by_email`` index maintenance, and
the TTL sweep — the exact behaviors the SQL version guaranteed with constraints and ``WHERE``
clauses, now stated as store semantics.
"""

from __future__ import annotations

import string
from datetime import timedelta

import pytest
from rb2.auth import AUTH_SCHEMA, AuthSessionStore, Session, User
from rb2.auth.session_store import AccountLinkRequired, AddressSuperseded, UnverifiedIdentity
from rb2.auth.tables import (
    ADDRESSES,
    CREDENTIALS,
    IDENTITIES,
    OAUTH_STATES,
    SESSIONS,
    SESSIONS_BY_EXPIRY,
    USERS,
    now_utc,
)
from rb2.db import Database, apply_schemas


@pytest.fixture()
def db(tmp_path):
    database = Database.open(tmp_path / "auth-test.redb")
    apply_schemas(database, {"auth": AUTH_SCHEMA})
    return database


@pytest.fixture()
def store(db):
    return AuthSessionStore(db)


async def account_of(store, address: str) -> str:
    """The account id an address names.

    Ids are allocated, never derived (ADR 0071), so a test that wants one has to ask. That is the
    property under test as much as it is a convenience: nothing in the system can turn an address
    into an id any more, which is what stops an address change forking a person in two.
    """
    resolved = await store.account_for_address(address)
    assert resolved is not None, f"no account holds {address}"
    return resolved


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
    assert await store.consume_oauth_state("state-1") == (True, "/chat", None, None)
    assert await store.consume_oauth_state("state-1") == (False, None, None, None)


async def test_expired_oauth_state_is_rejected_and_removed(db, store):
    await store.save_oauth_state("state-old")
    # Age the row past its TTL by rewriting expires_at directly.
    with db.write_sync("auth") as txn:
        row = txn.get(OAUTH_STATES, ("state-old",))
        row["expires_at"] = now_utc() - timedelta(minutes=1)
        txn.put(OAUTH_STATES, ("state-old",), row)

    assert await store.consume_oauth_state("state-old") == (False, None, None, None)
    with db.read() as view:
        assert view.get(OAUTH_STATES, ("state-old",)) is None


# -- user directory ----------------------------------------------------------------------------


async def test_get_by_email_resolves_the_one_account_that_address_owns(store):
    """One address is one account (retired record 0069; current contract: ADR 0237), so there is nothing to disambiguate.

    This used to pick "the newest verified row" among several, because an address could appear on
    a row per provider. It cannot any more — the address *is* the key — so the only question left
    is whether the row is resolvable at all.
    """
    await store.upsert_user(
        email="ada@example.com",
        name="Ada",
        tenant_key="example.com",
        email_verified=True,
    )

    resolved = await store.get_user_by_email("ADA@example.COM")
    assert resolved is not None
    assert resolved.user_id == await account_of(store, "ada@example.com")
    assert resolved.tenant_key == "example.com"
    assert resolved.email_verified is True

    assert await store.get_user_by_email("") is None
    assert await store.get_user_by_email("nobody@example.com") is None


async def test_an_unverified_row_is_not_resolvable_by_email(store):
    """A share may widen access to a verified address only."""
    await store.upsert_user(email="ada@example.com", name="Ada", email_verified=False)

    assert await store.get_user_by_email("ada@example.com") is None


async def test_a_linked_identity_outranks_a_changed_address(db, store):
    """The identity is authoritative once linked (retired record 0069; current contract: ADR 0237).

    A person whose address changes at the issuer keeps the account they have always had — the
    ``(provider, subject)`` row still points at it — rather than forking a second one under the new
    address. That is the whole reason the identity is looked up before the address.
    """
    first = await store.upsert_user(
        email="old@example.com",
        name="Ada",
        provider="google",
        subject="sub-1",
        email_verified=True,
    )
    second = await store.upsert_user(
        email="new@example.com",
        name="Ada",
        provider="google",
        subject="sub-1",
        email_verified=True,
    )

    assert first.user_id.startswith("acct_")
    assert second.user_id == first.user_id, "the linked identity, not the new address, decides"
    with db.read() as view:
        assert [key for key, _ in view.prefix(IDENTITIES)] == [("google", "sub-1")]


async def test_project_admin_can_list_and_change_user_access(store):
    await store.upsert_user(email="a@example.com", name="A", email_verified=True)
    account = await account_of(store, "a@example.com")

    users, truncated = await store.list_users()
    assert truncated is False
    assert users[0]["roles"] == []
    assert users[0]["disabled"] is False

    updated = await store.update_user_access(account, roles=["reviewer", "admin", "admin"], disabled=True)
    assert updated is not None
    assert updated["roles"] == ["admin", "reviewer"]
    assert await store.get_user_access(account) == (["admin", "reviewer"], True)
    assert await store.update_user_access("missing", roles=[], disabled=False) is None


async def test_a_capped_directory_listing_says_that_it_is_capped(store):
    """A prefix presented as the whole directory is the failure that matters: an operator scanning
    for a user past the cap concludes they are not in the project."""
    for index in range(5):
        await store.upsert_user(email=f"cap{index}@example.com", name=str(index))

    users, truncated = await store.list_users(limit=3)
    assert len(users) == 3
    assert truncated is True

    users, truncated = await store.list_users(limit=500)
    assert len(users) >= 5
    assert truncated is False


async def test_the_directory_answers_a_stated_shape_not_the_stored_row(db, store):
    """The directory is a projection, so a column added to `auth/users` later does not reach the
    launcher — and through it a browser — merely by existing.

    This is the failure the `auth/credentials` table was split off to prevent, one table over: a
    `**row` splat is one careless column away from publishing whatever is next written on an
    account. The route's `response_model` filters it today; the store should not be relying on
    that.
    """
    await store.upsert_user(email="shape@example.com", name="Shape", email_verified=True)
    account = await account_of(store, "shape@example.com")

    with db.write_sync("auth") as view:
        row = view.get(USERS, (account,))
        row["a_column_a_later_feature_added"] = "must not be answered with"
        view.put(USERS, (account,), row)

    expected = {
        "user_id",
        "email",
        "name",
        "picture",
        "provider",
        "tenant_key",
        "roles",
        "disabled",
        "pending",
        "email_verified",
        # A person or a shared location's own account (ADR 0197) — stated, like every other field.
        "kind",
        "origin",
        "origin_source",
        # Group-derived roles, apart from the assigned ones (ADR 0237).
        "group_roles",
    }
    users, _ = await store.list_users()
    listed = next(user for user in users if user["user_id"] == account)
    assert set(listed) == expected

    updated = await store.update_user_access(account, roles=[], disabled=False)
    assert set(updated) == expected

    granted = await store.create_pending_user(email="grant@example.com", name="Grant", roles=[])
    assert set(granted) == expected


async def test_get_users_by_ids(store):
    await store.upsert_user(email="a@example.com", name="A", email_verified=True)
    await store.upsert_user(email="b@example.com", name="B", email_verified=False)

    a, b = await account_of(store, "a@example.com"), await account_of(store, "b@example.com")
    out = await store.get_users_by_ids([a, b, "missing"])
    assert set(out) == {a, b}
    assert out[a].email_verified is True
    assert out[b].email_verified is False


# -- the linking-review fixes (P0-1, P1-1..P1-4) -------------------------------------------------


async def test_the_resolved_tenant_is_the_accounts_stored_one(store):
    """P0-1: every sign-in's session must carry the account's tenant, so `upsert_user` hands it
    back — a later provider's freshly-derived tenant must never reach a snapshot."""
    first = await store.upsert_user(
        email="ada@example.com",
        name="Ada",
        provider="google",
        subject="g1",
        tenant_key="example.com",
        email_verified=True,
    )
    # A second identity reaches the account only by an operator's grant (ADR 0237).
    await store.grant_link(first.user_id, provider="cognito", address="ada@example.com")
    second = await store.upsert_user(
        email="ada@example.com",
        name="Ada",
        provider="cognito",
        subject="c1",
        tenant_key="oidc:cognito",
        email_verified=True,
    )

    assert first.tenant_key == "example.com"
    assert second.tenant_key == "example.com", "the stored tenant, not this provider's"
    assert await store.account_tenant(await account_of(store, "ada@example.com")) == "example.com"
    assert await store.account_tenant("nobody@example.com") is None


async def test_a_claimed_pending_row_is_stamped_with_the_sign_ins_tenant(store):
    """P1-3: a pre-created row carries no tenant (nobody signed in to derive one); the claiming
    sign-in is its one chance to stamp it — "stamped once" measures a value, not a row."""
    await store.create_pending_user(email="ada@example.com", name="Ada", roles=["admin"])

    resolved = await store.upsert_user(
        email="ada@example.com",
        name="Ada",
        provider="google",
        subject="g1",
        tenant_key="example.com",
        email_verified=True,
    )

    assert resolved.tenant_key == "example.com"
    await store.grant_link(resolved.user_id, provider="cognito", address="ada@example.com")
    later = await store.upsert_user(
        email="ada@example.com",
        name="Ada",
        provider="cognito",
        subject="c1",
        tenant_key="something-else",
        email_verified=True,
    )
    assert later.tenant_key == "example.com", "and it stays stamped"


async def test_an_unverified_linked_sign_in_cannot_rewrite_the_address(store):
    """P1-1: the link proves the *account*, never the address — an unverified, signer-chosen
    email must not overwrite what a verified sign-in wrote (directory spoofing)."""
    await store.upsert_user(
        email="attacker@evil.example",
        name="Mallory",
        provider="corp",
        subject="mal-1",
        email_verified=True,
    )

    # The issuer relays a self-edited, unverified profile email naming the victim.
    await store.upsert_user(
        email="victim@corp.example",
        name="Mallory",
        provider="corp",
        subject="mal-1",
        email_verified=False,
    )

    account = await account_of(store, "attacker@evil.example")
    users, _ = await store.list_users()
    row = next(u for u in users if u["user_id"] == account)
    assert row["email"] == "attacker@evil.example", "the displayed address did not move"
    # And nothing was recorded for the address it asserted: an unverified sign-in writes no
    # address row at all, which is what stops it locking or unlocking one (ADR 0071).
    assert await store.account_for_address("victim@corp.example") is None


async def test_a_verified_rename_locks_the_abandoned_address(store):
    """P1-4 (as decided): issuers recycle addresses, so a key whose holder verifiably moved away
    resolves nothing by address — linked identities only — until an administrator intervenes."""
    await store.upsert_user(
        email="old@corp.example",
        name="Ada",
        provider="google",
        subject="ada-1",
        tenant_key="corp.example",
        email_verified=True,
    )
    # Ada verifiably renames at the issuer; her linked identity keeps her account.
    moved = await store.upsert_user(
        email="new@corp.example",
        name="Ada",
        provider="google",
        subject="ada-1",
        email_verified=True,
    )
    assert moved.user_id == await account_of(store, "new@corp.example"), "one account, new address"

    # The new hire who inherits old@ verifies it — and is refused, not handed Ada's history.
    with pytest.raises(AddressSuperseded):
        await store.upsert_user(
            email="old@corp.example",
            name="New Hire",
            provider="google",
            subject="hire-1",
            email_verified=True,
        )

    # Shares must not resolve the moved address either.
    assert await store.get_user_by_email("old@corp.example") is None
    # Ada's own linked sign-in still works.
    again = await store.upsert_user(
        email="new@corp.example",
        name="Ada",
        provider="google",
        subject="ada-1",
        email_verified=True,
    )
    assert again.user_id == moved.user_id, "still the one account"


async def test_a_password_reset_leaves_a_linked_profile_alone(store):
    """P1-2: an admin reset changes the secret and nothing else — the old behaviour wiped the
    address off a linked row and silently broke every share to it."""
    await store.upsert_user(
        email="ada@corp.example",
        name="Ada Lovelace",
        provider="google",
        subject="g1",
        tenant_key="corp.example",
        email_verified=True,
    )

    await store.set_password(
        "ada@corp.example",
        username="ada@corp.example",
        password_hash="$argon2id$fake",
        must_change_password=True,
    )

    resolved = await store.get_user_by_email("ada@corp.example")
    assert resolved is not None, "the reset did not unresolve her"
    assert resolved.name == "Ada Lovelace", "nor rename her"
    assert resolved.tenant_key == "corp.example"
    assert await store.get_credential(await account_of(store, "ada@corp.example")) is not None


async def test_set_password_still_creates_a_fresh_account_in_the_local_shape(store):
    """The other half of P1-2: provisioning someone new still works, in `create_local_user`'s
    shape — the address is the account, vouched for by the operator's act of naming it."""
    await store.set_password(
        "new@corp.example",
        username="new@corp.example",
        password_hash="$argon2id$fake",
        must_change_password=True,
    )

    resolved = await store.get_user_by_email("new@corp.example")
    assert resolved is not None
    assert resolved.user_id == await account_of(store, "new@corp.example")
    tenant = await store.account_tenant(resolved.user_id)
    assert tenant == resolved.user_id, "a local account is its own tenant, named by its account id"


# -- address locking, relinking and the verified-claim gate (retired record 0069; current contract: ADR 0237) ---------------------------


async def test_a_reset_cannot_staple_a_password_onto_a_locked_address(store):
    """P1-1: the lock refuses address-resolution, and `set_password` is the other door to the same
    row — provisioning a password onto it would hand the recycled address the old account."""
    await store.upsert_user(
        email="old@corp",
        name="Ada",
        provider="google",
        subject="ada",
        tenant_key="corp",
        email_verified=True,
    )
    await store.upsert_user(
        email="new@corp",
        name="Ada",
        provider="google",
        subject="ada",
        email_verified=True,
    )

    with pytest.raises(AddressSuperseded):
        await store.set_password("old@corp", username="old@corp", password_hash="$fake", must_change_password=True)
    assert await store.account_for_address("old@corp") is None, "still nobody's to provision"


async def test_an_administrator_releases_a_recycled_address_rather_than_transferring_it(db, store):
    """The recycled-address answer under ADR 0071: a release, never a transfer.

    The old lever handed the *account* to the new holder and unlinked the previous holder's
    identities to stop them signing back into it — which meant fixing a mistaken lock cost the
    mover every way they had of signing in. Releasing the address costs them nothing: they keep
    their account, their history and every identity, and the new holder simply gets an account of
    their own."""
    await store.upsert_user(
        email="old@corp",
        name="Ada",
        provider="google",
        subject="ada",
        tenant_key="corp",
        email_verified=True,
    )
    await store.upsert_user(
        email="new@corp",
        name="Ada",
        provider="google",
        subject="ada",
        email_verified=True,
    )

    ada = await account_of(store, "new@corp")
    released_from = await store.release_address("old@corp")
    assert released_from == ada, "the address came off Ada's account"

    with db.read() as view:
        assert [key for key, _ in view.prefix(IDENTITIES)] == [("google", "ada")], (
            "Ada keeps every way she had of signing in — a release is not a punishment"
        )
    assert await store.account_for_address("new@corp") == ada, "and keeps her current address"

    # The new holder is now provisionable, and lands on an account of their own.
    await store.set_password("old@corp", username="old@corp", password_hash="$fake", must_change_password=True)
    new_holder = await account_of(store, "old@corp")
    assert new_holder != ada, "a different person, a different account"
    assert await store.get_credential(new_holder) is not None


async def test_the_original_holder_moving_back_lifts_their_own_lock(store):
    """P1-2: the lock exists to protect the mover; it must not strand them when they return."""
    await store.upsert_user(
        email="old@corp",
        name="Ada",
        provider="google",
        subject="ada",
        tenant_key="corp",
        email_verified=True,
    )
    await store.upsert_user(
        email="new@corp",
        name="Ada",
        provider="google",
        subject="ada",
        email_verified=True,
    )

    back = await store.upsert_user(
        email="old@corp",
        name="Ada",
        provider="google",
        subject="ada",
        email_verified=True,
    )

    assert back.user_id == await account_of(store, "old@corp"), "the same account throughout"
    assert await store.get_user_by_email("old@corp") is not None, "resolvable again"


async def test_a_reset_adopts_a_pending_row_instead_of_stranding_it(store):
    """P1-6: pre-create a grant, then give the person a password — the natural operator flow. The
    account must end up live, not pending-yet-signin-able and invisible to every share."""
    await store.create_pending_user(email="ada@corp", name="Ada", roles=["admin"])

    await store.set_password("ada@corp", username="ada@corp", password_hash="$fake", must_change_password=True)

    account = await account_of(store, "ada@corp")
    users, _ = await store.list_users()
    row = next(u for u in users if u["user_id"] == account)
    assert not row.get("pending"), "claimed, not left waiting"
    assert row["roles"] == ["admin"], "the operator's grant survives"
    assert await store.get_user_by_email("ada@corp") is not None, "shares resolve her now"


async def test_a_provider_sign_in_without_a_subject_still_faces_the_verification_gate(store):
    """P1-5: the gate keyed on `subject`, which defaults to None — a custom user_factory that
    omitted it opted out of verification entirely and could claim a pending grant with its roles."""
    await store.create_pending_user(email="ada@corp", name="Ada", roles=["admin"])

    with pytest.raises(UnverifiedIdentity):
        await store.upsert_user(
            email="ada@corp",
            name="Spoof",
            provider="corp",
            email_verified=False,  # no subject — the old opt-out
        )

    account = await account_of(store, "ada@corp")
    users, _ = await store.list_users()
    row = next(u for u in users if u["user_id"] == account)
    assert row["pending"] is True, "the grant is still unclaimed"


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
# One account per person: pre-created rows, and linking a second provider to one
# ----------------------------------------------------------------------------


async def test_create_pending_user_lists_as_a_directory_row(store):
    created = await store.create_pending_user(email="Ada@Example.com", name="Ada L", roles=["admin"])

    assert created is not None
    assert created["user_id"].startswith("acct_") and created["email"] == "ada@example.com"
    assert created["pending"] is True
    assert created["roles"] == ["admin"]
    assert await store.get_user_by_email("ada@example.com") is None, "unproven, so no share resolves it"

    users, _truncated = await store.list_users()
    assert [u["email"] for u in users] == ["ada@example.com"]


async def test_create_pending_user_normalizes_the_address_for_its_key(store):
    first = await store.create_pending_user(email="  ADA@example.COM ", name="Ada", roles=[])

    assert first is not None and first["email"] == "ada@example.com"
    # The same address in another spelling is the same row, so a second grant is a conflict.
    assert await store.create_pending_user(email="ada@EXAMPLE.com", name="Ada", roles=[]) is None


async def test_create_pending_user_conflicts_with_anyone_already_in_the_directory(store):
    """A person already in the directory is edited where they are, never shadowed by a grant.

    Under the old provider-scoped key this had to be three separate cases (a pending row, a
    signed-in row, an unverified row). One address is now one row, so it is one case.
    """
    await store.upsert_user(email="ada@example.com", name="Ada", email_verified=True)

    assert await store.create_pending_user(email="ada@example.com", name="Ada", roles=["admin"]) is None


async def test_first_verified_sign_in_claims_the_grant_and_keeps_its_roles(store):
    await store.create_pending_user(email="ada@example.com", name="Ada L", roles=["admin", "ops"])

    account = await store.upsert_user(
        email="ada@example.com",
        name="Ada Lovelace",
        provider="google",
        subject="sub-1",
        tenant_key="example.com",
        email_verified=True,
    )

    assert account.user_id == await account_of(store, "ada@example.com")
    roles, disabled = await store.get_user_access(account.user_id)
    assert roles == ["admin", "ops"], "the operator's grant survives the first sign-in"
    assert disabled is False
    users, _ = await store.list_users()
    assert len(users) == 1 and not users[0].get("pending"), "claimed, not duplicated"


async def test_a_grant_is_claimed_by_whichever_provider_verifies_the_address(store):
    """The inversion this decision is for (retired record 0069; current contract: ADR 0237 superseding ADR 0048's provider pairing).

    A grant is written for a *person*. Any provider that verifies the address proves that person,
    so the operator no longer has to predict which one they will use.
    """
    await store.create_pending_user(email="ada@example.com", name="Ada", roles=["admin"])

    account = await store.upsert_user(
        email="ada@example.com",
        name="Ada",
        provider="cognito",
        subject="sub-9",
        email_verified=True,
    )

    assert account.user_id == await account_of(store, "ada@example.com")
    assert (await store.get_user_access(account.user_id))[0] == ["admin"]


async def test_an_unverified_sign_in_reaches_nothing(store):
    """The rule that replaces provider-scoping: only a verified address may link, claim or create."""
    await store.create_pending_user(email="ada@example.com", name="Ada", roles=["admin"])

    with pytest.raises(UnverifiedIdentity):
        await store.upsert_user(
            email="ada@example.com",
            name="Impostor",
            provider="google",
            subject="spoof",
            email_verified=False,
        )

    users, _ = await store.list_users()
    assert users[0]["pending"] is True, "the grant is still unclaimed"
    assert (await store.get_user_access(await account_of(store, "ada@example.com")))[0] == ["admin"]


async def test_a_later_verified_sign_in_still_claims_the_grant(store):
    """Refusing an unverified attempt must not burn the grant."""
    await store.create_pending_user(email="ada@example.com", name="Ada", roles=["admin"])
    with pytest.raises(UnverifiedIdentity):
        await store.upsert_user(
            email="ada@example.com",
            name="Ada",
            provider="google",
            subject="sub-1",
            email_verified=False,
        )

    await store.upsert_user(
        email="ada@example.com",
        name="Ada",
        provider="google",
        subject="sub-1",
        email_verified=True,
    )

    assert (await store.get_user_access(await account_of(store, "ada@example.com")))[0] == ["admin"]


async def test_a_password_account_and_a_google_sign_in_are_one_person_once_linked(store):
    """Sign in with a password, then with Google: one account — but only by a deliberate link.

    The address alone no longer joins them (ADR 0237): Google's first sign-in at an address the
    password account holds is refused with a reason, and nothing is written. An operator's grant (or
    the person's own link) is what makes them one account, roles and password intact.
    """
    await store.create_local_user(
        "ada@example.com",
        username="ada@example.com",
        password_hash="$argon2id$fake",
        roles=["admin"],
        must_change_password=False,
    )
    local = await account_of(store, "ada@example.com")

    with pytest.raises(AccountLinkRequired):
        await store.upsert_user(
            email="ada@example.com",
            name="Ada",
            provider="google",
            subject="google-sub",
            email_verified=True,
        )
    assert [i["provider"] for i in await store.identities_of(local)] == ["password"], "nothing was linked"

    await store.grant_link(local, provider="google", address="ada@example.com")
    account = await store.upsert_user(
        email="ada@example.com",
        name="Ada",
        provider="google",
        subject="google-sub",
        email_verified=True,
    )

    assert account.user_id == await account_of(store, "ada@example.com")
    users, _ = await store.list_users()
    assert len(users) == 1, "one person, one row"
    assert (await store.get_user_access(account.user_id))[0] == ["admin"], "roles survive the link"
    assert await store.get_credential(account.user_id) is not None, "the password still works"


async def test_providers_asserting_one_address_are_not_joined_by_it(store):
    """Same address, different identities: the first opens the account, the others are refused —
    neither merged into it nor given a second account the address cannot name (ADR 0237)."""
    first = await store.upsert_user(
        email="ada@example.com",
        name="Ada",
        provider="google",
        subject="g1",
        tenant_key="first-one-wins",
        email_verified=True,
    )
    for provider, subject in (("cognito", "c1"), ("corp", "k1")):
        with pytest.raises(AccountLinkRequired):
            await store.upsert_user(
                email="ada@example.com",
                name="Ada",
                provider=provider,
                subject=subject,
                tenant_key="first-one-wins",
                email_verified=True,
            )

    users, _ = await store.list_users()
    assert [u["user_id"] for u in users] == [first.user_id]
    assert [(i["provider"], i["subject"]) for i in await store.identities_of(first.user_id)] == [("google", "g1")]


async def test_two_addresses_are_two_accounts(store):
    await store.upsert_user(
        email="ada@example.com",
        name="Ada",
        provider="google",
        subject="g1",
        email_verified=True,
    )
    await store.upsert_user(
        email="bo@example.com",
        name="Bo",
        provider="google",
        subject="g2",
        email_verified=True,
    )

    users, _ = await store.list_users()
    assert sorted(u["email"] for u in users) == ["ada@example.com", "bo@example.com"]


async def test_the_tenant_is_stamped_once_and_a_later_provider_inherits_it(store):
    """ADR 0045 survives linking: two issuers would derive two tenants for one person."""
    await store.upsert_user(
        email="ada@example.com",
        name="Ada",
        provider="google",
        subject="g1",
        tenant_key="example.com",
        email_verified=True,
    )
    await store.grant_link(await account_of(store, "ada@example.com"), provider="cognito", address="ada@example.com")
    await store.upsert_user(
        email="ada@example.com",
        name="Ada",
        provider="cognito",
        subject="c1",
        tenant_key="oidc:cognito",
        email_verified=True,
    )

    resolved = await store.get_user_by_email("ada@example.com")
    assert resolved is not None and resolved.tenant_key == "example.com"


async def test_a_pending_row_is_not_resolvable_by_email_until_it_is_claimed(store):
    await store.create_pending_user(email="ada@example.com", name="Ada", roles=["admin"])
    assert await store.get_user_by_email("ada@example.com") is None

    await store.upsert_user(
        email="ada@example.com",
        name="Ada",
        provider="google",
        subject="sub-1",
        email_verified=True,
    )

    resolved = await store.get_user_by_email("ada@example.com")
    assert resolved is not None and resolved.user_id == await account_of(store, "ada@example.com")


async def test_a_pending_row_takes_role_edits_like_any_other(store):
    created = await store.create_pending_user(email="ada@example.com", name="Ada", roles=[])
    assert created is not None

    await store.update_user_access(created["user_id"], roles=["ops"], disabled=False)

    assert (await store.get_user_access(created["user_id"]))[0] == ["ops"]


async def test_an_account_id_is_safe_in_a_relayed_url_path(store):
    """The id travels as a path segment on ``/admin/users/{user_id}``.

    The launcher restricts that segment (``admin.rs::is_relayable_user_id``); an address is
    accepted there because ``@`` cannot steer a request, and it is what makes an account
    addressable through the console at all.
    """
    created = await store.create_pending_user(email="ada@example.com", name="Ada", roles=[])

    assert created is not None
    assert set(created["user_id"]) <= set(string.ascii_lowercase + string.digits + "_-.@")


async def test_a_returning_identity_survives_the_issuer_dropping_verification(store):
    """The link is the proof once made; a person is not locked out of an account they own."""
    await store.upsert_user(
        email="ada@example.com",
        name="Ada",
        provider="google",
        subject="sub-1",
        email_verified=True,
    )

    account = await store.upsert_user(
        email="ada@example.com",
        name="Ada",
        provider="google",
        subject="sub-1",
        email_verified=False,
    )

    assert account.user_id == await account_of(store, "ada@example.com")


# -- the live-probe findings (REVIEW-live-probe.md P0-1, P1-3) -----------------------------------


async def test_an_unverified_sign_in_cannot_lift_a_recycled_address_lock(store):
    """The takeover the probe reproduced: one unverified assertion opened someone else's account.

    ``address_moved`` used to be recomputed from the *asserted* address while the verification flag
    had already been restored from the stored row — so an unverified sign-in decided, with a
    borrowed `True`, that an address was no longer superseded. The next holder of the recycled
    address then walked straight into the previous holder's account, roles and all.

    There is no such field now: whether an address is current lives on the address row, and only a
    provider-asserted-verified sign-in writes one.
    """
    ada = await store.upsert_user(
        email="ada@corp.example",
        name="Ada",
        provider="google",
        subject="ada-1",
        tenant_key="corp.example",
        email_verified=True,
    )
    await store.update_user_access(ada.user_id, roles=["admin"], disabled=False)
    # Ada moves; the old address stays hers, superseded.
    await store.upsert_user(
        email="ada@new.example",
        name="Ada",
        provider="google",
        subject="ada-1",
        email_verified=True,
    )

    # Ada's issuer stops asserting verification and reports her old address. This is the sign-in
    # that used to clear the lock.
    await store.upsert_user(
        email="ada@corp.example",
        name="Ada",
        provider="google",
        subject="ada-1",
        email_verified=False,
    )

    # Mallory is given the recycled address and verifies it.
    with pytest.raises(AddressSuperseded):
        await store.upsert_user(
            email="ada@corp.example",
            name="Mallory",
            provider="okta",
            subject="mal-1",
            tenant_key="corp.example",
            email_verified=True,
        )
    assert await store.account_for_address("ada@corp.example") is None, "still nobody's to take"
    roles, _ = await store.get_user_access(ada.user_id)
    assert roles == ["admin"], "and Ada still holds her own account"


async def test_an_unverified_sign_in_cannot_lock_a_good_address_either(store):
    """The same bug in the other direction: it could *set* the lock on an account that never moved,
    refusing every provider the person had not yet linked — and the only remedy destroyed their
    links."""
    ada = await store.upsert_user(
        email="ada@corp.example",
        name="Ada",
        provider="google",
        subject="ada-1",
        tenant_key="corp.example",
        email_verified=True,
    )

    await store.upsert_user(
        email="whatever@attacker.example",
        name="Ada",
        provider="google",
        subject="ada-1",
        email_verified=False,
    )

    assert await store.account_for_address("ada@corp.example") == ada.user_id, "still current"
    await store.grant_link(ada.user_id, provider="okta", address="ada@corp.example")
    second = await store.upsert_user(
        email="ada@corp.example",
        name="Ada",
        provider="okta",
        subject="ada-2",
        email_verified=True,
    )
    assert second.user_id == ada.user_id, "her other provider still reaches her account"


async def test_an_issuer_rename_does_not_fork_a_person_across_providers(store):
    """The fork the probe reproduced: one person, two accounts, two tenants.

    Under the address-as-key model a rename left the account keyed by the address the person had
    left, with no record of the one they moved to — so the *next* provider asserting their current
    address found nothing and opened a second account, with a tenant of its own. The address rows
    are what close it: the new address is recorded against the same account, so the second provider
    resolves to it.
    """
    ada = await store.upsert_user(
        email="ada@corp.example",
        name="Ada",
        provider="google",
        subject="ada-1",
        tenant_key="corp.example",
        email_verified=True,
    )
    moved = await store.upsert_user(
        email="ada@new.example",
        name="Ada",
        provider="google",
        subject="ada-1",
        email_verified=True,
    )
    assert moved.user_id == ada.user_id

    # A second provider, asserting the address she uses now: the address is recorded against her
    # account, so it is not free — the sign-in is refused rather than forked (ADR 0071) or joined
    # by address (ADR 0237).
    with pytest.raises(AccountLinkRequired):
        await store.upsert_user(
            email="ada@new.example",
            name="Ada",
            provider="okta",
            subject="ada-2",
            tenant_key="new.example",
            email_verified=True,
        )
    users, _ = await store.list_users()
    assert len(users) == 1, "no second account was opened"

    await store.grant_link(ada.user_id, provider="okta", address="ada@new.example")
    okta = await store.upsert_user(
        email="ada@new.example",
        name="Ada",
        provider="okta",
        subject="ada-2",
        tenant_key="new.example",
        email_verified=True,
    )

    assert okta.user_id == ada.user_id, "one person, one account"
    assert okta.tenant_key == "corp.example", "and one tenant — never the second provider's"
    users, _ = await store.list_users()
    assert len(users) == 1, f"no second account was opened: {[u['email'] for u in users]}"


async def test_a_linked_identity_wins_over_an_address_another_account_holds(store):
    """ADR 0071 refused this disagreement because the address could choose between accounts. Since
    ADR 0237 it chooses nothing: the identity reaches its own account, the address stays its
    holder's, and neither account moves."""
    ada = await store.upsert_user(
        email="ada@corp.example",
        name="Ada",
        provider="google",
        subject="ada-1",
        email_verified=True,
    )
    await store.upsert_user(
        email="bo@corp.example",
        name="Bo",
        provider="okta",
        subject="bo-1",
        email_verified=True,
    )

    bo = await account_of(store, "bo@corp.example")

    # Ada's google identity now asserts Bo's address.
    again = await store.upsert_user(
        email="bo@corp.example",
        name="Ada",
        provider="google",
        subject="ada-1",
        email_verified=True,
    )
    assert again.user_id == ada.user_id
    assert await store.account_for_address("bo@corp.example") == bo, "the address is still Bo's"
    assert await store.account_for_address("ada@corp.example") == ada.user_id, "and Ada's is still hers"


# --- removing an account (ADR 0147) ---------------------------------------------------------------


async def test_deleting_an_account_removes_every_way_it_could_be_used(db, store):
    """ "This project no longer admits them" is the whole meaning of the write, so every row that
    could still admit them has to go in the same transaction: the account, the addresses that name
    it, the identities that prove it, the password, and every live session."""
    resolved = await store.upsert_user(email="ada@example.com", name="Ada", email_verified=True)
    user_id = resolved.user_id
    await store.set_password("ada@example.com", username="ada", password_hash="x", must_change_password=False)
    session = make_session("delete-me", user_id=user_id)
    await store.create_session(session)

    removed = await store.delete_user(user_id)

    assert removed is not None and removed["user_id"] == user_id
    assert await store.get_session("delete-me") is None
    with db.read() as view:
        assert view.get(USERS, (user_id,)) is None
        assert view.get(CREDENTIALS, (user_id,)) is None
        assert [key for key, row in view.prefix(ADDRESSES) if row.get("user_id") == user_id] == []
        assert [key for key, row in view.prefix(IDENTITIES) if row.get("user_id") == user_id] == []
        assert [key for key, row in view.prefix(SESSIONS) if row.get("user_id") == user_id] == []
        # The by-expiry index goes with the session rather than being left pointing at nothing.
        assert [key for key, _ in view.prefix(SESSIONS_BY_EXPIRY) if key[1] == "delete-me"] == []


async def test_a_released_address_opens_a_new_account_after_a_deletion(store):
    """Released, not held: the address is free, and the next verified sign-in under it opens an
    account of its own. Deleting and re-inviting somebody is therefore not an undo — they come back
    with a new id, and their old conversations stay under the old one (ADR 0071)."""
    first = (await store.upsert_user(email="ada@example.com", name="Ada", email_verified=True)).user_id

    await store.delete_user(first)
    second = (await store.upsert_user(email="ada@example.com", name="Ada", email_verified=True)).user_id

    assert second != first


async def test_deleting_an_account_that_is_not_there_says_so(store):
    """``None`` rather than a silent success, because the route answers it as a 404: an operator
    clicking delete on a row somebody else already removed should be told, not reassured."""
    assert await store.delete_user("acct_does_not_exist") is None
