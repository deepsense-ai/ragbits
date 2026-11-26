"""The extension catalogue and the launcher-authenticated application identity (ADR 0195)."""

from __future__ import annotations

import asyncio
from dataclasses import asdict

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from rb2.auth import AuthSessionStore, auth
from rb2.auth.types import Session, User
from rb2.core.console_permissions import ConsolePermission, permission_matches
from rb2.core.extension import Console, Extension, normalize_extensions
from rb2.core.principal import Principal
from rb2.serve.app import build_fastapi_app
from rb2.serve.console_permissions import require_console_permission
from rb2.serve.identity import get_principal


@pytest.mark.parametrize(
    ("grant", "requested", "expected"),
    [
        ("admin:*", "admin:analytics:read", True),
        ("admin:analytics:*", "admin:analytics:layouts:write", True),
        ("admin:analytics:*", "admin:analytics_extra:read", False),
        ("admin:analytics:*", "admin:analytics", False),
        ("admin:analytics:read", "admin:analytics:write", False),
        ("admin:*:read", "admin:analytics:read", False),
    ],
)
def test_permission_hierarchy(grant, requested, expected):
    assert permission_matches(grant, requested) is expected


def identity(**changes):
    return {
        "user_id": "operator",
        "session_id": "",
        "email": "ada@example.com",
        "email_verified": True,
        "console_role": "admin",
        "permissions": {"allow": [{"permission": "admin:*"}], "deny": []},
        **changes,
    }


@pytest.fixture
def clean_auth(monkeypatch, tenant):
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)


def client_for(db_conn, extensions):
    app = build_fastapi_app(adapters={}, db=db_conn, extensions=extensions)

    @app.get("/principal")
    async def principal(person: Principal = Depends(get_principal)):
        return asdict(person)

    @app.get("/inspect", dependencies=[Depends(require_console_permission("admin:probe:read"))])
    async def inspect():
        return {"ok": True}

    return TestClient(app)


@pytest.mark.parametrize("with_auth", [False, True])
def test_default_authentication_is_always_the_launcher(clean_auth, db_conn, launcher, tenant, with_auth):
    with client_for(db_conn, {"auth": auth()} if with_auth else {}) as client:
        assert client.get("/principal").status_code == 401
        headers = launcher.application_headers(identity())
        person = client.get("/principal", headers=headers).json()
        assert (person["user_id"], person["tenant_key"], person["console_role"]) == ("operator", tenant, "admin")
        assert person["console_permissions"] == ["admin:*"]
        assert client.get("/inspect", headers=headers).status_code == 200
        assert (
            client.get(
                "/inspect",
                headers=launcher.application_headers(
                    identity(
                        permissions={"allow": [{"permission": "admin:*"}], "deny": [{"permission": "admin:probe:*"}]}
                    )
                ),
            ).status_code
            == 403
        )
        # The application's request sees a permission change on the next signed request.
        assert (
            client.get(
                "/inspect", headers=launcher.application_headers(identity(permissions={"allow": [], "deny": []}))
            ).status_code
            == 403
        )


@pytest.mark.parametrize("changes", [{"aud": "other-instance"}, {"lifetime": -60}])
def test_invalid_assertions_never_resolve_a_principal(clean_auth, db_conn, launcher, changes):
    with client_for(db_conn, {"auth": auth()}) as client:
        assert client.get("/principal", headers=launcher.application_headers(identity(), **changes)).status_code == 401
        assert client.get("/principal", headers={"x-ragbits-user-token": "forged"}).status_code == 401


def test_project_grants_must_be_filtered_before_they_reach_the_application(clean_auth, db_conn, launcher):
    with client_for(db_conn, {"auth": auth()}) as client:
        headers = launcher.application_headers(
            identity(permissions={"allow": [{"permission": "admin:*", "projects": ["another-project"]}]})
        )
        assert client.get("/principal", headers=headers).status_code == 401


def test_an_application_with_a_hook_requires_its_application_session(clean_auth, db_conn, launcher):
    with client_for(db_conn, {"auth": auth(console_role=lambda user: "admin")}) as client:
        assert client.get("/principal", headers=launcher.application_headers(identity())).status_code == 401


def test_local_credentials_never_authenticate_an_application_request(clean_auth, db_conn, launcher):
    from datetime import datetime, timedelta, timezone

    from rb2.auth.embed_tokens import mint_embed_token

    now = datetime.now(timezone.utc)
    session = Session(
        session_id="private-app-session",
        user=User(user_id="operator", username="operator"),
        provider="password",
        oauth_token="",
        token_type="",
        created_at=now,
        expires_at=now + timedelta(hours=1),
    )
    with client_for(db_conn, {"auth": auth()}) as client:
        asyncio.run(AuthSessionStore(db_conn).create_session(session))
        client.cookies.set("session_id", session.session_id)
        token = mint_embed_token(user_id="operator", tenant_key="private", secret="private-secret")
        assert client.get("/principal", headers={"authorization": f"Bearer {token}"}).status_code == 401
        for route in (
            "login",
            "logout",
            "password",
            "callback/google",
            "authorize/google",
            "providers",
            "user",
            "embed-token",
        ):
            assert client.get(f"/api/auth/{route}").status_code == 404
        assert client.post("/api/auth/login", json={"username": "operator", "password": "secret"}).status_code == 404
        assert (
            client.get(
                "/principal", headers=launcher.application_headers(identity(session_id=session.session_id))
            ).status_code
            == 200
        )
        asyncio.run(AuthSessionStore(db_conn).delete_session(session.session_id))
        assert (
            client.get(
                "/principal", headers=launcher.application_headers(identity(session_id=session.session_id))
            ).status_code
            == 401
        )


def test_extensions_publish_the_permissions_they_own(clean_auth, db_conn, launcher):
    extension = Extension(
        id="probe", console=Console(permissions=(ConsolePermission("admin:probe:read", "Read probe"),))
    )
    with client_for(db_conn, {"auth": auth(), "probe": extension}) as client:
        document = client.get("/api/console/feature-config", headers=launcher.headers("features-read")).json()
        assert {
            "id": "admin:probe:read",
            "label": "Read probe",
            "help": "",
            "group": "probe",
            "scopable": True,
        } in document["permissions"]
        assert document["features"]["auth"]["login_hook"] is False


@pytest.mark.parametrize(
    "permission", ["analytics.read", "admin:probe:*", "admin::read", "admin:probe:records.read", "admin:read"]
)
def test_permission_declarations_are_literal_hierarchical_actions(permission):
    with pytest.raises(ValueError):
        ConsolePermission(permission, "Read")


def test_extensions_cannot_declare_another_extensions_permission():
    with pytest.raises(ValueError, match="belong to its extension"):
        normalize_extensions(
            {
                "probe": Extension(
                    id="probe", console=Console(permissions=(ConsolePermission("admin:other:read", "Read"),))
                )
            }
        )


def test_duplicate_declarations_are_refused():
    permission = ConsolePermission("admin:probe:read", "Read")
    with pytest.raises(ValueError, match="duplicate"):
        normalize_extensions({"probe": Extension(id="probe", console=Console(permissions=(permission, permission)))})
