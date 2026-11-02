"""[ADR 0222] Ragbits's record of an account has the last word; [ADR 0223] an account says what kind it
is and how it came to exist.

Pinned here: a recorded account is held to its row on every path, and an account with no row keeps
exactly what its identity contributor gave it. Provisioning never overwrites an operator's decision. A
disabled or expired row refuses on the next request. A deny still wins, tenants stay apart, and
provenance is recorded at creation, never inferred and never rewritten.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
import rb2.permissions
from fastapi.testclient import TestClient
from rb2.auth.identity import LinkedIdentityDirectory
from rb2.auth.session_store import AuthSessionStore
from rb2.auth.tables import USERS
from rb2.core.extension import Extension, discover_extensions
from rb2.core.identity import ORIGIN_AUTOMATIC, ORIGIN_MANUAL, ORIGIN_UNKNOWN, Rejected, Resolved
from rb2.core.principal import SERVICE_ACCOUNT
from rb2.core.runtime import _origin_argument
from rb2.core.scopes import AccountAuthority, apply_account_authority
from rb2.permissions import PermissionEvaluator, PermissionsError
from rb2.permissions.evaluate import DeclaredScopeSource, explain_in
from rb2.permissions.store import Declarations, PermissionStore
from rb2.serve.app import build_fastapi_app
from rb2.serve.identity import Absent, IdentityContribution, Principal
from rb2.web import WebChannel

DECLARED = Declarations.build(
    scopes=[("reports:read", "Read"), ("tools:core", "Tools")],
    roles={"member": ["reports:read"], "staff": ["tools:core"]},
)


def _person(tenant: str, user_id: str = "ada", roles: list[str] | None = None, **kw) -> Principal:
    return Principal(user_id=user_id, tenant_key=tenant, roles=roles or [], **kw)


def _future(hours: int = 1) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


class _Hooks:
    declared = DECLARED


async def test_an_account_with_no_row_keeps_its_contributors_roles(db, tenant):
    held = await PermissionEvaluator(db, DECLARED).scopes_for(_person(tenant, roles=["member"]))
    assert held == {"reports:read"}


async def test_a_row_replaces_the_roles_the_principal_arrived_with(db, tenant):
    evaluator = PermissionEvaluator(db, DECLARED)
    await evaluator.provision_account(tenant, "ada", ["staff"], "application")
    assert await evaluator.scopes_for(_person(tenant, roles=["member"])) == {"tools:core"}


async def test_provisioning_is_create_only_and_never_overwrites_an_operator(db, tenant):
    evaluator = PermissionEvaluator(db, DECLARED)
    first = await evaluator.provision_account(tenant, "ada", ["member"], "application")
    assert first.provisioned and first.roles == ("member",) and first.source == "application"
    await evaluator.store.aset_account_access(tenant, "ada", roles=["staff"], by="root@example.com")
    again = await evaluator.provision_account(tenant, "ada", ["member"], "application")
    assert again.roles == ("staff",) and again.source == "console"


async def test_provisioning_refuses_a_malformed_role_and_the_console_source(db, tenant):
    evaluator = PermissionEvaluator(db, DECLARED)
    with pytest.raises(PermissionsError):
        await evaluator.provision_account(tenant, "ada", [" spaced "], "application")
    with pytest.raises(PermissionsError):
        await evaluator.provision_account(tenant, "ada", ["member"], "console")
    assert not (await evaluator.account_access(tenant, "ada")).provisioned


@pytest.mark.parametrize("field", ["disabled", "expired"])
async def test_a_disabled_or_expired_row_holds_nothing_on_the_very_next_read(db, tenant, field):
    evaluator = PermissionEvaluator(db, DECLARED)
    await evaluator.store.aset_user_scopes(tenant, "ada", grants=["reports:read"], denies=[])
    await evaluator.provision_account(tenant, "ada", ["staff"], "application")
    assert await evaluator.scopes_for(_person(tenant)) == {"reports:read", "tools:core"}

    change = {"disabled": True} if field == "disabled" else {"expires_at": "2000-01-01T00:00:00+00:00"}
    await evaluator.store.aset_account_access(tenant, "ada", **change)
    assert await evaluator.scopes_for(_person(tenant)) == frozenset()
    with db.read() as view:
        assert explain_in(view, DECLARED, _person(tenant)) == []


async def test_a_future_expiry_admits_until_it_passes_and_clearing_it_restores(db, tenant):
    evaluator = PermissionEvaluator(db, DECLARED)
    store = evaluator.store
    await store.aset_account_access(tenant, "ada", roles=["member"], expires_at=_future())
    assert await evaluator.scopes_for(_person(tenant)) == {"reports:read"}
    await store.aset_account_access(tenant, "ada", expires_at="2000-01-01T00:00:00+00:00")
    assert await evaluator.scopes_for(_person(tenant)) == frozenset()
    await store.aset_account_access(tenant, "ada", expires_at=None)
    assert await evaluator.scopes_for(_person(tenant)) == {"reports:read"}


async def test_an_unreadable_expiry_cannot_be_written(db, tenant):
    with pytest.raises(PermissionsError):
        await PermissionStore(db, DECLARED).aset_account_access(tenant, "ada", expires_at="next friday")


async def test_a_deny_wins_over_the_recorded_roles(db, tenant):
    evaluator = PermissionEvaluator(db, DECLARED)
    await evaluator.store.aset_account_access(tenant, "ada", roles=["member"])
    await evaluator.store.aset_user_scopes(tenant, "ada", grants=[], denies=["reports:read"])
    assert await evaluator.scopes_for(_person(tenant)) == frozenset()


async def test_a_row_reaches_only_its_tenant(db, tenant):
    evaluator = PermissionEvaluator(db, DECLARED)
    other = f"{tenant}-other"
    await evaluator.store.aset_account_access(tenant, "ada", disabled=True)
    assert await evaluator.scopes_for(_person(other, roles=["member"])) == {"reports:read"}
    assert not (await evaluator.account_access(other, "ada")).provisioned


async def test_the_first_write_starts_from_what_the_account_holds(db, tenant):
    """Disabling someone is not also stripping their roles: enabling them gives them back."""
    store = PermissionStore(db, DECLARED)
    written = await store.aset_account_access(tenant, "ada", disabled=True, fallback_roles=["member"])
    assert written.roles == ("member",) and written.disabled
    assert (await store.aset_account_access(tenant, "ada", disabled=False)).roles == ("member",)


async def test_the_console_may_keep_a_retired_role_but_not_invent_one(db, tenant):
    store = PermissionStore(db, DECLARED)
    await store.aset_account_access(tenant, "ada", roles=["member"], fallback_roles=["retired"])
    with pytest.raises(PermissionsError):
        await store.aset_account_access(tenant, "ada", roles=["nobody-declared-this"])
    kept = await store.aset_account_access(tenant, "bob", roles=["retired", "member"], fallback_roles=["retired"])
    assert kept.roles == ("member", "retired")


# --- the last word on every identity walk ---------------------------------------------------------


async def test_authority_replaces_roles_and_the_copies_of_them_in_groups(db, tenant):
    source = DeclaredScopeSource(_Hooks())
    assert isinstance(source, AccountAuthority)
    await PermissionStore(db, DECLARED).aset_account_access(tenant, "ada", roles=["staff"])
    arrived = _person(tenant, roles=["member"], groups=["idp-group", "member"])
    outcome = await apply_account_authority(source, Resolved(arrived), db)
    assert isinstance(outcome, Resolved)
    assert outcome.principal.roles == ["staff"]
    assert outcome.principal.groups == ["idp-group", "staff"]


async def test_authority_refuses_a_disabled_account_and_leaves_others_alone(db, tenant):
    source = DeclaredScopeSource(_Hooks())
    await PermissionStore(db, DECLARED).aset_account_access(tenant, "ada", disabled=True)
    refused = await apply_account_authority(source, Resolved(_person(tenant)), db)
    assert isinstance(refused, Rejected) and refused.status_code == 403
    untouched = Resolved(_person(tenant, "bob", roles=["member"]))
    assert await apply_account_authority(source, untouched, db) is untouched
    assert await apply_account_authority(None, Resolved(_person(tenant)), db) is not None


async def test_a_failed_read_refuses_rather_than_trusting_the_contributor(db, tenant):
    class Broken:
        async def account_access(self, tenant_key, user_id, db):
            raise RuntimeError("store down")

        async def provision_account(self, tenant_key, user_id, roles, source, db):
            raise AssertionError

    outcome = await apply_account_authority(Broken(), Resolved(_person(tenant, roles=["member"])), db)
    assert isinstance(outcome, Rejected) and outcome.status_code == 503


async def test_a_service_account_stays_its_contributors(db, tenant):
    source = DeclaredScopeSource(_Hooks())
    await PermissionStore(db, DECLARED).aset_account_access(tenant, "svc", disabled=True)
    principal = Principal(user_id="svc", tenant_key=tenant, roles=["member"], kind=SERVICE_ACCOUNT)
    outcome = Resolved(principal)
    assert await apply_account_authority(source, outcome, db) is outcome
    assert await PermissionEvaluator(db, DECLARED).scopes_for(principal) == {"reports:read"}


async def test_a_linked_message_is_held_to_the_record_on_the_next_one(db, tenant):
    """A channel with no request and no launcher in its path: the person's Slack message reads the
    same row the console wrote, with no session to invalidate (ADR 0222)."""
    store = AuthSessionStore(db)
    person = await store.upsert_user(
        email=f"ada@{tenant}.example.com",
        name="Ada",
        provider="google",
        subject=f"{tenant}-s2",
        email_verified=True,
        tenant_key=tenant,
    )
    await store.update_user_access(person.user_id, roles=["member"], disabled=False)
    directory = LinkedIdentityDirectory(db)
    await db.awrite(
        lambda txn: AuthSessionStore._link_identity_in(txn, "slack", f"{tenant}:U1", person.user_id), "auth"
    )
    source = DeclaredScopeSource(_Hooks())
    resolve = lambda: directory.principal_for("slack", f"{tenant}:U1")  # noqa: E731

    outcome = await apply_account_authority(source, await resolve(), db)
    assert isinstance(outcome, Resolved) and outcome.principal.roles == ["member"]

    records = PermissionStore(db, DECLARED)
    await records.aset_account_access(tenant, person.user_id, roles=["staff"])
    outcome = await apply_account_authority(source, await resolve(), db)
    assert isinstance(outcome, Resolved) and outcome.principal.roles == ["staff"]
    assert await PermissionEvaluator(db, DECLARED).scopes_for(outcome.principal) == {"tools:core"}

    await records.aset_account_access(tenant, person.user_id, disabled=True)
    refused = await apply_account_authority(source, await resolve(), db)
    assert isinstance(refused, Rejected) and refused.status_code == 403


# --- provenance (ADR 0223) --------------------------------------------------------------------------


async def test_automatic_creation_is_recorded_and_idempotent(db, tenant):
    directory = LinkedIdentityDirectory(db)
    kwargs = dict(
        provider="slack-location",
        subject=f"{tenant}:C1",
        tenant_key=tenant,
        service_account="support",
        roles=["member"],
        creation_key="k1",
        origin_source="slack-location-auto-create",
    )
    made = await directory.create_location_if_absent(**kwargs)
    assert made.created and made.account_created
    assert made.account.origin == ORIGIN_AUTOMATIC
    assert made.account.origin_source == "slack-location-auto-create"
    assert made.account.created_at

    retried = await directory.create_location_if_absent(**kwargs)
    assert retried.created and not retried.account_created
    assert retried.account.user_id == made.account.user_id
    assert len(await directory.service_accounts(tenant)) == 1


async def test_a_manual_account_stays_manual_when_automation_reuses_it(db, tenant):
    directory = LinkedIdentityDirectory(db)
    manual = await directory.provision_location(
        provider="slack-location",
        subject=f"{tenant}:C1",
        tenant_key=tenant,
        service_account="support",
        roles=[],
        origin_source="slack-location-console",
    )
    assert manual.origin == ORIGIN_MANUAL
    reused = await directory.create_location_if_absent(
        provider="slack-location",
        subject=f"{tenant}:C2",
        tenant_key=tenant,
        service_account="support",
        roles=["member"],
        creation_key="k2",
        origin_source="slack-location-auto-create",
    )
    assert reused.created and not reused.account_created
    assert reused.account.origin == ORIGIN_MANUAL
    assert reused.account.origin_source == "slack-location-console"


async def test_an_automatic_account_stays_automatic_when_an_operator_reuses_it(db, tenant):
    directory = LinkedIdentityDirectory(db)
    await directory.create_location_if_absent(
        provider="slack-location",
        subject=f"{tenant}:C1",
        tenant_key=tenant,
        service_account="support",
        roles=[],
        creation_key="k1",
    )
    reused = await directory.provision_location(
        provider="slack-location", subject=f"{tenant}:C2", tenant_key=tenant, service_account="support", roles=[]
    )
    assert reused.origin == ORIGIN_AUTOMATIC


async def test_a_legacy_row_reads_unknown_whatever_its_name_says(db, tenant):
    directory = LinkedIdentityDirectory(db)
    made = await directory.provision_location(
        provider="slack-location", subject=f"{tenant}:C1", tenant_key=tenant, service_account="slack-auto-bot", roles=[]
    )

    def strip(txn):
        row = dict(txn.get(USERS, (made.user_id,)))
        del row["origin"], row["origin_source"]
        txn.put(USERS, (made.user_id,), row)

    await db.awrite(strip, "auth")
    listed = (await directory.service_accounts(tenant))[0]
    assert listed.origin == ORIGIN_UNKNOWN and listed.origin_source is None


async def test_the_inventory_says_kind_from_the_row_and_keeps_tenants_apart(db, tenant):
    directory = LinkedIdentityDirectory(db)
    store = AuthSessionStore(db)
    # A person whose id and name read like a service account's are a person.
    person = await store.upsert_user(
        email=f"service-account@{tenant}.example.com",
        name="slack-auto",
        provider="google",
        subject=f"{tenant}-s1",
        email_verified=True,
        tenant_key=tenant,
    )
    pending = await store.create_pending_user(email=f"new@{tenant}.example.com", name="New", roles=["member"])
    await directory.provision_location(
        provider="slack-location", subject=f"{tenant}:C1", tenant_key=tenant, service_account="alice", roles=["member"]
    )
    await directory.provision_location(
        provider="slack-location",
        subject=f"{tenant}:C2",
        tenant_key=f"{tenant}-other",
        service_account="ghost",
        roles=[],
    )

    records = {record.name: record for record in await directory.accounts(tenant)}
    assert records["slack-auto"].kind == "person" and records["slack-auto"].origin is None
    assert records["slack-auto"].user_id == person.user_id and records["slack-auto"].email_verified
    assert records["alice"].kind == SERVICE_ACCOUNT and records["alice"].origin == ORIGIN_MANUAL
    assert records["alice"].email is None and records["alice"].roles == ("member",)
    assert records["New"].pending and records["New"].user_id == pending["user_id"]
    assert "ghost" not in records


# --- the console's relay ----------------------------------------------------------------------------


class _Refuser:
    async def resolve(self, request):
        return Absent()


@pytest.fixture
def console(db_conn, tenant, monkeypatch, launcher):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    extensions = {k: v for k, v in discover_extensions().items() if k in ("permissions", "web")}
    extensions["stub_identity"] = Extension(
        id="stub_identity",
        identity=lambda: IdentityContribution(providers=(_Refuser(),), linked_identities=LinkedIdentityDirectory),
    )
    app_stub = type("AppStub", (), {})()
    rb2.permissions.register(app_stub, scopes=[("reports:read", "Read")], roles={"member": ["reports:read"]})
    extensions["permissions"].configure(app_stub)
    app = build_fastapi_app(adapters={}, db=db_conn, extensions={"web": WebChannel().extension(), **extensions})
    with TestClient(app) as client:
        yield client, launcher


def _seed(client, tenant) -> tuple[str, str]:
    import asyncio

    db = client.app.state.db
    directory = LinkedIdentityDirectory(db)

    async def seed():
        person = await AuthSessionStore(db).upsert_user(
            email=f"ada@{tenant}.example.com",
            name="Ada",
            provider="google",
            subject=f"{tenant}-s1",
            email_verified=True,
            tenant_key=tenant,
        )
        await AuthSessionStore(db).update_user_access(person.user_id, roles=["member"], disabled=False)
        account = await directory.provision_location(
            provider="slack-location",
            subject=f"{tenant}:C1",
            tenant_key=tenant,
            service_account="support",
            roles=["member"],
        )
        return person.user_id, account.user_id

    return asyncio.run(seed())


def test_only_a_signed_launcher_token_reads_or_writes_accounts(console):
    client, launcher = console
    read, manage = launcher.headers("permissions-read"), launcher.headers("permissions-manage")
    for headers in ({}, launcher.headers("admin"), manage):
        assert client.get("/api/console/permissions/accounts", headers=headers).status_code in (401, 403)
    for headers in ({}, read):
        answer = client.put("/api/console/permissions/accounts", headers=headers, json={"user_id": "x"})
        assert answer.status_code in (401, 403)


def test_the_listing_joins_inventory_to_the_record(console, tenant):
    client, launcher = console
    person, service = _seed(client, tenant)
    read, manage = launcher.headers("permissions-read"), launcher.headers("permissions-manage")

    client.put(
        "/api/console/permissions/accounts", headers=manage, json={"user_id": person, "disabled": True, "by": "root"}
    ).raise_for_status()
    listing = client.get("/api/console/permissions/accounts", headers=read).json()
    rows = {row["user_id"]: row for row in listing["accounts"]}
    assert listing["inventory"] and "member" in listing["known_roles"]
    assert rows[person]["kind"] == "person" and rows[person]["disabled"] and rows[person]["provisioned"]
    assert rows[person]["roles"] == ["member"], "disabling keeps what the account held"
    assert rows[service]["kind"] == "service_account" and rows[service]["origin"] == ORIGIN_MANUAL


def test_a_person_the_contributor_keeps_no_row_for_is_listed_by_their_record(console, tenant):
    client, launcher = console
    read, manage = launcher.headers("permissions-read"), launcher.headers("permissions-manage")
    body = {"user_id": "ada@example.com", "roles": ["member"]}
    assert client.put("/api/console/permissions/accounts", headers=manage, json=body).status_code == 404
    answer = client.put("/api/console/permissions/accounts", headers=manage, json={**body, "linked": True})
    assert answer.status_code == 200

    rows = client.get("/api/console/permissions/accounts", headers=read).json()["accounts"]
    ada = next(row for row in rows if row["user_id"] == "ada@example.com")
    assert (ada["kind"], ada["roles"]) == ("person", ["member"])
    assert client.get(
        "/api/console/permissions/accounts/effective",
        params={"user_id": "ada@example.com", "linked": True},
        headers=read,
    ).json()["scopes"] == ["reports:read"]


def test_a_service_account_write_goes_to_its_contributor_and_leaves_no_row(console, tenant):
    client, launcher = console
    _, service = _seed(client, tenant)
    manage = launcher.headers("permissions-manage")
    answer = client.put(
        "/api/console/permissions/accounts", headers=manage, json={"user_id": service, "disabled": True}
    )
    assert answer.status_code == 200 and answer.json()["disabled"] and not answer.json()["provisioned"]
    invented = {"user_id": service, "roles": ["root"]}
    assert client.put("/api/console/permissions/accounts", headers=manage, json=invented).status_code == 422
    assert (
        client.put(
            "/api/console/permissions/accounts", headers=manage, json={"user_id": service, "expires_at": _future()}
        ).status_code
        == 422
    )

    async def read():
        db = client.app.state.db
        return await LinkedIdentityDirectory(db).service_accounts(tenant), await PermissionStore(
            db, DECLARED
        ).aaccount_access(tenant, service)

    import asyncio

    accounts, access = asyncio.run(read())
    assert accounts[0].disabled and not access.provisioned


def test_an_unknown_account_or_role_is_refused(console, tenant):
    client, launcher = console
    person, _ = _seed(client, tenant)
    manage = launcher.headers("permissions-manage")
    unknown = client.put("/api/console/permissions/accounts", headers=manage, json={"user_id": "nobody"})
    assert unknown.status_code == 404
    bad = client.put("/api/console/permissions/accounts", headers=manage, json={"user_id": person, "roles": ["root"]})
    assert bad.status_code == 422


def test_effective_answers_by_the_evaluators_rule(console, tenant):
    client, launcher = console
    person, _ = _seed(client, tenant)
    read, manage = launcher.headers("permissions-read"), launcher.headers("permissions-manage")
    url = "/api/console/permissions/accounts/effective"

    held = client.get(url, params={"user_id": person}, headers=read).json()
    assert held["scopes"] == ["reports:read"]
    assert held["explained"][0]["sources"] == ["role member"]

    client.put(
        "/api/console/permissions/users",
        headers=manage,
        json={"user_id": person, "grants": [], "denies": ["reports:read"]},
    ).raise_for_status()
    held = client.get(url, params={"user_id": person}, headers=read).json()
    assert held["scopes"] == [] and held["explained"][0]["denied"]
    assert client.get(url, params={"user_id": "nobody"}, headers=read).status_code == 404


def test_a_contributor_older_than_origin_keeps_working():
    class Old:
        async def provision_location(self, *, provider, subject, tenant_key, service_account, roles): ...

    assert _origin_argument(Old().provision_location, "slack-location-console") == {}
    assert _origin_argument(LinkedIdentityDirectory(None).provision_location, "x") == {"origin_source": "x"}
