"""[ADR 0103] The ``/api/permissions`` routes: the caller's standing, the catalog, the mappings and
the assignments — and above all what they *refuse*.

Identity is stubbed with a header provider (``x-test-user`` / ``x-test-roles``) so the tests can
sign in as an administrator, a plain user and a stranger from another tenant without a login flow.
"""

from __future__ import annotations

import asyncio

import pytest
import rb2.permissions
from fastapi import APIRouter, Depends
from fastapi.testclient import TestClient
from rb2.core.extension import Extension, discover_extensions
from rb2.permissions import ADMIN_SCOPE, Declarations, PermissionStore, require_scope
from rb2.serve.app import build_fastapi_app
from rb2.serve.identity import Absent, IdentityContribution, Principal, Resolved
from rb2.web import WebChannel

OTHER_TENANT_HEADER = "x-test-tenant"


class _HeaderProvider:
    def __init__(self, tenant: str) -> None:
        self.tenant = tenant

    async def resolve(self, request):
        user = request.headers.get("x-test-user")
        if not user:
            return Absent()
        roles = [r for r in request.headers.get("x-test-roles", "").split(",") if r]
        tenant = request.headers.get(OTHER_TENANT_HEADER, self.tenant)
        return Resolved(Principal(user_id=user, tenant_key=tenant, roles=roles))


def _gated_router() -> APIRouter:
    router = APIRouter()

    @router.get("/api/reports", dependencies=[Depends(require_scope("reports:read"))])
    async def reports() -> dict:
        return {"ok": True}

    return router


@pytest.fixture
def client(db_conn, tenant, monkeypatch):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)

    extensions = discover_extensions()
    extensions = {k: v for k, v in extensions.items() if k in ("permissions", "web")}
    extensions["stub_identity"] = Extension(
        id="stub_identity", identity=lambda: IdentityContribution(providers=(_HeaderProvider(tenant),))
    )
    # What `RagbitsApp.fastapi()` does at build time: hand the extension the app that registered.
    app_stub = type("AppStub", (), {})()
    rb2.permissions.register(
        app_stub,
        scopes=[("reports:read", "Read reports"), ("tools:hubspot", "HubSpot tools")],
        roles={"manager": ["reports:read"]},
        role_names=["reviewer"],
    )
    extensions["permissions"].configure(app_stub)

    app = build_fastapi_app(
        adapters={},
        db=db_conn,
        extensions={"web": WebChannel().extension(), **extensions},
        extra_routers=[(_gated_router(), "")],
    )
    with TestClient(app) as test_client:
        yield test_client


ADMIN = {"x-test-user": "root", "x-test-roles": "admin"}
MANAGER = {"x-test-user": "meg", "x-test-roles": "manager"}
PLAIN = {"x-test-user": "bob"}


def test_the_feature_is_announced_without_the_catalog(client):
    features = client.get("/api/config").json()["features"]
    assert features["permissions"] == {"enabled": True, "admin_scope": ADMIN_SCOPE, "workspace_entry": True}
    assert "permissions" in client.get("/api/config").json()["ui"]["plugins"]


def test_me_reports_roles_scopes_and_admin_standing(client):
    assert client.get("/api/permissions/me").status_code == 401
    assert client.get("/api/permissions/me", headers=ADMIN).json() == {
        "scopes": [ADMIN_SCOPE],
        "roles": ["admin"],
        "admin": True,
    }
    assert client.get("/api/permissions/me", headers=MANAGER).json() == {
        "scopes": ["reports:read"],
        "roles": ["manager"],
        "admin": False,
    }


def test_require_scope_gates_an_application_route(client):
    assert client.get("/api/reports").status_code == 401
    refused = client.get("/api/reports", headers=PLAIN)
    assert refused.status_code == 403
    assert "reports:read" in refused.json()["detail"]
    assert client.get("/api/reports", headers=MANAGER).json() == {"ok": True}


def test_the_admin_routes_require_the_admin_scope(client):
    for method, path, body in [
        ("GET", "/api/permissions/scopes", None),
        ("POST", "/api/permissions/scopes", {"id": "x:y"}),
        ("DELETE", "/api/permissions/scopes?scope_id=x:y", None),
        ("GET", "/api/permissions/roles", None),
        ("PUT", "/api/permissions/roles", {"role": "r", "scopes": []}),
        ("DELETE", "/api/permissions/roles?role=r", None),
        ("GET", "/api/permissions/users", None),
        ("PUT", "/api/permissions/users", {"user_id": "u"}),
    ]:
        assert client.request(method, path, json=body).status_code == 401, (method, path)
        assert client.request(method, path, json=body, headers=MANAGER).status_code == 403, (method, path)


def test_the_catalog_lists_declared_and_custom_scopes(client):
    listed = client.get("/api/permissions/scopes", headers=ADMIN).json()["scopes"]
    assert [s["id"] for s in listed] == [ADMIN_SCOPE, "reports:read", "tools:hubspot"]
    assert all(s["declared"] for s in listed)

    created = client.post("/api/permissions/scopes", json={"id": "custom:x", "description": "Mine"}, headers=ADMIN)
    assert created.status_code == 201
    assert created.json() == {"id": "custom:x", "description": "Mine", "declared": False}
    listed = client.get("/api/permissions/scopes", headers=ADMIN).json()["scopes"]
    assert {"id": "custom:x", "description": "Mine", "declared": False} in listed


def test_a_taken_or_malformed_scope_id_is_refused(client):
    assert client.post("/api/permissions/scopes", json={"id": "reports:read"}, headers=ADMIN).status_code == 409
    assert client.post("/api/permissions/scopes", json={"id": "Bad Id"}, headers=ADMIN).status_code == 422
    smuggled = client.post("/api/permissions/scopes", json={"id": "x:y", "tenant_id": "z"}, headers=ADMIN)
    assert smuggled.status_code == 422


def test_deleting_a_scope_cascades_and_declared_scopes_are_kept(client):
    client.post("/api/permissions/scopes", json={"id": "custom:x"}, headers=ADMIN)
    client.put("/api/permissions/roles", json={"role": "reviewer", "scopes": ["custom:x"]}, headers=ADMIN)
    client.put("/api/permissions/users", json={"user_id": "bob", "grants": ["custom:x"]}, headers=ADMIN)
    assert client.get("/api/permissions/me", headers=PLAIN).json()["scopes"] == ["custom:x"]

    assert client.delete("/api/permissions/scopes?scope_id=custom:x", headers=ADMIN).status_code == 204

    assert client.get("/api/permissions/me", headers=PLAIN).json()["scopes"] == []
    roles = {r["role"]: r for r in client.get("/api/permissions/roles", headers=ADMIN).json()["roles"]}
    assert roles["reviewer"]["scopes"] == []
    assert client.get("/api/permissions/users", headers=ADMIN).json()["users"] == []
    assert client.delete("/api/permissions/scopes?scope_id=custom:x", headers=ADMIN).status_code == 404
    assert client.delete("/api/permissions/scopes?scope_id=reports:read", headers=ADMIN).status_code == 409


def test_role_mappings_show_defaults_and_known_roles(client):
    payload = client.get("/api/permissions/roles", headers=ADMIN).json()
    assert payload["known_roles"] == ["admin", "manager", "reviewer"]
    roles = {r["role"]: r for r in payload["roles"]}
    assert roles["admin"] == {"role": "admin", "scopes": [ADMIN_SCOPE], "declared": True, "stored": False}
    assert roles["manager"] == {"role": "manager", "scopes": ["reports:read"], "declared": True, "stored": False}


def test_a_stored_mapping_replaces_the_default_and_applies_on_the_next_request(client):
    """No cache, no session to invalidate: the very next request sees the change."""
    assert client.get("/api/reports", headers=MANAGER).status_code == 200

    saved = client.put("/api/permissions/roles", json={"role": "manager", "scopes": ["tools:hubspot"]}, headers=ADMIN)
    assert saved.json() == {"role": "manager", "scopes": ["tools:hubspot"], "declared": True, "stored": True}
    assert client.get("/api/reports", headers=MANAGER).status_code == 403

    assert client.delete("/api/permissions/roles?role=manager", headers=ADMIN).status_code == 204
    assert client.get("/api/reports", headers=MANAGER).status_code == 200
    assert client.delete("/api/permissions/roles?role=manager", headers=ADMIN).status_code == 404


def test_a_mapping_naming_an_unknown_scope_is_refused(client):
    response = client.put("/api/permissions/roles", json={"role": "reviewer", "scopes": ["nope:x"]}, headers=ADMIN)
    assert response.status_code == 422
    assert "nope:x" in response.json()["detail"]


def test_a_console_edit_lands_on_the_next_request(client, tenant):
    """[ADR 0222] No session to invalidate: the row is read on the request after it was written."""
    db = client.app.state.db
    store = PermissionStore(db, Declarations.build())
    assert client.get("/api/reports", headers=MANAGER).status_code == 200

    asyncio.run(store.aset_account_access(tenant, "meg", roles=["reviewer"], fallback_roles=["reviewer"]))
    assert client.get("/api/reports", headers=MANAGER).status_code == 403
    assert client.get("/api/permissions/me", headers=MANAGER).json()["roles"] == ["reviewer"]

    asyncio.run(store.aset_account_access(tenant, "meg", disabled=True))
    assert client.get("/api/permissions/me", headers=MANAGER).status_code == 403
    assert client.get("/api/permissions/me", headers=PLAIN).status_code == 200


def test_user_assignments_round_trip_and_a_deny_wins(client):
    assert client.get("/api/permissions/users?user_id=meg", headers=ADMIN).json() == {
        "users": [{"user_id": "meg", "grants": [], "denies": []}]
    }
    saved = client.put(
        "/api/permissions/users",
        json={"user_id": "meg", "grants": ["tools:hubspot"], "denies": ["reports:read"]},
        headers=ADMIN,
    )
    assert saved.json() == {"user_id": "meg", "grants": ["tools:hubspot"], "denies": ["reports:read"]}
    assert client.get("/api/permissions/me", headers=MANAGER).json()["scopes"] == ["tools:hubspot"]
    assert client.get("/api/reports", headers=MANAGER).status_code == 403
    assert client.get("/api/permissions/users", headers=ADMIN).json()["users"] == [saved.json()]

    # both empty removes the assignment
    client.put("/api/permissions/users", json={"user_id": "meg"}, headers=ADMIN)
    assert client.get("/api/permissions/users", headers=ADMIN).json()["users"] == []
    assert client.get("/api/reports", headers=MANAGER).status_code == 200


def test_an_overlapping_assignment_is_refused(client):
    response = client.put(
        "/api/permissions/users",
        json={"user_id": "meg", "grants": ["reports:read"], "denies": ["reports:read"]},
        headers=ADMIN,
    )
    assert response.status_code == 422
    assert "both granted and denied" in response.json()["detail"]


def test_an_administrator_cannot_lock_themselves_out(client):
    stripped = client.put("/api/permissions/roles", json={"role": "admin", "scopes": []}, headers=ADMIN)
    assert stripped.status_code == 409
    denied = client.put("/api/permissions/users", json={"user_id": "root", "denies": [ADMIN_SCOPE]}, headers=ADMIN)
    assert denied.status_code == 409
    assert client.get("/api/permissions/me", headers=ADMIN).json()["admin"] is True


def test_a_directly_granted_administrator_reaches_the_panel(client):
    client.put("/api/permissions/users", json={"user_id": "bob", "grants": [ADMIN_SCOPE]}, headers=ADMIN)
    assert client.get("/api/permissions/scopes", headers=PLAIN).status_code == 200


def test_an_administrator_of_another_tenant_sees_nothing_of_this_one(client, tenant):
    client.post("/api/permissions/scopes", json={"id": "custom:x"}, headers=ADMIN)
    client.put("/api/permissions/users", json={"user_id": "bob", "grants": ["custom:x"]}, headers=ADMIN)

    stranger = {**ADMIN, OTHER_TENANT_HEADER: tenant + "-other"}
    assert "custom:x" not in [s["id"] for s in client.get("/api/permissions/scopes", headers=stranger).json()["scopes"]]
    assert client.get("/api/permissions/users", headers=stranger).json()["users"] == []
    assert client.delete("/api/permissions/scopes?scope_id=custom:x", headers=stranger).status_code == 404
    assert client.get("/api/permissions/me", headers=PLAIN).json()["scopes"] == ["custom:x"]  # untouched


def test_the_anonymous_dev_principal_holds_every_scope(db_conn, tenant, monkeypatch):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("RAGBITS_USER_ID", "dev")
    extensions = {k: v for k, v in discover_extensions().items() if k in ("permissions", "web")}
    app = build_fastapi_app(
        adapters={},
        db=db_conn,
        extensions={"web": WebChannel().extension(), **extensions},
        extra_routers=[(_gated_router(), "")],
    )
    with TestClient(app) as client:
        me = client.get("/api/permissions/me").json()
        assert me["admin"] is True
        assert client.get("/api/permissions/scopes").status_code == 200
        # `reports:read` was never registered on this app, so it is not in the catalog and not held.
        assert me["scopes"] == [ADMIN_SCOPE]
        assert client.get("/api/reports").status_code == 403


# --- the launcher console's face (ADR 0107) ------------------------------------------------------------

CONSOLE = "/api/console/permissions"


@pytest.fixture
def console(db_conn, tenant, monkeypatch, launcher):
    """The same app, reached the way the launcher console reaches it: with a signed launcher token
    and no principal at all. The application declares its tenants, the way the reference
    application declares the one key its identity provider signs everyone in under."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", "unused-default")
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    extensions = discover_extensions()
    extensions = {k: v for k, v in extensions.items() if k in ("permissions", "web")}
    extensions["stub_identity"] = Extension(
        id="stub_identity", identity=lambda: IdentityContribution(providers=(_HeaderProvider(tenant),))
    )
    app_stub = type("AppStub", (), {})()
    rb2.permissions.register(
        app_stub,
        scopes=[("reports:read", "Read reports")],
        roles={"manager": ["reports:read"]},
        tenants=[tenant, "other-tenant"],
    )
    extensions["permissions"].configure(app_stub)
    app = build_fastapi_app(adapters={}, db=db_conn, extensions={"web": WebChannel().extension(), **extensions})
    with TestClient(app) as test_client:
        yield test_client, launcher


def test_the_console_routes_admit_only_a_launcher_token_with_the_right_scope(console):
    client, launcher = console
    read = launcher.headers("permissions-read")
    manage = launcher.headers("permissions-manage")
    # No token, a session (the chat side's identity) or the wrong scope: all refused alike.
    for headers in ({}, ADMIN, launcher.headers("admin"), manage):
        assert client.get(f"{CONSOLE}/scopes", headers=headers).status_code == 401, headers
    assert client.get(f"{CONSOLE}/scopes", headers=read).status_code == 200
    # A read token cannot write, whichever route it aims at.
    for method, path, body in [
        ("PUT", f"{CONSOLE}/roles", {"role": "manager", "scopes": []}),
        ("DELETE", f"{CONSOLE}/roles?role=manager", None),
        ("PUT", f"{CONSOLE}/users", {"user_id": "bob", "grants": ["reports:read"]}),
    ]:
        assert client.request(method, path, json=body, headers=read).status_code == 401, (method, path)


def test_the_console_names_the_declared_tenants_and_administers_the_default(console, tenant):
    client, launcher = console
    read = launcher.headers("permissions-read")
    assert client.get(f"{CONSOLE}/tenants", headers=read).json() == {
        "tenants": [tenant, "other-tenant"],
        "default": tenant,
    }
    listed = client.get(f"{CONSOLE}/scopes", headers=read).json()["scopes"]
    assert [s["id"] for s in listed] == [ADMIN_SCOPE, "reports:read"]
    assert all(s["declared"] for s in listed)
    # A tenant nobody declared is refused rather than written to.
    assert client.get(f"{CONSOLE}/scopes?tenant=nobody", headers=read).status_code == 422


def test_a_console_write_applies_to_the_chat_side_on_the_next_request(console, tenant):
    client, launcher = console
    manage = launcher.headers("permissions-manage")
    read = launcher.headers("permissions-read")

    # A mapping saved from the console is what the signed-in manager holds afterwards …
    saved = client.put(f"{CONSOLE}/roles", json={"role": "manager", "scopes": []}, headers=manage)
    assert saved.status_code == 200 and saved.json()["stored"] is True
    assert client.get("/api/permissions/me", headers=MANAGER).json()["scopes"] == []
    # … and clearing it restores the declared default.
    assert client.delete(f"{CONSOLE}/roles?role=manager", headers=manage).status_code == 204
    assert client.get("/api/permissions/me", headers=MANAGER).json()["scopes"] == ["reports:read"]

    # A direct assignment saved from the console reaches the user the same way; a deny wins.
    body = {"user_id": "meg", "grants": [], "denies": ["reports:read"]}
    assert client.put(f"{CONSOLE}/users", json=body, headers=manage).status_code == 200
    assert client.get("/api/permissions/me", headers=MANAGER).json()["scopes"] == []
    listed = client.get(f"{CONSOLE}/users", headers=read).json()["users"]
    assert listed == [{"user_id": "meg", "grants": [], "denies": ["reports:read"]}]

    # The other declared tenant is untouched.
    other = client.get(f"{CONSOLE}/users?tenant=other-tenant", headers=read).json()["users"]
    assert other == []


def test_a_console_write_is_not_guarded_by_the_chat_sides_lockout(console):
    """The lock-out guard protects the *caller's own* admin scope. A launcher operator holds no
    project principal, so from the console the `admin` role can be stripped of `permissions:admin`
    — the launcher is where it can be put back, which is what makes this the safer surface."""
    client, launcher = console
    manage = launcher.headers("permissions-manage")
    stripped = client.put(f"{CONSOLE}/roles", json={"role": "admin", "scopes": []}, headers=manage)
    assert stripped.status_code == 200
    assert client.get("/api/permissions/me", headers=ADMIN).json()["admin"] is False
    # An unknown scope is still refused with the store's reason.
    refused = client.put(f"{CONSOLE}/roles", json={"role": "admin", "scopes": ["nope:x"]}, headers=manage)
    assert refused.status_code == 422 and "unknown scope" in refused.json()["detail"]


def test_declared_tenants_are_validated_at_registration():
    from rb2.permissions import PermissionsError

    with pytest.raises(PermissionsError):
        rb2.permissions.register(type("AppStub", (), {})(), tenants=[" "])
    stub = type("AppStub", (), {})()
    rb2.permissions.register(stub, tenants=["acme", "acme", "zeta"])
    from rb2.permissions.evaluate import REGISTRY_ATTR

    assert getattr(stub, REGISTRY_ATTR).console_tenants() == ("acme", "zeta")
