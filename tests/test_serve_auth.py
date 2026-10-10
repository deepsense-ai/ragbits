"""Task 0002 — auth: session store round-trips, embed tokens, and the ``get_principal`` dependency.

Runs against the shared embedded database (``db_conn`` fixture). The ``auth/*`` tables are
deliberately not tenant-scoped (identity precedes tenancy — see ``rb2.auth.tables``), so tests
clean up their own rows by id rather than relying on the ``tenant`` fixture.
"""

from __future__ import annotations

import json
import logging
import pathlib
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
import signing_issuer
from conftest import SIGN_IN_ENV
from fastapi.testclient import TestClient
from launcher_credential import Launcher
from rb2.config import validate_return_to
from rb2.history.tables import (
    AGUI_EVENTS,
    CONVERSATIONS,
    CONVERSATIONS_BY_UPDATED,
    LLM_CALLS,
    TURNS,
)
from rb2.serve.app import build_fastapi_app
from rb2.serve.configuration import resolve_extensions
from rb2.serve.launcher import (
    HEADER,
    INSTANCE_ENV,
    PUBLIC_KEY_ENV,
    SCOPE_ADMIN,
    _signed_claims,
)
from rb2.web import WebChannel
from rb2.auth import extension as auth_extension
from rb2.auth.embed_tokens import mint_embed_token, verify_embed_token
from rb2.auth.session_store import AuthSessionStore
from rb2.auth.tables import SESSIONS, SESSIONS_BY_EXPIRY, USERS, to_ms
from rb2.serve.identity import get_principal


def _make_user(user_id: str, **metadata) -> User:
    return User(user_id=user_id, username=user_id, email=f"{user_id}@example.com", metadata=metadata)


def _make_session(session_id: str, user: User, *, ttl_hours: float = 1) -> Session:
    now = datetime.now(timezone.utc)
    return Session(
        session_id=session_id,
        user=user,
        provider="google",
        oauth_token="tok",
        token_type="Bearer",
        created_at=now,
        expires_at=now + timedelta(hours=ttl_hours),
    )


@pytest.fixture
def auth_ids():
    """Unique, self-cleaning identifiers — auth tables have no tenant_id to scope by."""
    suffix = uuid.uuid4().hex[:8]
    return {"user_id": f"test-user-{suffix}", "session_id": f"test-session-{suffix}"}


def _cleanup_auth_rows(db_conn, ids: dict[str, str]) -> None:
    with db_conn.write_sync("auth") as txn:
        session = txn.get(SESSIONS, (ids["session_id"],))
        if session is not None:
            txn.delete(SESSIONS, (ids["session_id"],))
            txn.delete(SESSIONS_BY_EXPIRY, (to_ms(session["expires_at"]), ids["session_id"]))
        if txn.get(USERS, (ids["user_id"],)) is not None:
            txn.delete(USERS, (ids["user_id"],))


# --- AuthSessionStore --------------------------------------------------------------------------


async def test_session_roundtrip_get_delete(db_conn, auth_ids):
    store = AuthSessionStore(db_conn)
    user = _make_user(auth_ids["user_id"], hd="corp.example")
    session = _make_session(auth_ids["session_id"], user)
    try:
        returned_id = await store.create_session(session)
        assert returned_id == auth_ids["session_id"]

        got = await store.get_session(auth_ids["session_id"])
        assert got is not None
        assert got.user.user_id == user.user_id
        assert got.user.metadata["hd"] == "corp.example"

        assert await store.delete_session(auth_ids["session_id"]) is True
        assert await store.get_session(auth_ids["session_id"]) is None
        assert await store.delete_session(auth_ids["session_id"]) is False  # already gone
    finally:
        _cleanup_auth_rows(db_conn, auth_ids)


async def test_expired_session_is_not_returned(db_conn, auth_ids):
    store = AuthSessionStore(db_conn)
    user = _make_user(auth_ids["user_id"])
    session = _make_session(auth_ids["session_id"], user, ttl_hours=-1)  # already expired
    try:
        await store.create_session(session)
        assert await store.get_session(auth_ids["session_id"]) is None
    finally:
        _cleanup_auth_rows(db_conn, auth_ids)


async def test_oauth_state_consumed_exactly_once(db_conn):
    store = AuthSessionStore(db_conn)
    state = f"state-{uuid.uuid4().hex}"
    await store.save_oauth_state(state)
    assert await store.consume_oauth_state(state) == (True, None, None, None)
    assert await store.consume_oauth_state(state) == (False, None, None, None)  # already consumed
    assert await store.consume_oauth_state("never-existed") == (False, None, None, None)


async def test_oauth_state_return_to_roundtrips(db_conn):
    store = AuthSessionStore(db_conn)
    state = f"state-{uuid.uuid4().hex}"
    await store.save_oauth_state(state, return_to="/some/page")
    assert await store.consume_oauth_state(state) == (True, "/some/page", None, None)


async def test_upsert_user_updates_on_conflict(db_conn, auth_ids):
    store = AuthSessionStore(db_conn)
    try:
        first = await store.upsert_user(
            email="old@example.com",
            name="Old Name",
            provider="google",
            subject=auth_ids["user_id"],
            email_verified=True,
        )
        await store.upsert_user(
            subject=auth_ids["user_id"],
            email="new@example.com",
            name="New Name",
            picture="https://example.com/pic.jpg",
            hd="corp.example",
            provider="google",
            # A provider-named write is a sign-in, and a sign-in reaches an account only with a
            # verified address (ADR 0069) — this row stands for one that succeeded.
            email_verified=True,
        )
        with db_conn.read() as view:
            row = view.get(USERS, (first.user_id,))
        assert row["email"] == "new@example.com"
        assert row["name"] == "New Name"
        assert row["picture"] == "https://example.com/pic.jpg"
        assert row["hd"] == "corp.example"
        assert row["provider"] == "google"
    finally:
        _cleanup_auth_rows(db_conn, auth_ids)


async def test_upsert_user_profile_survives_session_expiry(db_conn, auth_ids):
    """Profile data lives in ``auth/users``, not just the session blob — cleanup_expired() must not
    take it down with the expired session (that's exactly the gap being fixed here)."""
    store = AuthSessionStore(db_conn)
    user = _make_user(auth_ids["user_id"], picture="https://example.com/pic.jpg", hd="corp.example")
    session = _make_session(auth_ids["session_id"], user, ttl_hours=-1)
    try:
        await store.create_session(session)
        account = await store.upsert_user(
            email=user.email,
            name=user.username,
            picture=user.metadata.get("picture"),
            hd=user.metadata.get("hd"),
            provider="google",
            email_verified=True,
        )
        await store.cleanup_expired()  # drops the (already-expired) session row
        with db_conn.read() as view:
            row = view.get(USERS, (account.user_id,))
        assert row is not None
        assert row["picture"] == "https://example.com/pic.jpg"
        assert row["hd"] == "corp.example"
    finally:
        _cleanup_auth_rows(db_conn, auth_ids)


async def test_cleanup_expired_removes_only_expired_rows(db_conn, auth_ids):
    store = AuthSessionStore(db_conn)
    user = _make_user(auth_ids["user_id"])
    expired = _make_session(auth_ids["session_id"], user, ttl_hours=-1)
    try:
        await store.create_session(expired)
        await store.cleanup_expired()
        assert await store.get_session(auth_ids["session_id"]) is None
    finally:
        _cleanup_auth_rows(db_conn, auth_ids)


# --- embed tokens --------------------------------------------------------------------------------


def test_embed_token_roundtrip():
    token = mint_embed_token(user_id="u1", tenant_key="corp.example", secret="s3cret")
    principal = verify_embed_token(token, "s3cret")
    assert principal is not None
    assert principal.user_id == "u1"
    assert principal.tenant_key == "corp.example"


def test_embed_token_rejects_wrong_secret():
    token = mint_embed_token(user_id="u1", tenant_key="t", secret="right")
    assert verify_embed_token(token, "wrong") is None


def test_embed_token_rejects_tampering():
    token = mint_embed_token(user_id="u1", tenant_key="t", secret="s3cret")
    body, sig = token.split(".", 1)
    tampered = f"{body}x.{sig}"
    assert verify_embed_token(tampered, "s3cret") is None


def test_embed_token_rejects_expired():
    token = mint_embed_token(user_id="u1", tenant_key="t", secret="s3cret", ttl_seconds=-10)
    assert verify_embed_token(token, "s3cret") is None


def test_embed_token_rejects_malformed():
    assert verify_embed_token("not-a-token", "s3cret") is None
    assert verify_embed_token("", "s3cret") is None


# --- validate_return_to (the OAuth2 callback's open-redirect guard) --------------------------------


def test_validate_return_to_allows_relative_path():
    assert validate_return_to("/some/page") == "/some/page"


def test_validate_return_to_rejects_protocol_relative_path():
    # //evil.example looks relative but the browser resolves it as `https://evil.example`
    assert validate_return_to("//evil.example") is None


def test_validate_return_to_rejects_backslash_bypass():
    # /\evil.example is normalized by some browsers the same way as //evil.example
    assert validate_return_to("/\\evil.example") is None


def test_validate_return_to_allows_allowlisted_origin(monkeypatch):
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "http://localhost:5173,https://app.example")
    assert validate_return_to("https://app.example/chat") == "https://app.example/chat"


def test_validate_return_to_rejects_unlisted_origin(monkeypatch):
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "http://localhost:5173")
    assert validate_return_to("https://evil.example/phish") is None


def test_validate_return_to_none_in_none_out():
    assert validate_return_to(None) is None
    assert validate_return_to("") is None


# --- get_principal, end-to-end through the real app -----------------------------------------------


@pytest.fixture
def app_client(monkeypatch, tenant, db_conn):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("EMBED_SIGNING_SECRET", "test-embed-secret")
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    # Neutralize real Google credentials a developer's local .env may have set — without this,
    # _default_auth_config() silently picks them up and "auth unconfigured" tests below stop
    # testing what they claim to (caught by diffing behavior against a real .env during Task 0002
    # verification: this fixture built a real AuthConfig from a dev machine's .env unnoticed).
    for var in SIGN_IN_ENV:
        monkeypatch.delenv(var, raising=False)
    app = build_fastapi_app(
        adapters={}, db=db_conn, extensions={**resolve_extensions(), "web": WebChannel().extension()}
    )
    with TestClient(app) as client:
        yield client


def test_project_user_admin_endpoint_is_launcher_only(app_client, launcher, db_conn, auth_ids):
    store = AuthSessionStore(db_conn)
    import asyncio

    account = asyncio.run(store.upsert_user(email="a@example.com", name="Ada")).user_id
    auth_ids["user_id"] = account
    try:
        assert app_client.get("/api/auth/admin/users").status_code == 401
        response = app_client.get("/api/auth/admin/users", headers=launcher.headers(SCOPE_ADMIN))
        assert response.status_code == 200
        assert any(user["user_id"] == account for user in response.json())

        updated = app_client.patch(
            f"/api/auth/admin/users/{auth_ids['user_id']}",
            headers=launcher.headers(SCOPE_ADMIN),
            json={"roles": ["admin"], "disabled": True},
        )
        assert updated.status_code == 200
        assert updated.json()["roles"] == ["admin"]
        assert updated.json()["disabled"] is True
    finally:
        _cleanup_auth_rows(db_conn, auth_ids)


def test_deleting_a_project_user_is_launcher_only(app_client, launcher, db_conn, auth_ids):
    """The sharpest directory write carries the same gate as the rest of them (ADR 0147): a caller
    with no launcher token is refused before the account is looked up, and the row is still there."""
    store = AuthSessionStore(db_conn)
    import asyncio

    account = asyncio.run(store.upsert_user(email="gone@example.com", name="Gone")).user_id
    auth_ids["user_id"] = account
    try:
        assert app_client.delete(f"/api/auth/admin/users/{account}").status_code == 401
        assert asyncio.run(store.get_users_by_ids([account]))

        removed = app_client.delete(f"/api/auth/admin/users/{account}", headers=launcher.headers(SCOPE_ADMIN))
        assert removed.status_code == 200
        assert removed.json()["user_id"] == account
        assert not asyncio.run(store.get_users_by_ids([account]))

        # Already gone: said so, rather than reported as another success.
        again = app_client.delete(f"/api/auth/admin/users/{account}", headers=launcher.headers(SCOPE_ADMIN))
        assert again.status_code == 404
    finally:
        _cleanup_auth_rows(db_conn, auth_ids)


def test_a_launcher_token_is_refused_unless_every_claim_holds(app_client, launcher):
    """Each rejection below is a way the old shared secret could be defeated and this cannot.

    A sibling instance's token was the shared secret's central weakness: one value went to every
    project the launcher started, so any of them could present it to any other.
    """
    for case, token in {
        "minted for a sibling instance": launcher.mint(SCOPE_ADMIN, aud="concierge"),
        "minted for another scope": launcher.mint("analytics"),
        "expired": launcher.mint(SCOPE_ADMIN, lifetime=-120),
        # A verifier-side bound, not a launcher promise: a launcher bug minting an enormous
        # lifetime must not turn one captured token into a permanent credential.
        "minted for far too long": launcher.mint(SCOPE_ADMIN, lifetime=86_400),
        "signed by someone else": Launcher().mint(SCOPE_ADMIN),
        "not a token at all": "Bearer launcher-secret",
    }.items():
        response = app_client.get("/api/auth/admin/users", headers={HEADER: token})
        assert response.status_code == 401, case


def test_the_published_launcher_token_verifies_here(app_client, monkeypatch):
    """The other end of ``contract/agent-image/v1/launcher-token.example.json``.

    The launcher asserts it still mints those exact bytes (``identity.rs``); this asserts a project
    still accepts them. The token's own expiry is long past, which the second assertion uses: the
    signature and claims are what interoperate, and the clock is checked separately.
    """
    example = json.loads(
        (
            pathlib.Path(__file__).resolve().parents[1] / "contract/agent-image/v1/launcher-token.example.json"
        ).read_text()
    )
    assert _signed_claims(example["token"], example["public_key"]) == example["claims"]

    monkeypatch.setenv(PUBLIC_KEY_ENV, example["public_key"])
    monkeypatch.setenv(INSTANCE_ENV, example["claims"]["aud"])
    response = app_client.get("/api/auth/admin/users", headers={HEADER: example["token"]})
    assert response.status_code == 401, "an expired token is still an expired token"


def test_a_project_no_launcher_started_serves_no_admin_route(app_client, launcher, monkeypatch):
    """Absence fails closed, and the marker cannot stand in for the key: an unlaunched project has
    no launcher to recognize."""
    token = launcher.mint(SCOPE_ADMIN)
    monkeypatch.delenv(PUBLIC_KEY_ENV)
    monkeypatch.setenv("RAGBITS_LAUNCHER", "1")
    assert app_client.get("/api/auth/admin/users", headers={HEADER: token}).status_code == 401


def test_agui_without_credentials_is_401(app_client):
    response = app_client.post(
        "/agui",
        json={
            "threadId": "c1",
            "runId": "r1",
            "messages": [],
            "tools": [],
            "context": [],
            "state": None,
            "forwardedProps": {},
        },
    )
    assert response.status_code == 401


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("post", "/api/feedback", {"conversation_id": "c1", "message_id": "m1", "rating": "up"}),
        ("delete", "/api/feedback?conversation_id=c1&message_id=m1", None),
        ("post", "/api/bug-reports", {"kind": "bug", "description": "it broke"}),
    ],
)
def test_feedback_endpoints_without_credentials_are_401(app_client, method, path, payload):
    """The feedback routes write user content to a table, so they must never be reachable
    unauthenticated. This is a REGRESSION guard, not a formality: /api/feedback shipped as the one
    write endpoint with no ``Depends(get_principal)``, and every other feedback test in the suite
    runs under ``RAGBITS_AUTH_DISABLED`` — so without this, deleting the dependency again would keep
    the whole suite green.

    The payloads are VALID on purpose: a body that failed validation could return 422 and let this
    pass for the wrong reason.
    """
    response = getattr(app_client, method)(path, **({"json": payload} if payload else {}))
    assert response.status_code == 401


def test_agui_rejects_invalid_bearer_token(app_client):
    response = app_client.get("/api/conversations", headers={"Authorization": "Bearer garbage"})
    assert response.status_code == 401


def test_agui_accepts_valid_embed_token(app_client):
    token = mint_embed_token(user_id="embed-u1", tenant_key="embed-tenant", secret="test-embed-secret")
    response = app_client.get("/api/conversations", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    assert response.json() == {"conversations": []}


def test_disabling_a_user_revokes_their_embed_token_immediately(app_client, db_conn):
    """A revocation has to reach the widget, not wait for the host to stop minting.

    An embed token says the host authenticated this user *at mint time* and nothing about now. The
    bearer path used to return as soon as the signature checked out, so a user an operator had
    disabled kept working for as long as the host kept handing out tokens — a delay, not a
    revocation. The cookie path already read the project's record; now both do.
    """
    import asyncio

    store = AuthSessionStore(db_conn)
    account = asyncio.run(store.upsert_user(email="revoked@example.com", name="Revoked")).user_id
    ids = {"user_id": account, "session_id": "unused"}
    token = mint_embed_token(user_id=ids["user_id"], tenant_key="t", secret="test-embed-secret")
    headers = {"Authorization": f"Bearer {token}"}
    try:
        assert app_client.get("/api/conversations", headers=headers).status_code == 200

        asyncio.run(store.update_user_access(ids["user_id"], roles=[], disabled=True))

        response = app_client.get("/api/conversations", headers=headers)
        # 403, not 401: the token is perfectly valid and re-minting one would change nothing.
        assert response.status_code == 403
        assert "disabled" in response.json()["detail"].lower()
    finally:
        _cleanup_auth_rows(db_conn, ids)


def test_project_roles_reach_an_embed_principal_too(app_client, db_conn):
    """Roles are the project's own vocabulary, delivered as ``UserContext.groups``. Granting one and
    having it apply to a browser session but not an embedded widget would make the same grant mean
    two different things depending on how the person arrived."""
    import asyncio

    store = AuthSessionStore(db_conn)
    account = asyncio.run(store.upsert_user(email="roled@example.com", name="Roled")).user_id
    ids = {"user_id": account, "session_id": "unused"}
    asyncio.run(store.update_user_access(ids["user_id"], roles=["reviewer"], disabled=False))
    token = mint_embed_token(user_id=ids["user_id"], tenant_key="t", secret="test-embed-secret")
    try:
        response = app_client.get("/api/conversations", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200
        assert asyncio.run(store.get_user_access(ids["user_id"])) == (["reviewer"], False)
    finally:
        _cleanup_auth_rows(db_conn, ids)


def test_dev_escape_hatch_used_only_when_explicitly_enabled(monkeypatch, tenant, db_conn):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.delenv("EMBED_SIGNING_SECRET", raising=False)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    app = build_fastapi_app(
        adapters={}, db=db_conn, extensions={**resolve_extensions(), "web": WebChannel().extension()}
    )
    with TestClient(app) as client:
        response = client.get("/api/conversations")
        assert response.status_code == 200  # dev principal, tenant from RAGBITS_TENANT_ID


def test_no_auth_configured_and_no_cookie_is_401(app_client):
    response = app_client.get("/api/auth/user")
    assert response.status_code == 401


def test_warns_at_startup_when_no_sign_in_flow_is_configured_and_escape_hatch_unset(
    monkeypatch, tenant, db_conn, caplog
):
    """No sign-in flow at all, with no ``RAGBITS_AUTH_DISABLED``, means every authenticated endpoint
    silently 401s for real users — that must be loud at startup, not just discovered when someone
    tries to log in.

    "No flow" now takes two switches rather than one: a deployment can now sign
    users in with a local password and no Google client at all, so the warning fires only when
    *neither* provider is available and names both."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    monkeypatch.delenv("LOCAL_PASSWORD_AUTH", raising=False)
    for var in SIGN_IN_ENV:
        monkeypatch.delenv(var, raising=False)

    app = build_fastapi_app(
        adapters={}, db=db_conn, extensions={**resolve_extensions(), "web": WebChannel().extension()}
    )
    with caplog.at_level(logging.WARNING, logger="serve"), TestClient(app):
        pass

    warning = next(
        (record.message for record in caplog.records if "No sign-in flow is configured" in record.message), None
    )
    assert warning is not None
    assert "google" in warning  # the installed issuers are named, so the operator knows what to configure
    assert "OIDC_ISSUER" in warning
    assert "LOCAL_PASSWORD_AUTH" in warning


def test_no_auth_configured_but_cookie_present_is_401(app_client):
    """Distinct from the no-cookie case above: a session cookie IS presented, so get_principal
    actually reaches its "auth_config is None" branch (app_client's Google credentials are
    neutralized — see that fixture), rather than 401ing earlier for an unrelated reason."""
    app_client.cookies.set("session_id", "whatever")
    response = app_client.get("/api/conversations")
    assert response.status_code == 401


# --- the full cookie-based OAuth2 flow, end to end ------------------------------------------------


def test_google_oauth2_flow_authorize_callback_agui_and_history(monkeypatch, db_conn, tenant):
    """authorize -> (mocked Google) callback -> Secure cookie -> /agui -> /api/conversations, all
    through the real app. Exercises the exact bug this test would have caught: a session cookie set
    with a hardcoded `Secure` flag is never sent back over this test client's plain-HTTP origin —
    `cookies_secure()` must derive from `BASE_URL`'s scheme instead."""
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    monkeypatch.delenv("EMBED_SIGNING_SECRET", raising=False)

    # The address names the account; the account's own id is allocated (ADR 0071), so the test
    # asks for it after the sign-in rather than predicting it.
    sub = uuid.uuid4().hex[:8]
    email = f"user-{sub}@acme-corp.example"

    class StubAdapter:
        sdk = "stub"

        def stream(self, ctx):
            return self._gen(ctx)

        async def _gen(self, ctx):
            from ag_ui.core import RunFinishedEvent, RunStartedEvent

            yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
            ctx.usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
            ctx.provider, ctx.model = "stub", "stub-1"
            yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)

    app = build_fastapi_app(
        adapters={"stub": StubAdapter()},
        db=db_conn,
        extensions={**resolve_extensions(), "web": WebChannel().extension()},
    )

    # Google's identity comes from the ID token now, not `oauth2/v2/userinfo` (ADR 0072) — so the
    # double signs, and the claim spellings are the OIDC ones (`sub`, `email_verified`).
    claims = {
        "sub": sub,
        "email": email,
        "name": "E2E Test User",
        "picture": "https://lh3.googleusercontent.com/e2e.jpg",
        "email_verified": True,
        "hd": "acme-corp.example",
    }

    with respx.mock(assert_all_called=False) as respx_mock:
        respx_mock.get("https://www.googleapis.com/oauth2/v3/certs").mock(
            return_value=httpx.Response(200, json=signing_issuer.jwks())
        )
        userinfo = respx_mock.get("https://www.googleapis.com/oauth2/v2/userinfo").mock(
            return_value=httpx.Response(200, json={"id": sub, "email": email})
        )

        with TestClient(app) as client:
            authorize = client.get("/api/auth/authorize/google", params={"return_to": "http://localhost:5173/chat"})
            assert authorize.status_code == 200
            state = authorize.json()["state"]
            nonce = parse_qs(urlsplit(authorize.json()["authorize_url"]).query)["nonce"][0]
            respx_mock.post("https://oauth2.googleapis.com/token").mock(
                return_value=httpx.Response(
                    200,
                    json={
                        "access_token": "fake-google-access-token",
                        "id_token": signing_issuer.id_token(
                            issuer="https://accounts.google.com",
                            audience="test-client-id",
                            nonce=nonce,
                            claims=claims,
                        ),
                    },
                )
            )

            callback = client.get(f"/api/auth/callback/google?code=fake-code&state={state}", follow_redirects=False)
            assert callback.status_code == 302
            # lands back on the frontend that initiated login, not the bare backend's "/"
            assert callback.headers["location"] == "http://localhost:5173/chat"
            set_cookie = callback.headers.get("set-cookie", "")
            assert "session_id=" in set_cookie
            # the actual bug this test guards against: over http://, the cookie must NOT be Secure
            assert "Secure" not in set_cookie
            # the session cookie must always be HttpOnly + SameSite=lax (XSS/CSRF hardening)
            assert "httponly" in set_cookie.lower()
            assert "samesite=lax" in set_cookie.lower()

            me = client.get("/api/auth/user")
            assert me.status_code == 200
            assert me.json()["email"] == email
            # The no-fallback rule, on the default provider: userinfo is not consulted at all.
            assert userinfo.call_count == 0

            run = client.post(
                "/agui",
                json={
                    "threadId": "conv-e2e-oauth",
                    "runId": "run-1",
                    "messages": [{"id": "u1", "role": "user", "content": "hi"}],
                    "tools": [],
                    "context": [],
                    "state": None,
                    "forwardedProps": {"agent": "stub"},
                },
            )
            assert run.status_code == 200

            conversations = client.get("/api/conversations").json()["conversations"]
            assert any(c["conversation_id"] == "conv-e2e-oauth" for c in conversations)

    import asyncio

    user_id = asyncio.run(AuthSessionStore(db_conn).account_for_address(email))
    assert user_id is not None, "the sign-in created an account for that address"
    try:
        with db_conn.read() as view:
            # The verified hd claim is what places the conversation in the Workspace tenant.
            row = view.get(CONVERSATIONS, ("acme-corp.example", "conv-e2e-oauth"))
            assert row is not None
            assert row["user_id"] == user_id

            profile = view.get(USERS, (user_id,))
            assert profile["picture"] == "https://lh3.googleusercontent.com/e2e.jpg"
            assert profile["hd"] == "acme-corp.example"

            # The live Google access token must never be persisted — the mocked token above must
            # not land in auth/sessions oauth_token (a plaintext credential at rest nothing reads).
            session_rows = [r for _, r in view.prefix(SESSIONS) if r["user_id"] == user_id]
            assert session_rows
            for session_row in session_rows:
                assert session_row["oauth_token"] == ""
                assert "fake-google-access-token" not in session_row["oauth_token"]
    finally:
        with db_conn.write_sync() as txn:
            for table in (AGUI_EVENTS, TURNS, LLM_CALLS, CONVERSATIONS, CONVERSATIONS_BY_UPDATED):
                txn.delete_prefix(table, "acme-corp.example")
            user = txn.get(USERS, (user_id,))
            if user is not None:
                txn.delete(USERS, (user_id,))
            for key, row in txn.prefix(SESSIONS):
                if row["user_id"] == user_id:
                    txn.delete(SESSIONS, key)
                    txn.delete(SESSIONS_BY_EXPIRY, (to_ms(row["expires_at"]), key[0]))


def test_google_oauth2_callback_denied_consent_redirects_cleanly(monkeypatch, db_conn):
    """Google's "user denied consent" redirect carries `error=access_denied` and no `code` at all
    (RFC 6749 §4.1.2.1) — the callback must bounce the browser back to `/`, not 422 on a missing
    required query param."""
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)

    app = build_fastapi_app(
        adapters={}, db=db_conn, extensions={**resolve_extensions(), "web": WebChannel().extension()}
    )
    with TestClient(app) as client:
        response = client.get("/api/auth/callback/google?error=access_denied&state=whatever", follow_redirects=False)
        assert response.status_code == 302
        assert response.headers["location"] == "/"


# --- audit hardening: insecure-BASE_URL detection, tenant-key derivation, GGG fail-closed ---------


def test_base_url_is_insecure_flags_only_nonlocal_http(monkeypatch):
    from rb2.config import base_url_is_insecure

    def _for(url: str) -> bool:
        monkeypatch.setenv("BASE_URL", url)
        return base_url_is_insecure()

    # A real deployment reachable over plain HTTP: the session cookie would ship without Secure.
    assert _for("http://staging.example.com") is True
    assert _for("http://10.0.0.5:8100") is True
    # Browser Secure-cookie exceptions and any https origin are fine.
    assert _for("http://localhost:8100") is False
    assert _for("http://127.0.0.1:8100") is False
    assert _for("https://app.example.com") is False


def test_derive_tenant_key_requires_verified_email_for_the_hosted_domain():
    from rb2.auth_google import derive_tenant_key

    # hd present but the email is NOT verified → an unverified hd is not a trustworthy basis for a
    # shared tenant, so the user stays isolated on their own id (the tenant-isolation-relevant branch).
    unverified = _make_user("google_u1", hd="acme.example", verified_email=False)
    assert derive_tenant_key(unverified) == "google_u1"

    # hd present AND verified → the whole org shares the hosted-domain tenant.
    verified = _make_user("google_u2", hd="acme.example", verified_email=True)
    assert derive_tenant_key(verified) == "acme.example"


@pytest.mark.parametrize(
    "outcome",
    [
        {"return_value": httpx.Response(500)},  # non-200 status
        {"return_value": httpx.Response(200, json={"not": "a list"})},  # unexpected shape
        {"side_effect": httpx.ConnectError("ggg unreachable")},  # outright connection error
    ],
)
async def test_ggg_failure_degrades_to_empty_groups(outcome):
    """RBAC must fail closed: any GGG error (non-200, wrong shape, or an outright connection error)
    yields an empty group list so a GGG outage can never block login. See rb2.auth_google.groups."""
    from rb2.auth_google import GoogleGroupsResolver

    with respx.mock(assert_all_called=False) as respx_mock:
        respx_mock.get("https://ggg.internal/groups").mock(**outcome)
        async with httpx.AsyncClient() as client:
            groups = await GoogleGroupsResolver.fetch_direct_groups(
                "user@acme.example", client=client, ggg_url="https://ggg.internal", ggg_token=None
            )
    assert groups == []


# --- an app that serves its own frontend -----------------------------------------------------------
#
# The default allowlist names the Vite dev origins, which is right when the frontend runs separately
# (`mise run examples:*` puts it on :5173). An app serving its own UI — every agent behind the
# launcher, at `…/{agent}/` — had its `return_to` silently dropped and landed the user on `/` after a
# SUCCESSFUL login. Under the launcher `/` is the dashboard, so a working sign-in looked broken.


def test_a_server_may_always_return_to_itself(monkeypatch):
    monkeypatch.setenv("BASE_URL", "http://127.0.0.1:8000/travel")
    monkeypatch.delenv("AGUI_ALLOWED_ORIGINS", raising=False)

    # its own origin, whatever path — no allowlist entry needed
    assert validate_return_to("http://127.0.0.1:8000/travel/") == "http://127.0.0.1:8000/travel/"
    assert validate_return_to("http://127.0.0.1:8000/") == "http://127.0.0.1:8000/"


def test_a_foreign_origin_is_still_refused(monkeypatch):
    """The open-redirect guard is the point of this function — relaxing it for *itself* must not
    relax it for anyone else."""
    monkeypatch.setenv("BASE_URL", "http://127.0.0.1:8000/travel")
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "http://localhost:5173")

    assert validate_return_to("https://evil.example/steal") is None
    # a lookalike host is a different origin, not a near-miss
    assert validate_return_to("http://127.0.0.1:9999/travel/") is None
    assert validate_return_to("http://localhost:8000/travel/") is None
    # the configured allowlist still works
    assert validate_return_to("http://localhost:5173/") == "http://localhost:5173/"


def test_the_session_cookie_is_scoped_to_the_path_the_server_is_served_under(monkeypatch):
    """Agents proxied onto one origin must not share one `session_id` slot — signing into the second
    would overwrite the first's cookie and appear to sign you out of an agent you never left."""
    from rb2.config import cookie_path

    monkeypatch.setenv("BASE_URL", "http://127.0.0.1:8000/trip-concierge")
    assert cookie_path() == "/trip-concierge"
    monkeypatch.setenv("BASE_URL", "http://127.0.0.1:8000/trip-concierge/")
    assert cookie_path() == "/trip-concierge"


def test_a_standalone_server_keeps_the_root_cookie_path(monkeypatch):
    """No prefix, no change — or every existing deployment drops its users' sessions on upgrade."""
    from rb2.config import cookie_path

    for base in ("http://localhost:8100", "http://localhost:8100/", "https://chat.example.com"):
        monkeypatch.setenv("BASE_URL", base)
        assert cookie_path() == "/", base


def test_a_legacy_root_cookie_cannot_shadow_a_fresh_sign_in(monkeypatch, tenant, db_conn):
    """A stale `/`-scoped session must not survive a *successful* login.

    Logout already clears both paths, but a user holding a legacy root cookie can never reach logout:
    the two cookies are distinct, browsers send the more specific path first (RFC 6265 §5.4), and
    every dict-based parser — Starlette's included — keeps the last one. So the stale value wins on
    every request, a sign-in that just issued a good cookie still 401s, and the loop has no exit from
    inside the UI. The callback therefore expires the root cookie at the one moment a locked-out user
    can still reach.
    """
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret")
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    # Proxied behind the launcher: the cookie is scoped to the project's path, which is precisely
    # when a legacy root cookie becomes a separate, shadowing cookie rather than one this overwrites.
    monkeypatch.setenv("BASE_URL", "http://localhost:8000/travel")

    sub = uuid.uuid4().hex[:8]
    user_id = f"user-{sub}@acme-corp.example"
    app = build_fastapi_app(
        adapters={}, db=db_conn, extensions={**resolve_extensions(), "web": WebChannel().extension()}
    )
    with respx.mock(assert_all_called=False) as respx_mock:
        respx_mock.get("https://www.googleapis.com/oauth2/v3/certs").mock(
            return_value=httpx.Response(200, json=signing_issuer.jwks())
        )
        with TestClient(app) as client:
            started = client.get("/api/auth/authorize/google").json()
            state = started["state"]
            nonce = parse_qs(urlsplit(started["authorize_url"]).query)["nonce"][0]
            respx_mock.post("https://oauth2.googleapis.com/token").mock(
                return_value=httpx.Response(
                    200,
                    json={
                        "access_token": "tok",
                        "id_token": signing_issuer.id_token(
                            issuer="https://accounts.google.com",
                            audience="test-client-id",
                            nonce=nonce,
                            claims={
                                "sub": sub,
                                "email": user_id,
                                "name": "Shadow Test",
                                "email_verified": True,
                            },
                        ),
                    },
                )
            )
            # The launcher strips /travel before forwarding; preserve the browser's scoped cookie.
            callback = client.get(
                f"/api/auth/callback/google?code=fake&state={state}",
                headers={"cookie": f"ragbits_oauth_state={client.cookies.get('rb2.oauth_state')}"},
                follow_redirects=False,
            )
            assert callback.status_code == 302

            by_path = {
                c.split("Path=")[1].split(";")[0]: c
                for c in callback.headers.get_list("set-cookie")
                if "session_id=" in c
            }
            # The scoped cookie carries the new session...
            assert "/travel" in by_path and "session_id=;" not in by_path["/travel"]
            # ...and the root one is expired in the same response, so it cannot outlive this login.
            assert "/" in by_path, f"the legacy root cookie was not cleared: {by_path}"
            assert "session_id=;" in by_path["/"] or "Max-Age=0" in by_path["/"]


def test_logout_clears_the_legacy_root_cookie_alongside_the_scoped_one(monkeypatch, tenant, db_conn):
    """Sessions issued before path scoping were set at `/`; a scoped-only delete would leave that
    legacy cookie behind to shadow the next sign-in. Logout must expire the cookie at both paths —
    and at exactly one path when the server owns its origin, where the two would be the same."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("BASE_URL", "http://127.0.0.1:8000/trip-concierge")
    app = build_fastapi_app(
        adapters={}, db=db_conn, extensions={**resolve_extensions(), "web": WebChannel().extension()}
    )
    with TestClient(app) as client:
        response = client.post("/api/auth/logout")
        assert response.status_code == 200
        cookies = response.headers.get_list("set-cookie")
        assert sorted(c.split("Path=")[1].split(";")[0] for c in cookies if "session_id=" in c) == [
            "/",
            "/trip-concierge",
        ]

    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    with TestClient(app) as client:
        response = client.post("/api/auth/logout")
        assert response.status_code == 200
        cookies = [c for c in response.headers.get_list("set-cookie") if "session_id=" in c]
        assert len(cookies) == 1 and "Path=/;" in cookies[0] + ";"


# --- RAGBITS_AUTH_DISABLED must actually disable auth -------------------------------------------------
#
# The flag made `get_principal` hand every request a dev principal, so the API was open — but the UI
# stayed locked behind a sign-in screen it could never get past. TWO independent gates read auth
# state and neither consulted the flag: `ChatWidget` renders `SignInGate` when `/api/config` reports
# `authentication.enabled`, and `SignInGate` shows its login screen whenever `/api/auth/user` 401s.
# With Google configured, both said "sign in" while the server had already stopped asking
# .


@pytest.fixture
def disabled_auth_client(monkeypatch, tenant, db_conn):
    """Auth *configured* (real Google credentials present) but disabled by the flag — the exact
    combination that broke: with no credentials at all the UI never gated in the first place."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_USER_ID", "dev")
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    app = build_fastapi_app(
        adapters={}, db=db_conn, extensions={**resolve_extensions(), "web": WebChannel().extension()}
    )
    with TestClient(app) as client:
        yield client


def test_the_config_reports_auth_off_so_the_ui_does_not_gate(disabled_auth_client):
    """`ChatWidget`'s `authEnabled` comes straight from here; true meant a sign-in screen."""
    payload = disabled_auth_client.get("/api/config").json()

    assert payload["authentication"]["enabled"] is False


def test_the_current_user_is_the_dev_principal_rather_than_a_401(disabled_auth_client):
    """`SignInGate` gates on this call, so a 401 here is a login screen no login can dismiss."""
    response = disabled_auth_client.get("/api/auth/user")

    assert response.status_code == 200
    assert response.json()["user_id"] == "dev"


def test_auth_still_reports_on_when_the_flag_is_absent(app_client, monkeypatch, db_conn, tenant):
    """The flag is the only thing that turns this off — a configured server must still gate."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    app = build_fastapi_app(
        adapters={}, db=db_conn, extensions={**resolve_extensions(), "web": WebChannel().extension()}
    )

    with TestClient(app) as client:
        assert client.get("/api/config").json()["authentication"]["enabled"] is True
        assert client.get("/api/auth/user").status_code == 401


# --- the identity seam: the guarantees the provider chain has to keep (ADR 0039) -------------


def test_a_forged_bearer_token_401s_even_with_the_escape_hatch_installed(disabled_auth_client):
    """A presented-but-invalid credential must never fall through to the next provider.

    This is the whole reason ``rb2.serve.identity`` answers with a three-valued outcome rather than
    ``Principal | None``. ``disabled_auth_client`` has ``RAGBITS_AUTH_DISABLED`` set, so
    ``NoAuthProvider`` sits at the end of the chain handing out a dev principal to anyone who asks.
    A request carrying a **forged** embed token must still be refused: the embed provider
    recognized the credential's shape, could not verify it, and that has to end the walk.

    Get this wrong — collapse "absent" and "rejected" into one falsy value — and a forger is
    quietly upgraded to the dev principal, which under the escape hatch owns everything.
    """
    forged = {"Authorization": "Bearer not-a-real-token.aaaa"}

    assert disabled_auth_client.get("/api/conversations", headers=forged).status_code == 401
    # ...while presenting nothing at all still gets the dev principal, or the test proves nothing.
    assert disabled_auth_client.get("/api/conversations").status_code == 200


def test_a_tampered_embed_token_401s_rather_than_falling_through(disabled_auth_client, monkeypatch):
    """The same rule against a token that is *almost* right: this server's own secret, a real user,
    a payload the widget would send — and one byte of the signature flipped in transit."""
    monkeypatch.setenv("EMBED_SIGNING_SECRET", "the-real-secret")
    body, _, signature = mint_embed_token(user_id="someone", tenant_key="someone", secret="the-real-secret").partition(
        "."
    )
    flipped = ("B" if signature[0] == "A" else "A") + signature[1:]
    assert flipped != signature

    assert (
        disabled_auth_client.get(
            "/api/conversations", headers={"Authorization": f"Bearer {body}.{flipped}"}
        ).status_code
        == 401
    )
    # ...and the untouched token is genuinely good, or the assertion above proves only that some
    # unrelated thing about the request was wrong.
    assert (
        disabled_auth_client.get(
            "/api/conversations", headers={"Authorization": f"Bearer {body}.{signature}"}
        ).status_code
        == 200
    )


def test_the_escape_hatch_refuses_to_boot_on_a_reachable_http_origin(monkeypatch, db_conn, tenant):
    """``RAGBITS_AUTH_DISABLED`` on a non-localhost ``http://`` origin is a boot error, not a warning.

    That combination is a deployment a browser can reach, accepting every request as a synthetic
    administrator. It used to log a line and carry on; the boot is the last moment an operator is
    still listening.
    """
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("BASE_URL", "http://staging.internal:8100")

    with pytest.raises(RuntimeError, match="RAGBITS_AUTH_DISABLED"):
        build_fastapi_app(adapters={}, db=db_conn, extensions={**resolve_extensions(), "web": WebChannel().extension()})

    # The same flag on a localhost origin is the supported local-dev case and must still work.
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    build_fastapi_app(adapters={}, db=db_conn, extensions={**resolve_extensions(), "web": WebChannel().extension()})


def test_two_identity_extensions_are_a_boot_error_naming_both(db_conn):
    """Provider precedence decides which credential authenticates a request, and the extension
    system orders everything else alphabetically — the wrong tiebreak for a security property.
    Rather than pick silently, refuse the boot."""
    from rb2.serve.identity import IdentityContribution  # noqa: I001
    from rb2.core.extension import Extension

    def _contribution() -> IdentityContribution:
        return IdentityContribution(providers=())

    rival = Extension(id="rival_auth", identity=_contribution)

    with pytest.raises(ValueError, match="auth, rival_auth"):
        build_fastapi_app(
            adapters={},
            db=db_conn,
            extensions={"auth": auth_extension(), "rival_auth": rival},
        )


def test_a_provider_returning_something_else_is_refused_not_skipped(disabled_auth_client):
    """A `match` with no matching case falls through silently, and that is the one remaining way
    the three-valued outcome could be defeated: a provider returning `None` — exactly the shape
    `IdentityOutcome` exists to outlaw — would match nothing, the walk would continue, and the
    no-auth hatch waiting at the end would hand the caller a dev principal.

    So an unrecognized outcome is an error, not a skip. Uses the escape-hatch client on purpose:
    that is the configuration where falling through is a privilege escalation rather than a 401.
    """

    class _Broken:
        async def resolve(self, request):
            return None  # a provider written against the old `Principal | None` contract

    app = disabled_auth_client.app
    original = app.state.identity_providers
    app.state.identity_providers = [_Broken(), *original]
    try:
        with pytest.raises(TypeError, match="not an IdentityOutcome"):
            disabled_auth_client.get("/api/conversations")
    finally:
        app.state.identity_providers = original

    # ...and with the broken provider gone, the hatch still works as before.
    assert disabled_auth_client.get("/api/conversations").status_code == 200


def test_app_use_auth_is_how_sign_in_gets_configured(monkeypatch, db_conn, tenant):
    """`app.use(auth(...))` is the only way to configure sign-in other than the environment.

    `RagbitsApp.set_auth` and `build_fastapi_app(auth_config=...)` are gone, so core
    has no auth-shaped parameter at all — which is the point of the seam, and also means the
    replacement path needs a test of its own rather than inheriting the old one's coverage.
    """
    from rb2.auth import AuthConfig, auth
    from rb2.auth_google import GoogleOAuth2Provider

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    # Deliberately absent from the environment: if the explicit config were ignored, the extension
    # would fall back to env autodetection, find nothing, and report auth off.
    for var in SIGN_IN_ENV:
        monkeypatch.delenv(var, raising=False)

    configured = AuthConfig(
        provider=GoogleOAuth2Provider,
        client_id="explicit-client-id",
        client_secret="explicit-secret",
        redirect_uri="http://localhost:8100/api/auth/callback/google",
    )
    app = build_fastapi_app(
        adapters={}, db=db_conn, extensions={"auth": auth(auth_config=configured), "web": WebChannel().extension()}
    )
    with TestClient(app) as client:
        assert client.get("/api/config").json()["authentication"] == {
            "enabled": True,
            # `providers` is the shape a client should read; `auth_types` and `oauth2_providers`
            # are derived from the same registry and kept for the clients that already parse them.
            "providers": [{"name": "google", "display_name": "Google", "kind": "redirect"}],
            "auth_types": ["oauth2"],
            "oauth2_providers": ["google"],
            # A config that declares no roles still offers the one this package defines itself.
            "roles": ["admin"],
        }
        # ...and the config that reached app.state is the one handed over, not one from the env.
        assert app.state.auth_config.client_id == "explicit-client-id"
        # The authorize URL is built from it, which is what "configured" has to mean in practice.
        assert "explicit-client-id" in client.get("/api/auth/authorize/google").json()["authorize_url"]


def test_without_an_explicit_config_the_extension_reads_the_environment(monkeypatch, db_conn, tenant):
    """The zero-argument entry-point factory still autodetects, so installing the package is enough."""
    from rb2.auth import extension as auth_extension

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "from-the-environment")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "env-secret")
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")

    app = build_fastapi_app(
        adapters={}, db=db_conn, extensions={"auth": auth_extension(), "web": WebChannel().extension()}
    )
    with TestClient(app) as client:
        assert client.get("/api/config").json()["authentication"]["enabled"] is True
        assert app.state.auth_config.client_id == "from-the-environment"


def test_a_second_identity_extension_describes_its_own_sign_in(monkeypatch, db_conn, tenant):
    """`/api/config`'s `authentication` block belongs to whoever contributes identity.

    Core used to build it from `app.state.auth_config` and `provider.name` — an `AuthConfig`'s
    shape, which is `rb2.auth`'s alone. Any other identity extension could therefore contribute
    working providers and *still* be reported as "no sign-in available", leaving `SignInGate` with
    nothing to render on a server that authenticates people perfectly well. It is published now
    (`rb2.serve.identity.sign_in_description`), so the extension that runs the flow is the one that
    describes it, and core serializes what it finds.

    The extension here has no `AuthConfig` anywhere in it, which is the point.
    """
    from contextlib import asynccontextmanager

    from rb2.core.extension import Extension
    from rb2.serve.identity import Absent, IdentityContribution, Principal, Resolved

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)

    class _SamlProvider:
        async def resolve(self, request):
            user = request.headers.get("x-saml-subject")
            return Resolved(Principal(user_id=user, tenant_key=tenant)) if user else Absent()

    @asynccontextmanager
    async def _lifespan(app):
        app.state.authentication = {"enabled": True, "auth_types": ["saml"], "oauth2_providers": []}
        yield

    saml = Extension(
        id="saml",
        lifespan=_lifespan,
        identity=lambda: IdentityContribution(providers=(_SamlProvider(),)),
    )
    app = build_fastapi_app(adapters={}, db=db_conn, extensions={"saml": saml, "web": WebChannel().extension()})
    with TestClient(app) as client:
        assert client.get("/api/config").json()["authentication"] == {
            "enabled": True,
            "auth_types": ["saml"],
            "oauth2_providers": [],
        }
        # ...and it is genuinely authenticating, not merely claiming to.
        assert client.get("/api/conversations", headers={"x-saml-subject": "alice"}).status_code == 200
        assert client.get("/api/conversations").status_code == 401


def test_an_identity_extension_with_no_sign_in_flow_says_so(monkeypatch, db_conn, tenant):
    """The other half: contributing identity and offering a sign-in flow are different claims.

    An extension that only *verifies* a credential it was handed — an embed token, a fronting
    proxy's assertion — has no login screen to send a browser to. Publishing nothing gets the
    honest default rather than a screen with no flow behind it.
    """
    from rb2.core.extension import Extension
    from rb2.serve.identity import Absent, IdentityContribution, Principal, Resolved

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)

    class _HeaderProvider:
        async def resolve(self, request):
            user = request.headers.get("x-forwarded-user")
            return Resolved(Principal(user_id=user, tenant_key=tenant)) if user else Absent()

    proxy_auth = Extension(id="proxy_auth", identity=lambda: IdentityContribution(providers=(_HeaderProvider(),)))
    # `/api/config` is the web channel's route (ADR 0034), so a pinned set has to include it.
    app = build_fastapi_app(
        adapters={}, db=db_conn, extensions={"proxy_auth": proxy_auth, "web": WebChannel().extension()}
    )
    with TestClient(app) as client:
        assert client.get("/api/conversations", headers={"x-forwarded-user": "alice"}).status_code == 200
        assert client.get("/api/config").json()["authentication"] == {
            "enabled": False,
            "auth_types": [],
            "oauth2_providers": [],
        }


def test_the_escape_hatch_overrides_a_published_sign_in_description(monkeypatch, db_conn, tenant):
    """Under the no-auth hatch every request is already the dev principal, so a client told auth is
    on would render a sign-in screen that cannot change the answer — an app you can neither use nor
    sign into. The hatch is core's, so the override is core's, whatever the extension published."""
    from contextlib import asynccontextmanager

    from rb2.core.extension import Extension
    from rb2.serve.identity import IdentityContribution

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")

    @asynccontextmanager
    async def _lifespan(app):
        app.state.authentication = {"enabled": True, "auth_types": ["saml"], "oauth2_providers": []}
        yield

    saml = Extension(id="saml", lifespan=_lifespan, identity=lambda: IdentityContribution(providers=()))
    app = build_fastapi_app(adapters={}, db=db_conn, extensions={"saml": saml, "web": WebChannel().extension()})
    with TestClient(app) as client:
        assert client.get("/api/config").json()["authentication"]["enabled"] is False


# ----------------------------------------------------------------------------
# Creating a user from the console: POST /api/auth/admin/users
# ----------------------------------------------------------------------------


@pytest.fixture
def provisioning_client(monkeypatch, tenant, db_conn):
    """An app with a sign-in provider and a declared role vocabulary.

    Distinct from ``app_client``, which deliberately strips Google credentials: pre-provisioning is
    a grant claimed at a future sign-in, so it is only meaningful on a project that serves one.
    """
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("EMBED_SIGNING_SECRET", "test-embed-secret")
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setenv("BASE_URL", "https://example.test")
    # Off a local origin the CORS allowlist is the operator's to state (ADR 0052).
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "https://example.test")
    monkeypatch.setenv("AUTH_ROLES", "reviewer")
    for var in ("GGG_URL", "GGG_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    app = build_fastapi_app(
        adapters={}, db=db_conn, extensions={**resolve_extensions(), "web": WebChannel().extension()}
    )
    with TestClient(app) as client:
        yield client


@pytest.fixture
def address(request):
    """A distinct address per test. ``db_conn`` is session-scoped, so a directory row written by one
    test is still there for the next — and pre-creating an address twice is a 409 by design."""
    return f"{request.node.name.replace('_', '-')[:60]}@example.com"


def _create(client, launcher, address, **body):
    payload = {"email": address, "name": "Ada Lovelace", "roles": [], "provider": "google"}
    payload.update(body)
    return client.post("/api/auth/admin/users", headers=launcher.headers(SCOPE_ADMIN), json=payload)


def test_creating_a_user_requires_a_launcher_admin_token(provisioning_client, address):
    response = provisioning_client.post(
        "/api/auth/admin/users",
        json={"email": address, "name": "Ada", "roles": [], "provider": "google"},
    )
    assert response.status_code == 401


def test_creating_a_user_returns_a_pending_directory_row(provisioning_client, launcher, address):
    response = _create(provisioning_client, launcher, address, roles=["admin"])
    assert response.status_code == 201
    created = response.json()
    assert created["pending"] is True
    assert created["roles"] == ["admin"]
    assert created["email"] == address
    assert created["email_verified"] is False

    listed = provisioning_client.get("/api/auth/admin/users", headers=launcher.headers(SCOPE_ADMIN))
    assert any(user["user_id"] == created["user_id"] and user["pending"] for user in listed.json())


def test_a_created_user_is_editable_through_the_existing_patch_route(provisioning_client, launcher, address):
    """The id a create hands back has to survive the launcher's path check (`[A-Za-z0-9_.-@]`
    since ADR 0069 — the id is an address now), or the console would list a row it could never
    edit."""
    created = _create(provisioning_client, launcher, address).json()
    assert all(char.isalnum() or char in "_-.@" for char in created["user_id"])
    updated = provisioning_client.patch(
        f"/api/auth/admin/users/{created['user_id']}",
        headers=launcher.headers(SCOPE_ADMIN),
        json={"roles": ["admin"], "disabled": False},
    )
    assert updated.status_code == 200
    assert updated.json()["roles"] == ["admin"]


def test_creating_the_same_address_twice_is_a_conflict(provisioning_client, launcher, address):
    assert _create(provisioning_client, launcher, address).status_code == 201
    conflict = _create(provisioning_client, launcher, address.upper())
    assert conflict.status_code == 409


def test_an_undeclared_role_is_refused(provisioning_client, launcher, address):
    refused = _create(provisioning_client, launcher, address, roles=["wizard"])
    assert refused.status_code == 422
    assert "wizard" in refused.json()["detail"]


def test_a_declared_role_is_accepted(provisioning_client, launcher, address):
    accepted = _create(provisioning_client, launcher, address, roles=["reviewer", "admin"])
    assert accepted.status_code == 201
    assert accepted.json()["roles"] == ["admin", "reviewer"]


def test_a_provider_the_project_does_not_serve_is_refused(provisioning_client, launcher, address):
    """The seam a local-credential provider fills in: refused because nothing here could ever
    authenticate that row, not because the shape is wrong."""
    refused = _create(provisioning_client, launcher, address, provider="password")
    assert refused.status_code == 422
    assert "password" in refused.json()["detail"]


def test_creating_a_user_is_refused_when_the_project_serves_no_sign_in(app_client, launcher, address):
    refused = _create(app_client, launcher, address)
    assert refused.status_code == 422


@pytest.mark.parametrize("email", ["", "   ", "not-an-address", "a" * 310 + "@example.com"])
def test_a_malformed_address_is_refused(provisioning_client, launcher, email):
    assert _create(provisioning_client, launcher, email).status_code == 422


@pytest.mark.parametrize("name", ["", "   ", "n" * 201])
def test_a_malformed_name_is_refused(provisioning_client, launcher, address, name):
    assert _create(provisioning_client, launcher, address, name=name).status_code == 422


def test_an_undeclared_role_already_held_stays_editable(provisioning_client, launcher, db_conn, address):
    """A project that assigned roles through this API before declaring any must not have its users
    frozen: the admin toggle would be un-saveable while the legacy role rode along in the payload."""
    import asyncio

    store = AuthSessionStore(db_conn)
    legacy = asyncio.run(store.upsert_user(email="grace@example.com", name="Grace")).user_id
    asyncio.run(store.update_user_access(legacy, roles=["wizard"], disabled=False))

    updated = provisioning_client.patch(
        f"/api/auth/admin/users/{legacy}",
        headers=launcher.headers(SCOPE_ADMIN),
        json={"roles": ["wizard", "admin"], "disabled": False},
    )
    assert updated.status_code == 200
    assert updated.json()["roles"] == ["admin", "wizard"]

    # But it cannot be handed to somebody new.
    assert _create(provisioning_client, launcher, address, roles=["wizard"]).status_code == 422


def test_the_declared_roles_reach_the_console_through_api_config(provisioning_client):
    published = provisioning_client.get("/api/config").json()
    assert published["authentication"]["roles"] == ["admin", "reviewer"]
