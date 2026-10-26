"""The credential status route: the application's answer, for the signed-in person, never cached."""

from __future__ import annotations

import asyncio

import pytest
from conftest import SIGN_IN_ENV
from fastapi.testclient import TestClient
from launcher_credential import signed_user_headers
from rb2.auth import AuthSessionStore, User, auth
from rb2.auth.backends import new_session
from rb2.auth.registry import PasswordSignInProvider
from rb2.serve.app import build_fastapi_app
from rb2.serve.identity import Principal
from rb2.web import WebChannel


@pytest.fixture
def _clean_env(monkeypatch, tenant):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    for var in SIGN_IN_ENV:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("LOCAL_PASSWORD_AUTH", raising=False)


def _signed_in_client(db_conn, **kwargs) -> tuple[TestClient, str]:
    app = build_fastapi_app(
        adapters={}, db=db_conn, extensions={"auth": auth(**kwargs), "web": WebChannel().extension()}
    )
    client = TestClient(app)
    session = new_session(User(user_id="status-user", username="ada"), provider="google", expiry_hours=1)
    session_id = asyncio.run(AuthSessionStore(db_conn).create_session(session))
    client.headers.update(signed_user_headers(session.user.user_id, "status-tenant", session_id=session_id))
    return client, session.user.user_id


def test_the_application_answers_for_the_signed_in_person(_clean_env, db_conn):
    asked: list[tuple[str, str]] = []

    async def credential_status(principal: Principal, provider: str) -> dict | None:
        asked.append((principal.user_id, provider))
        return {"offline_access": False} if provider == "google" else None

    client, user_id = _signed_in_client(
        db_conn, providers=[PasswordSignInProvider()], credential_status=credential_status
    )
    with client:
        response = client.get("/api/auth/credentials/google/status")
        assert response.status_code == 200  # noqa: PLR2004
        assert response.json() == {"offline_access": False}
        assert response.headers["cache-control"] == "no-store"
        assert client.get("/api/auth/credentials/slack/status").status_code == 404  # noqa: PLR2004
    assert asked == [(user_id, "google"), (user_id, "slack")]


def test_without_a_callback_or_a_session_there_is_no_answer(_clean_env, db_conn):
    client, _ = _signed_in_client(db_conn, providers=[PasswordSignInProvider()])
    with client:
        assert client.get("/api/auth/credentials/google/status").status_code == 404  # noqa: PLR2004
        client.headers.pop("x-ragbits-user-token", None)
        assert client.get("/api/auth/credentials/google/status").status_code == 401  # noqa: PLR2004


@pytest.fixture(autouse=True)
def launcher_application_identity(application_launcher):
    return application_launcher
