"""The developer sign-in's application half (ADR 0159).

The launcher serves the developer page on loopback and calls the login hook with
``provider="developer"`` and the described person. A project that declares
:class:`DeveloperSignInProvider` signs them in, gives the account the described roles and records
the picked scopes as direct grants through core's scope seam; a project that does not declare it
refuses, and offers no button for it.
"""

from __future__ import annotations

import asyncio
import json

import pytest
import rb2.permissions
from conftest import SIGN_IN_ENV
from fastapi.testclient import TestClient
from rb2.auth import AuthConfig, AuthSessionStore, DeveloperSignInProvider, auth
from rb2.auth.launcher_login import HOOK_PATH, HOOK_SCOPE
from rb2.auth.registry import OAuth2SignInProvider
from rb2.auth_google import GoogleOAuth2Provider
from rb2.core.principal import Principal
from rb2.permissions import PermissionEvaluator, declarations_of
from rb2.serve.app import build_fastapi_app
from rb2.web import WebChannel

SCOPES = [("reports:read", "Read the reports"), ("tools:core", "Use the core tools")]


@pytest.fixture
def _clean_env(monkeypatch, tenant):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    monkeypatch.delenv("BASE_URL", raising=False)
    for var in SIGN_IN_ENV:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("LOCAL_PASSWORD_AUTH", raising=False)


def _google() -> OAuth2SignInProvider:
    return OAuth2SignInProvider(
        AuthConfig(
            provider=GoogleOAuth2Provider,
            client_id="test-client-id",
            client_secret="test-secret",
            redirect_uri="http://localhost:8100/api/auth/callback/google",
        )
    )


def _app(db_conn, providers, *, permissions: bool = True):
    extensions = {"auth": auth(providers=providers), "web": WebChannel().extension()}
    if permissions:
        extensions["permissions"] = rb2.permissions.permissions(scopes=SCOPES, tenants=["example.com"])
    return build_fastapi_app(adapters={}, db=db_conn, extensions=extensions)


def _login(**developer) -> dict:
    return {
        "version": 1,
        "provider": "developer",
        "subject": "ada@example.com",
        "email": "ada@example.com",
        "email_verified": True,
        "developer": {
            "full_name": "Ada Lovelace",
            "groups": ["eng"],
            "roles": ["manager"],
            "scopes": ["reports:read"],
            "attributes": {"team": "core"},
            **developer,
        },
    }


def test_a_developer_sign_in_builds_the_described_user_with_roles_and_grants(_clean_env, db_conn, launcher):
    app = _app(db_conn, [_google(), DeveloperSignInProvider()])
    with TestClient(app) as client:
        response = client.post(HOOK_PATH, json=_login(), headers=launcher.headers(HOOK_SCOPE))
        assert response.status_code == 200  # noqa: PLR2004
        profile = response.json()
        session = asyncio.run(AuthSessionStore(db_conn).get_session(profile["session_id"]))
        assert session is not None
        user = session.user
        assert (session.provider, user.full_name, user.groups) == ("developer", "Ada Lovelace", ["eng"])
        assert user.metadata["verified_email"] is True
        assert user.metadata["roles"] == ["manager"]
        assert user.metadata["attributes"] == {"team": "core"}
        assert user.metadata["tenant_key"] == "example.com"
        roles, _ = asyncio.run(AuthSessionStore(db_conn).get_user_access(user.user_id))
        assert roles == ["manager"]
        principal = Principal(user_id=user.user_id, tenant_key="example.com")
        held = asyncio.run(PermissionEvaluator(db_conn, declarations_of(app)).scopes_for(principal))
        assert "reports:read" in held


def test_signing_in_again_replaces_the_grants(_clean_env, db_conn, launcher):
    app = _app(db_conn, [DeveloperSignInProvider()])
    with TestClient(app) as client:
        client.post(HOOK_PATH, json=_login(), headers=launcher.headers(HOOK_SCOPE))
        profile = client.post(
            HOOK_PATH, json=_login(scopes=["tools:core"]), headers=launcher.headers(HOOK_SCOPE)
        ).json()
        principal = Principal(user_id=profile["user_id"], tenant_key="example.com")
        held = asyncio.run(PermissionEvaluator(db_conn, declarations_of(app)).scopes_for(principal))
        assert "tools:core" in held
        assert "reports:read" not in held


@pytest.mark.parametrize(
    ("scopes", "permissions"),
    [(["not:declared"], True), (["reports:read"], False)],
)
def test_scopes_that_cannot_be_granted_refuse_the_sign_in(_clean_env, db_conn, launcher, scopes, permissions):
    with TestClient(_app(db_conn, [DeveloperSignInProvider()], permissions=permissions)) as client:
        response = client.post(HOOK_PATH, json=_login(scopes=scopes), headers=launcher.headers(HOOK_SCOPE))
    assert response.status_code == 403  # noqa: PLR2004
    assert "session_id" not in response.text


def test_an_application_without_the_developer_provider_refuses_it(_clean_env, db_conn, launcher):
    with TestClient(_app(db_conn, [_google()])) as client:
        response = client.post(HOOK_PATH, json=_login(), headers=launcher.headers(HOOK_SCOPE))
    assert response.status_code == 403  # noqa: PLR2004


def test_a_developer_record_is_refused_on_any_other_provider(_clean_env, db_conn, launcher):
    with TestClient(_app(db_conn, [_google(), DeveloperSignInProvider()])) as client:
        response = client.post(HOOK_PATH, json={**_login(), "provider": "google"}, headers=launcher.headers(HOOK_SCOPE))
    assert response.status_code == 403  # noqa: PLR2004


def test_a_developer_sign_in_is_refused_off_localhost(_clean_env, db_conn, launcher, monkeypatch):
    monkeypatch.setenv("BASE_URL", "https://chat.example.com")
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "https://chat.example.com")
    with TestClient(_app(db_conn, [DeveloperSignInProvider()])) as client:
        response = client.post(HOOK_PATH, json=_login(), headers=launcher.headers(HOOK_SCOPE))
    assert response.status_code == 403  # noqa: PLR2004


@pytest.mark.parametrize(("declared", "offered"), [(True, ["google", "developer"]), (False, ["google"])])
def test_the_launchers_developer_button_is_offered_only_when_declared(
    _clean_env, db_conn, monkeypatch, declared, offered
):
    monkeypatch.setenv(
        "RAGBITS_AUTH_PROVIDERS",
        json.dumps(
            [
                {"name": "google", "display_name": "Google", "kind": "oidc"},
                {"name": "developer", "display_name": "Developer", "kind": "developer"},
            ]
        ),
    )
    providers = [_google(), DeveloperSignInProvider()] if declared else [_google()]
    with TestClient(_app(db_conn, providers)) as client:
        described = client.get("/api/config").json()["authentication"]
    assert [provider["name"] for provider in described["providers"]] == offered
    assert {provider["kind"] for provider in described["providers"]} == {"redirect"}


def test_without_the_launcher_the_developer_provider_offers_no_button(_clean_env, db_conn):
    with TestClient(_app(db_conn, [_google(), DeveloperSignInProvider()])) as client:
        described = client.get("/api/config").json()["authentication"]
    assert [provider["name"] for provider in described["providers"]] == ["google"]
