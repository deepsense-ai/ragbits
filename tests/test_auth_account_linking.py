"""Provider-independent identity (ADR 0237): an account is reached by its linked identity alone.

An address is an attribute of an account and never joins a second identity to it. Linking is a
deliberate act — an operator's link, an operator's one-time link grant, an operator's pre-created
account — and a sign-in provider's group mapping derives roles beside, never over, what an operator
assigned. Every fixture here is fictional: example domains, made-up subjects, a zero GUID tenant.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from conftest import SIGN_IN_ENV
from fastapi.testclient import TestClient
from launcher_credential import Launcher
from rb2.serve.app import build_fastapi_app
from rb2.auth.oidc import OidcDiscoveryError
from rb2.web import WebChannel
from rb2.auth import (
    AUTH_SCHEMA,
    AuthSessionStore,
    GroupRoleMapping,
    Session,
    User,
    auth,
    entra_id_provider,
    entra_user_factory,
)
from rb2.auth.launcher_login import HOOK_PATH, HOOK_SCOPE
from rb2.auth.registry import SignInCompleted, SignInFailed
from rb2.auth.session_store import (
    AccountLinkRequired,
    IdentityIssuerMismatch,
    IdentityLinkRefused,
    LinkTargetMissing,
)
from rb2.auth.tables import ADDRESSES, IDENTITIES, LINK_GRANTS, USERS, now_utc
from rb2.auth.types import SignInRefused
from rb2.db import Database, apply_schemas

TENANT_ID = "00000000-0000-0000-0000-0000000000aa"
OTHER_TENANT_ID = "00000000-0000-0000-0000-0000000000bb"
ENTRA_ISSUER = f"https://login.microsoftonline.com/{TENANT_ID}/v2.0"


@pytest.fixture()
def db(tmp_path):
    database = Database.open(tmp_path / "linking.redb")
    apply_schemas(database, {"auth": AUTH_SCHEMA})
    return database


@pytest.fixture()
def store(db):
    return AuthSessionStore(db)


async def sign_in(store, provider, subject, email, *, verified=True, issuer=None, **kwargs):
    return await store.upsert_user(
        email=email,
        name=email.split("@")[0],
        provider=provider,
        subject=subject,
        email_verified=verified,
        issuer=issuer,
        **kwargs,
    )


def read(db, fn):
    with db.read() as view:
        return fn(view)


def session_for(session_id: str, user_id: str, provider: str, subject: str | None) -> Session:
    now = now_utc()
    return Session(
        session_id=session_id,
        user=User(user_id=user_id, subject=subject, username="ada", email="ada@example.com"),
        provider=provider,
        oauth_token="",
        token_type="Bearer",
        created_at=now,
        expires_at=now + timedelta(hours=1),
    )


# --- same address, different identities ------------------------------------------------------------


async def test_a_second_identity_at_an_address_in_use_is_refused_and_writes_nothing(db, store):
    ada = await sign_in(store, "google", "g-ada", "ada@example.com")
    before = read(db, lambda view: (dict(view.prefix(USERS)), dict(view.prefix(IDENTITIES))))

    with pytest.raises(AccountLinkRequired) as refused:
        await sign_in(store, "microsoft", "m-ada", "ada@example.com")

    assert "ada@example.com" not in str(refused.value), "the address is masked: the message reaches logs"
    after = read(db, lambda view: (dict(view.prefix(USERS)), dict(view.prefix(IDENTITIES))))
    assert after == before, "neither merged nor a second account"
    assert [i["provider"] for i in await store.identities_of(ada.user_id)] == ["google"]


async def test_one_subject_under_two_provider_names_is_two_identities(store):
    """A subject is unique only within its issuer, so the provider name is part of the identity."""
    first = await sign_in(store, "google", "same-subject", "ada@example.com")
    second = await sign_in(store, "microsoft", "same-subject", "bo@example.com")

    assert first.user_id != second.user_id


async def test_a_pending_account_is_claimed_once_and_then_needs_a_link(store):
    """The operator's pre-created account is an authorized operation; it is claimed by the first
    verified sign-in, after which the address joins nobody else."""
    pending = await store.create_pending_user(email="ada@example.com", name="Ada", roles=["admin"])

    claimed = await sign_in(store, "microsoft", "m-ada", "ada@example.com")
    assert claimed.user_id == pending["user_id"]
    assert (await store.get_user_access(claimed.user_id))[0] == ["admin"]

    with pytest.raises(AccountLinkRequired):
        await sign_in(store, "google", "g-ada", "ada@example.com")


# --- the issuer is pinned ----------------------------------------------------------------------------


async def test_an_identity_is_pinned_to_the_issuer_it_was_first_seen_under(store):
    ada = await sign_in(store, "corp", "s-1", "ada@example.com", issuer="https://issuer-a.example")

    again = await sign_in(store, "corp", "s-1", "ada@example.com", issuer="https://issuer-a.example")
    assert again.user_id == ada.user_id

    with pytest.raises(IdentityIssuerMismatch):
        await sign_in(store, "corp", "s-1", "ada@example.com", issuer="https://issuer-b.example")
    # A launcher hook that sends no issuer is not a different issuer.
    assert (await sign_in(store, "corp", "s-1", "ada@example.com")).user_id == ada.user_id


@pytest.mark.parametrize("first", ["accounts.issuer-a.example", "https://accounts.issuer-a.example/"])
async def test_an_issuers_two_spellings_of_its_own_name_are_one_pin(store, first):
    """A provider may accept both ``https://host`` and the bare host (Google mints both); either is one issuer."""
    ada = await sign_in(store, "corp", "s-1", "ada@example.com", issuer=first)
    for spelling in ("https://accounts.issuer-a.example", "accounts.issuer-a.example"):
        assert (await sign_in(store, "corp", "s-1", "ada@example.com", issuer=spelling)).user_id == ada.user_id
    [identity] = await store.identities_of(ada.user_id)
    assert identity["issuer"] == "https://accounts.issuer-a.example"
    with pytest.raises(IdentityIssuerMismatch):
        await sign_in(store, "corp", "s-1", "ada@example.com", issuer="http://accounts.issuer-a.example")


async def test_an_identity_from_before_the_record_adopts_its_next_issuer(db, store):
    ada = await sign_in(store, "corp", "s-1", "ada@example.com")
    with db.write_sync() as view:
        # As an upgraded file holds it: no issuer, no address, no method.
        view.put(IDENTITIES, ("corp", "s-1"), {"user_id": ada.user_id, "linked_at": now_utc()})

    await sign_in(store, "corp", "s-1", "ada@example.com", issuer="https://issuer-a.example")

    [identity] = await store.identities_of(ada.user_id)
    assert identity["issuer"] == "https://issuer-a.example"
    with pytest.raises(IdentityIssuerMismatch):
        await sign_in(store, "corp", "s-1", "ada@example.com", issuer="https://issuer-b.example")


# --- address changes -----------------------------------------------------------------------------------


async def test_a_rename_supersedes_only_the_address_that_identity_asserted(store):
    """Two identities of one account may assert two addresses; one issuer renaming its user must not
    retire what the other asserts."""
    ada = await sign_in(store, "google", "g-ada", "ada@old.example")
    await store.grant_link(ada.user_id, provider="microsoft", address="ada@corp.example")
    await sign_in(store, "microsoft", "m-ada", "ada@corp.example")

    await sign_in(store, "google", "g-ada", "ada@new.example")

    assert await store.account_for_address("ada@new.example") == ada.user_id
    assert await store.account_for_address("ada@corp.example") == ada.user_id, "the other identity's stays current"
    assert await store.account_for_address("ada@old.example") is None, "the renamed one is superseded"
    assert (await store.get_account(ada.user_id))["email"] == "ada@new.example", "it replaced the primary"


async def test_an_address_change_never_moves_the_account_or_frees_the_old_address(db, store):
    ada = await sign_in(store, "google", "g-ada", "ada@old.example")
    moved = await sign_in(store, "google", "g-ada", "ada@new.example")
    assert moved.user_id == ada.user_id

    row = read(db, lambda view: view.get(ADDRESSES, ("ada@old.example",)))
    assert row["user_id"] == ada.user_id and row["superseded_at"] is not None


# --- explicit links ------------------------------------------------------------------------------------


async def test_an_operator_links_an_identity_without_comparing_addresses(store):
    ada = await sign_in(store, "google", "g-ada", "ada@personal.example")

    linked = await store.link_identity(
        ada.user_id, provider="microsoft", subject="object-ada", linked_by="ops@example.com"
    )
    assert linked["method"] == "admin" and linked["linked_by"] == "ops@example.com"

    reached = await sign_in(store, "microsoft", "object-ada", "ada@corp.example")
    assert reached.user_id == ada.user_id
    assert await store.account_for_address("ada@corp.example") == ada.user_id, "a free address is recorded"
    assert (await store.get_account(ada.user_id))["email"] == "ada@personal.example", "and the primary stays"


async def test_a_link_is_idempotent_and_never_moves_an_identity(store):
    ada = await sign_in(store, "google", "g-ada", "ada@example.com")
    bo = await sign_in(store, "google", "g-bo", "bo@example.com")

    first = await store.link_identity(ada.user_id, provider="microsoft", subject="object-ada")
    assert await store.link_identity(ada.user_id, provider="microsoft", subject="object-ada") == first

    with pytest.raises(IdentityLinkRefused):
        await store.link_identity(ada.user_id, provider="google", subject="g-bo")
    assert (await sign_in(store, "google", "g-bo", "bo@example.com")).user_id == bo.user_id


async def test_a_link_to_a_missing_account_or_a_location_identity_is_refused(store):
    ada = await sign_in(store, "google", "g-ada", "ada@example.com")
    with pytest.raises(LinkTargetMissing):
        await store.link_identity("acct_missing", provider="microsoft", subject="object-ada")
    with pytest.raises(IdentityLinkRefused):
        await store.link_identity(ada.user_id, provider="slack-location", subject="T1:C1")
    with pytest.raises(IdentityLinkRefused):
        await store.link_identity(ada.user_id, provider="microsoft", subject="has space")


# --- link grants ---------------------------------------------------------------------------------------


async def test_a_link_grant_is_spent_by_the_sign_in_it_admits(db, store):
    ada = await sign_in(store, "google", "g-ada", "ada@old.example")
    grant = await store.grant_link(
        ada.user_id, provider="microsoft", address="Ada@Corp.example", created_by="ops@example.com"
    )
    assert grant["address"] == "ada@corp.example"
    assert [g["provider"] for g in await store.link_grants_of(ada.user_id)] == ["microsoft"]

    reached = await sign_in(store, "microsoft", "object-ada", "ada@corp.example")

    assert reached.user_id == ada.user_id
    assert await store.link_grants_of(ada.user_id) == [], "spent"
    [_, microsoft] = sorted(await store.identities_of(ada.user_id), key=lambda i: i["provider"])
    assert microsoft["method"] == "grant"
    # Spent means a second identity under that address is refused like any other.
    with pytest.raises(AccountLinkRequired):
        await sign_in(store, "microsoft", "object-someone-else", "ada@corp.example")


async def test_a_link_grant_needs_a_verified_address_and_the_named_provider(store):
    ada = await sign_in(store, "google", "g-ada", "ada@old.example")
    await store.grant_link(ada.user_id, provider="microsoft", address="ada@corp.example")

    elsewhere = await sign_in(store, "okta", "o-ada", "ada@corp.example")
    assert elsewhere.user_id != ada.user_id, "another provider's sign-in is not the one granted"
    assert await store.link_grants_of(ada.user_id) != [], "and the grant is still unspent"


async def test_an_expired_link_grant_admits_nobody(db, store):
    ada = await sign_in(store, "google", "g-ada", "ada@old.example")
    await store.grant_link(ada.user_id, provider="microsoft", address="ada@corp.example")
    with db.write_sync() as view:
        row = view.get(LINK_GRANTS, ("microsoft", "ada@corp.example"))
        row["expires_at"] = now_utc() - timedelta(seconds=1)
        view.put(LINK_GRANTS, ("microsoft", "ada@corp.example"), row)

    stranger = await sign_in(store, "microsoft", "object-x", "ada@corp.example")

    assert stranger.user_id != ada.user_id
    assert read(db, lambda view: view.get(LINK_GRANTS, ("microsoft", "ada@corp.example"))) is None


async def test_a_link_grant_never_moves_an_identity_already_linked(store):
    ada = await sign_in(store, "google", "g-ada", "ada@example.com")
    bo = await sign_in(store, "microsoft", "object-bo", "bo@example.com")
    await store.grant_link(ada.user_id, provider="microsoft", address="bo@example.com")

    assert (await sign_in(store, "microsoft", "object-bo", "bo@example.com")).user_id == bo.user_id


async def test_link_grants_are_bounded_and_withdrawable(store):
    ada = await sign_in(store, "google", "g-ada", "ada@example.com")
    with pytest.raises(IdentityLinkRefused):
        await store.grant_link(
            ada.user_id, provider="microsoft", address="x@example.com", expires_in=timedelta(days=90)
        )
    with pytest.raises(LinkTargetMissing):
        await store.grant_link("acct_missing", provider="microsoft", address="x@example.com")
    with pytest.raises(IdentityLinkRefused):
        await store.grant_link(ada.user_id, provider="microsoft", address="not-an-address")

    await store.grant_link(ada.user_id, provider="microsoft", address="x@example.com")
    assert await store.withdraw_link_grant(provider="microsoft", address="X@example.com")
    assert not await store.withdraw_link_grant(provider="microsoft", address="x@example.com")


# --- revocation and isolation --------------------------------------------------------------------------


async def test_unlinking_ends_that_identitys_sessions_and_it_is_not_relinked_by_address(store):
    ada = await sign_in(store, "google", "g-ada", "ada@example.com")
    await store.link_identity(ada.user_id, provider="microsoft", subject="object-ada")
    await store.create_session(session_for("via-microsoft", ada.user_id, "microsoft", "object-ada"))
    await store.create_session(session_for("via-google", ada.user_id, "google", "g-ada"))

    assert await store.unlink_identity(ada.user_id, provider="microsoft", subject="object-ada")

    assert await store.get_session("via-microsoft") is None
    assert await store.get_session("via-google") is not None, "the other way in is untouched"
    assert not await store.unlink_identity(ada.user_id, provider="microsoft", subject="object-ada")
    # The address it asserted is the account's; that is no reason to link it back.
    await sign_in(store, "google", "g-ada", "ada@example.com")
    with pytest.raises(AccountLinkRequired):
        await sign_in(store, "microsoft", "object-ada", "ada@example.com")


async def test_unlinking_another_accounts_identity_does_nothing(store):
    ada = await sign_in(store, "google", "g-ada", "ada@example.com")
    bo = await sign_in(store, "google", "g-bo", "bo@example.com")

    assert not await store.unlink_identity(ada.user_id, provider="google", subject="g-bo")
    assert (await sign_in(store, "google", "g-bo", "bo@example.com")).user_id == bo.user_id


async def test_deleting_an_account_withdraws_the_grants_naming_it(db, store):
    ada = await sign_in(store, "google", "g-ada", "ada@example.com")
    bo = await sign_in(store, "google", "g-bo", "bo@example.com")
    await store.grant_link(ada.user_id, provider="microsoft", address="ada@corp.example")
    await store.grant_link(bo.user_id, provider="microsoft", address="bo@corp.example")

    await store.delete_user(ada.user_id)

    remaining = read(db, lambda view: [key for key, _ in view.prefix(LINK_GRANTS)])
    assert remaining == [("microsoft", "bo@corp.example")]


# --- group-derived roles ---------------------------------------------------------------------------------


async def test_derived_roles_sit_beside_assigned_ones_and_a_refresh_replaces_only_them(store):
    day = timedelta(hours=24)
    ada = await sign_in(
        store, "microsoft", "object-ada", "ada@example.com", group_roles=("analyst",), group_roles_max_age=day
    )
    await store.update_user_access(ada.user_id, roles=["admin"], disabled=False)

    assert (await store.get_user_access(ada.user_id))[0] == ["admin", "analyst"]
    [listed] = (await store.list_users())[0]
    assert listed["roles"] == ["admin"] and listed["group_roles"] == ["analyst"], "the console sees which is which"

    # The group is gone at the next sign-in: its role goes, the operator's stays.
    await sign_in(store, "microsoft", "object-ada", "ada@example.com", group_roles=(), group_roles_max_age=day)
    assert (await store.get_user_access(ada.user_id))[0] == ["admin"]
    assert (await store.get_account(ada.user_id))["roles"] == ["admin"]


async def test_derived_roles_lapse_without_a_refresh(db, store):
    ada = await sign_in(
        store,
        "microsoft",
        "object-ada",
        "ada@example.com",
        group_roles=("analyst",),
        group_roles_max_age=timedelta(hours=1),
    )
    with db.write_sync() as view:
        row = view.get(USERS, (ada.user_id,))
        row["group_roles"]["microsoft"]["expires_at"] = now_utc() - timedelta(seconds=1)
        view.put(USERS, (ada.user_id,), row)

    assert (await store.get_user_access(ada.user_id))[0] == []


async def test_a_provider_without_a_mapping_leaves_another_providers_derived_roles_alone(store):
    ada = await sign_in(
        store,
        "microsoft",
        "object-ada",
        "ada@example.com",
        group_roles=("analyst",),
        group_roles_max_age=timedelta(hours=1),
    )
    await store.link_identity(ada.user_id, provider="google", subject="g-ada")

    await sign_in(store, "google", "g-ada", "ada@example.com")

    assert (await store.get_user_access(ada.user_id))[0] == ["analyst"]


def test_a_group_mapping_is_checked_where_it_is_declared(monkeypatch):
    with pytest.raises(TypeError):
        GroupRoleMapping({"Readers": "analyst"})
    with pytest.raises(ValueError):
        GroupRoleMapping({"Readers": ["analyst"]}, on_unknown="keep")

    monkeypatch.setenv("AUTH_ROLES", "analyst")
    typo = GroupRoleMapping({"Readers": ["analsyt"]})
    with pytest.raises(ValueError, match="analsyt"):
        auth([entra_id_provider(tenant_id=TENANT_ID, group_roles=typo)])
    auth([entra_id_provider(tenant_id=TENANT_ID, group_roles=GroupRoleMapping({"Readers": ["analyst"]}))])


# --- Microsoft Entra ID ------------------------------------------------------------------------------------


def entra_claims(**overrides):
    claims = {
        "iss": ENTRA_ISSUER,
        "sub": "pairwise-ada",
        "oid": "object-ada",
        "tid": TENANT_ID,
        "email": "ada@corp.example",
        "name": "Ada",
        "roles": ["Analysts"],
    }
    claims.update(overrides)
    return {key: value for key, value in claims.items() if value is not None}


def test_the_entra_factory_names_the_person_by_object_id_and_verifies_listed_domains():
    factory = entra_user_factory("microsoft", tenant_id=TENANT_ID, verified_domains=["corp.example"])

    user = factory(entra_claims())
    assert user.subject == "object-ada", "oid, stable across app registrations — not the pairwise sub"
    assert user.metadata["verified_email"] is True
    assert user.groups == ["Analysts"] and user.metadata["groups_known"] is True

    assert factory(entra_claims(email="ada@elsewhere.example")).metadata["verified_email"] is False
    assert factory(entra_claims(email="ada@elsewhere.example", xms_edov=True)).metadata["verified_email"] is True
    assert factory(entra_claims(roles=None)).groups == [], "no app role assigned is a known empty answer"
    assert factory(entra_claims(acct=1)).metadata["verified_email"] is False, "a guest's address is not the tenant's"
    assert factory(entra_claims(acct=0)).metadata["verified_email"] is True


def test_the_entra_factory_refuses_another_tenant_and_reads_a_groups_overage_as_unknown():
    factory = entra_user_factory("microsoft", tenant_id=TENANT_ID, group_claim="groups")
    with pytest.raises(SignInRefused):
        factory(entra_claims(tid=OTHER_TENANT_ID))
    with pytest.raises(SignInRefused):
        factory(entra_claims(tid=None, iss=f"https://login.microsoftonline.com/{OTHER_TENANT_ID}/v2.0"))
    with pytest.raises(SignInRefused):
        factory(entra_claims(tid=None, iss=None))
    with pytest.raises(ValueError, match="email"):
        factory(entra_claims(email=None))

    overage = factory(entra_claims(groups=None, _claim_names={"groups": "src1"}))
    assert overage.metadata["groups_known"] is False
    listed = factory(entra_claims(groups=["group-id-1"]))
    assert listed.groups == ["group-id-1"] and listed.metadata["groups_known"] is True


@pytest.mark.parametrize("acct", [1, "1", " 1 "])
@pytest.mark.parametrize("verification", [{"email_verified": True}, {"xms_edov": True}])
def test_guest_verification_cannot_be_overridden_by_other_claims(acct, verification):
    factory = entra_user_factory("microsoft", tenant_id=TENANT_ID, verified_domains=["corp.example"])
    assert factory(entra_claims(acct=acct, **verification)).metadata["verified_email"] is False


@pytest.mark.parametrize("tenant_id", ["common", "organizations", "consumers", "corp.example", ""])
def test_an_entra_provider_serves_exactly_one_tenant(tenant_id):
    with pytest.raises(ValueError):
        entra_id_provider(tenant_id=tenant_id)


async def test_an_entra_sign_in_maps_app_roles_and_clears_them_when_unknown(db, store):
    mapping = GroupRoleMapping({"Analysts": ["analyst"]})
    provider = entra_id_provider(
        tenant_id=TENANT_ID, group_claim="groups", group_roles=mapping, verified_domains=["corp.example"]
    )

    outcome = await provider.sign_in_with_claims(db, entra_claims(groups=["Analysts"]))
    assert isinstance(outcome, SignInCompleted)
    assert (await store.get_user_access(outcome.user.user_id))[0] == ["analyst"]
    [identity] = await store.identities_of(outcome.user.user_id)
    assert (identity["subject"], identity["issuer"]) == ("object-ada", ENTRA_ISSUER)

    # The next token carries an overage pointer instead of the list: unknown, so nothing derived.
    again = await provider.sign_in_with_claims(db, entra_claims(groups=None, _claim_names={"groups": "src1"}))
    assert isinstance(again, SignInCompleted) and again.user.user_id == outcome.user.user_id
    assert (await store.get_user_access(outcome.user.user_id))[0] == []


async def test_an_entra_sign_in_that_refuses_unknown_groups_writes_nothing(db, store):
    mapping = GroupRoleMapping({"Analysts": ["analyst"]}, on_unknown="refuse")
    provider = entra_id_provider(
        tenant_id=TENANT_ID, group_claim="groups", group_roles=mapping, verified_domains=["corp.example"]
    )

    outcome = await provider.sign_in_with_claims(db, entra_claims(groups=None, _claim_names={"groups": "src1"}))

    assert isinstance(outcome, SignInFailed) and outcome.status_code == 403  # noqa: PLR2004
    assert (await store.list_users())[0] == []


async def test_an_m365_account_is_not_merged_with_a_same_address_identity_from_another_issuer(db, store):
    """The app account of someone who signs in with Microsoft 365 stays theirs alone: another issuer
    asserting the same address — a separate integration's user pool, say — reaches no part of it."""
    provider = entra_id_provider(tenant_id=TENANT_ID, verified_domains=["corp.example"])
    outcome = await provider.sign_in_with_claims(db, entra_claims())
    assert isinstance(outcome, SignInCompleted)

    with pytest.raises(AccountLinkRequired):
        await sign_in(store, "cognito", "pool-subject-ada", "ada@corp.example", issuer="https://pool.example")
    assert [i["provider"] for i in await store.identities_of(outcome.user.user_id)] == ["microsoft"]


# --- the launcher's login hook ------------------------------------------------------------------------------


@pytest.fixture
def _clean_env(monkeypatch, tenant):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("AUTH_ROLES", "analyst")
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    for var in SIGN_IN_ENV:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("LOCAL_PASSWORD_AUTH", raising=False)


def _client(db_conn, providers):
    app = build_fastapi_app(
        adapters={}, db=db_conn, extensions={"auth": auth(providers), "web": WebChannel().extension()}
    )
    return TestClient(app)


def _login(provider: str, subject: str, email: str, **extra) -> dict:
    return {"version": 1, "provider": provider, "subject": subject, "email": email, "email_verified": True, **extra}


def test_the_hook_hands_forwarded_claims_and_the_issuer_to_the_factory(_clean_env, db_conn, launcher, tenant):
    mapping = GroupRoleMapping({"Analysts": ["analyst"]})
    provider = entra_id_provider(tenant_id=TENANT_ID, group_roles=mapping)
    email, subject = f"hook-{tenant}@corp.example", f"object-hook-{tenant}"
    with _client(db_conn, [provider]) as client:
        login = _login(
            "microsoft",
            subject,
            email,
            issuer=ENTRA_ISSUER,
            # A forwarded claim never overrides the launcher's own verdict on who this is.
            forwarded_claims={"tid": TENANT_ID, "roles": ["Analysts"], "sub": "forged", "email": "x@example.com"},
        )
        response = client.post(HOOK_PATH, json=login, headers=launcher.headers(HOOK_SCOPE))
        assert response.status_code == 200, response.text
        user_id = response.json()["user_id"]
        assert response.json()["email"] == email

        store = AuthSessionStore(db_conn)
        identities = client.portal.call(store.identities_of, user_id)
        assert [(i["subject"], i["issuer"]) for i in identities] == [(subject, ENTRA_ISSUER)]
        assert client.portal.call(store.get_user_access, user_id)[0] == ["analyst"]

        foreign = {**login, "forwarded_claims": {"tid": OTHER_TENANT_ID}}
        assert client.post(HOOK_PATH, json=foreign, headers=launcher.headers(HOOK_SCOPE)).status_code == 403  # noqa: PLR2004


def test_the_hook_answers_a_second_identity_at_an_address_in_use_with_a_conflict(_clean_env, db_conn, launcher, tenant):
    providers = [
        entra_id_provider(tenant_id=TENANT_ID, name="microsoft"),
        entra_id_provider(tenant_id=OTHER_TENANT_ID, name="partner"),
    ]
    with _client(db_conn, providers) as client:
        email = f"conflict-{tenant}@corp.example"
        first = _login("microsoft", f"object-c1-{tenant}", email, forwarded_claims={"tid": TENANT_ID})
        assert client.post(HOOK_PATH, json=first, headers=launcher.headers(HOOK_SCOPE)).status_code == 200  # noqa: PLR2004
        second = _login("partner", f"object-c2-{tenant}", email, forwarded_claims={"tid": OTHER_TENANT_ID})
        refused = client.post(HOOK_PATH, json=second, headers=launcher.headers(HOOK_SCOPE))
        assert refused.status_code == 409, refused.text  # noqa: PLR2004


def test_the_hook_refuses_a_guest_even_when_the_launcher_says_verified(_clean_env, db_conn, launcher, tenant):
    provider = entra_id_provider(tenant_id=TENANT_ID, verified_domains=["corp.example"])
    with _client(db_conn, [provider]) as client:
        login = _login(
            "microsoft",
            f"guest-{tenant}",
            f"guest-{tenant}@corp.example",
            issuer=ENTRA_ISSUER,
            forwarded_claims={"tid": TENANT_ID, "acct": 1},
        )
        response = client.post(HOOK_PATH, json=login, headers=launcher.headers(HOOK_SCOPE))
        assert response.status_code == 403, response.text  # noqa: PLR2004


# --- the operator's routes -----------------------------------------------------------------------------------


def test_an_operator_lists_links_grants_and_unlinks_through_the_admin_routes(_clean_env, db_conn, launcher, tenant):
    with _client(db_conn, [entra_id_provider(tenant_id=TENANT_ID)]) as client:
        admin = launcher.headers(SCOPE_ADMIN)
        login = _login(
            "microsoft", f"object-route-{tenant}", f"route-{tenant}@corp.example", forwarded_claims={"tid": TENANT_ID}
        )
        user_id = client.post(HOOK_PATH, json=login, headers=launcher.headers(HOOK_SCOPE)).json()["user_id"]
        base = f"/api/auth/admin/users/{user_id}"

        linked = client.post(
            f"{base}/identities", json={"provider": "slack", "subject": f"T1:U-{tenant}"}, headers=admin
        )
        assert linked.status_code == 201 and linked.json()["method"] == "admin"  # noqa: PLR2004
        granted = client.post(
            f"{base}/link-grants", json={"provider": "google", "address": f"route-{tenant}@example.com"}, headers=admin
        )
        assert granted.status_code == 201  # noqa: PLR2004

        listed = client.get(f"{base}/identities", headers=admin).json()
        assert sorted(i["provider"] for i in listed["identities"]) == ["microsoft", "slack"]
        assert [g["address"] for g in listed["link_grants"]] == [f"route-{tenant}@example.com"]

        assert (
            client.post(
                f"{base}/identities/unlink", json={"provider": "slack", "subject": f"T1:U-{tenant}"}, headers=admin
            ).status_code
            == 200
        )  # noqa: PLR2004
        assert (
            client.post(
                f"{base}/link-grants/withdraw",
                json={"provider": "google", "address": f"route-{tenant}@example.com"},
                headers=admin,
            ).status_code
            == 200
        )  # noqa: PLR2004
        assert client.get(f"{base}/identities", headers=admin).json()["link_grants"] == []

        assert client.get("/api/auth/admin/users/acct_missing/identities", headers=admin).status_code == 404  # noqa: PLR2004
        assert client.get(f"{base}/identities").status_code in (401, 403), "launcher-only"


# Self-service consent is tied to an existing session; matching addresses are never authority.
@pytest.mark.parametrize("refusal", [None, "revoked", "disabled", "unverified", "guest", "foreign_owner", "unsigned"])
def test_self_service_link_requires_both_live_session_and_admitted_new_identity(
    _clean_env,
    db_conn,
    launcher,
    tenant,
    refusal,
):
    providers = [
        entra_id_provider(tenant_id=TENANT_ID, name="microsoft"),
        entra_id_provider(tenant_id=OTHER_TENANT_ID, name="partner"),
    ]
    with _client(db_conn, providers) as client:
        first = _login(
            "microsoft",
            f"original-{tenant}",
            f"original-{tenant}@corp.example",
            issuer=ENTRA_ISSUER,
            forwarded_claims={"tid": TENANT_ID},
        )
        profile = client.post(HOOK_PATH, json=first, headers=launcher.headers(HOOK_SCOPE)).json()
        new = _login(
            "partner",
            f"second-{tenant}",
            f"second-{tenant}@corp.example",
            issuer=f"https://login.microsoftonline.com/{OTHER_TENANT_ID}/v2.0",
            forwarded_claims={"tid": OTHER_TENANT_ID},
        )
        store = AuthSessionStore(db_conn)
        if refusal == "foreign_owner":
            assert client.post(HOOK_PATH, json=new, headers=launcher.headers(HOOK_SCOPE)).status_code == 200
        if refusal == "revoked":
            client.portal.call(store.delete_session, profile["session_id"])
        if refusal == "disabled":
            with db_conn.write_sync("auth") as txn:
                row = txn.get(USERS, (profile["user_id"],))
                txn.put(USERS, (profile["user_id"],), {**row, "disabled": True})
        if refusal == "unverified":
            new["email_verified"] = False
        if refusal == "guest":
            new["forwarded_claims"]["acct"] = 1
        headers = {} if refusal == "unsigned" else launcher.headers(HOOK_SCOPE)
        result = client.post(
            "/api/launcher/auth/link", json={**new, "session_id": profile["session_id"]}, headers=headers
        )
        identities = client.portal.call(store.identities_of, profile["user_id"])
        if refusal:
            assert 400 <= result.status_code < 500, result.text
            assert len(identities) == 1
        else:
            assert result.status_code == 200, result.text
            assert {(i["provider"], i["subject"]) for i in identities} == {
                (first["provider"], first["subject"]),
                (new["provider"], new["subject"]),
            }
            again = client.post(HOOK_PATH, json=new, headers=launcher.headers(HOOK_SCOPE))
            assert again.json()["user_id"] == profile["user_id"]
            assert client.portal.call(store.get_session, profile["session_id"]) is not None


async def test_a_self_service_link_cannot_change_a_pinned_issuer(db, store):
    account = await sign_in(store, "google", "original", "ada@example.com", issuer="https://accounts.google.com")
    session = session_for("self-link", account.user_id, "google", "original")
    await store.create_session(session)
    with pytest.raises(IdentityLinkRefused):
        await store.link_from_session(
            "self-link",
            provider="google",
            subject="original",
            issuer="https://attacker.example",
            email="ada@example.com",
        )
    assert (await store.identities_of(account.user_id))[0]["issuer"] == "https://accounts.google.com"


async def test_console_identity_controls_resolve_a_recorded_application_key_and_never_an_address(db, store):
    account = await sign_in(store, "google", "subject", "ada@example.com")
    await store.bind_application_account(account.user_id, "google_subject")
    assert await store.resolve_account_key("google_subject") == account.user_id
    assert await store.resolve_account_key(account.user_id) == account.user_id
    with pytest.raises(LinkTargetMissing):
        await store.resolve_account_key("ada@example.com")
    with pytest.raises(IdentityLinkRefused):
        await store.bind_application_account(account.user_id, "google_other")
    other = await sign_in(store, "google", "other", "other@example.com")
    with pytest.raises(IdentityLinkRefused):
        await store.bind_application_account(other.user_id, "google_subject")


@pytest.mark.parametrize("declared_provider", [False, True])
def test_subject_claim_migrates_the_application_account_before_login(
    _clean_env: None, db_conn: Database, launcher: Launcher, tenant: str, declared_provider: bool
) -> None:
    providers = [entra_id_provider(tenant_id=TENANT_ID)] if declared_provider else None
    store = AuthSessionStore(db_conn)
    original = _login(
        "microsoft",
        f"pairwise-{tenant}",
        f"migration-{tenant}@corp.example",
        issuer=ENTRA_ISSUER,
        forwarded_claims={"tid": TENANT_ID},
    )
    migrated = {
        **original,
        "subject": f"object-{tenant}",
        "previous_subject": original["subject"],
        "forwarded_claims": {"tid": TENANT_ID, "oid": f"object-{tenant}"},
    }
    with _client(db_conn, providers) as client:
        before = client.post(HOOK_PATH, json=original, headers=launcher.headers(HOOK_SCOPE))
        assert before.status_code == 200, before.text
        first = before.json()
        for _ in range(2):
            response = client.post(HOOK_PATH, json=migrated, headers=launcher.headers(HOOK_SCOPE))
            assert response.status_code == 200, response.text
            assert response.json()["user_id"] == first["user_id"]
            assert response.json()["account_id"] == first["account_id"]
        identities = client.portal.call(store.identities_of, first["user_id"])
        assert [(i["subject"], i["issuer"]) for i in identities] == [(migrated["subject"], ENTRA_ISSUER)]
        assert client.portal.call(store.get_session, first["session_id"]) is None
        assert client.portal.call(store.get_account, first["user_id"])["application_account_id"] == first["account_id"]
        assert client.post(HOOK_PATH, json=original, headers=launcher.headers(HOOK_SCOPE)).status_code == 409


def test_forwarded_claims_cannot_authorize_subject_migration(
    _clean_env: None, db_conn: Database, launcher: Launcher, tenant: str
) -> None:
    original = _login("microsoft", f"original-{tenant}", f"forwarded-{tenant}@corp.example", issuer=ENTRA_ISSUER)
    with _client(db_conn, None) as client:
        assert client.post(HOOK_PATH, json=original, headers=launcher.headers(HOOK_SCOPE)).status_code == 200
        forged = {
            **original,
            "subject": f"other-{tenant}",
            "forwarded_claims": {"previous_subject": original["subject"]},
        }
        assert client.post(HOOK_PATH, json=forged, headers=launcher.headers(HOOK_SCOPE)).status_code == 409


@pytest.mark.parametrize("conflict", ["issuer", "missing_issuer", "account"])
async def test_subject_migration_refuses_conflicts_without_changing_identities(
    db: Database, store: AuthSessionStore, conflict: str
) -> None:
    await sign_in(store, "microsoft", "old", "ada@example.com", issuer=ENTRA_ISSUER)
    if conflict == "account":
        await sign_in(store, "microsoft", "new", "bo@example.com", issuer=ENTRA_ISSUER)
    issuer = None if conflict == "missing_issuer" else "https://other.example" if conflict == "issuer" else ENTRA_ISSUER
    before = read(db, lambda view: dict(view.prefix(IDENTITIES)))
    with pytest.raises(IdentityLinkRefused):
        await store.rekey_identity(provider="microsoft", previous_subject="old", subject="new", issuer=issuer)
    assert read(db, lambda view: dict(view.prefix(IDENTITIES))) == before
