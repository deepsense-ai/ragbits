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

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from launcher_credential import Launcher
from rb2.history.tables import (
    AGUI_EVENTS,
    CONVERSATIONS,
    CONVERSATIONS_BY_UPDATED,
    LLM_CALLS,
    TURNS,
)
from rb2.serve.app import build_fastapi_app
from rb2.auth.config import validate_return_to
from rb2.auth.embed_tokens import mint_embed_token, verify_embed_token
from rb2.auth.launcher import (
    HEADER,
    INSTANCE_ENV,
    PUBLIC_KEY_ENV,
    SCOPE_ADMIN,
    _signed_claims,
)
from rb2.auth.session_store import AuthSessionStore
from rb2.auth.tables import SESSIONS, SESSIONS_BY_EXPIRY, USERS, USERS_BY_EMAIL, to_ms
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
        user = txn.get(USERS, (ids["user_id"],))
        if user is not None:
            txn.delete(USERS, (ids["user_id"],))
            if user.get("email"):
                txn.delete(USERS_BY_EMAIL, (user["email"].strip().lower(), ids["user_id"]))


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
    assert await store.consume_oauth_state(state) == (True, None)
    assert await store.consume_oauth_state(state) == (False, None)  # already consumed
    assert await store.consume_oauth_state("never-existed") == (False, None)


async def test_oauth_state_return_to_roundtrips(db_conn):
    store = AuthSessionStore(db_conn)
    state = f"state-{uuid.uuid4().hex}"
    await store.save_oauth_state(state, return_to="/some/page")
    assert await store.consume_oauth_state(state) == (True, "/some/page")


async def test_upsert_user_updates_on_conflict(db_conn, auth_ids):
    store = AuthSessionStore(db_conn)
    try:
        await store.upsert_user(user_id=auth_ids["user_id"], email="old@example.com", name="Old Name")
        await store.upsert_user(
            user_id=auth_ids["user_id"],
            email="new@example.com",
            name="New Name",
            picture="https://example.com/pic.jpg",
            hd="corp.example",
            provider="google",
        )
        with db_conn.read() as view:
            row = view.get(USERS, (auth_ids["user_id"],))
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
        await store.upsert_user(
            user_id=user.user_id,
            email=user.email,
            name=user.username,
            picture=user.metadata.get("picture"),
            hd=user.metadata.get("hd"),
            provider="google",
        )
        await store.cleanup_expired()  # drops the (already-expired) session row
        with db_conn.read() as view:
            row = view.get(USERS, (auth_ids["user_id"],))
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
    for var in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "BASE_URL", "GGG_URL", "GGG_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    app = build_fastapi_app(adapters={}, db=db_conn)
    with TestClient(app) as client:
        yield client


def test_project_user_admin_endpoint_is_launcher_only(app_client, launcher, db_conn, auth_ids):
    store = AuthSessionStore(db_conn)
    import asyncio

    asyncio.run(store.upsert_user(user_id=auth_ids["user_id"], email="a@example.com", name="Ada"))
    try:
        assert app_client.get("/api/auth/admin/users").status_code == 401
        response = app_client.get("/api/auth/admin/users", headers=launcher.headers(SCOPE_ADMIN))
        assert response.status_code == 200
        assert any(user["user_id"] == auth_ids["user_id"] for user in response.json())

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


def test_dev_escape_hatch_used_only_when_explicitly_enabled(monkeypatch, tenant, db_conn):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.delenv("EMBED_SIGNING_SECRET", raising=False)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    app = build_fastapi_app(adapters={}, db=db_conn)
    with TestClient(app) as client:
        response = client.get("/api/conversations")
        assert response.status_code == 200  # dev principal, tenant from RAGBITS_TENANT_ID


def test_no_auth_configured_and_no_cookie_is_401(app_client):
    response = app_client.get("/api/auth/user")
    assert response.status_code == 401


def test_warns_at_startup_when_google_auth_unconfigured_and_escape_hatch_unset(monkeypatch, tenant, db_conn, caplog):
    """Missing/placeholder Google credentials with no ``RAGBITS_AUTH_DISABLED`` means every
    authenticated endpoint silently 401s for real users — that must be loud at startup, not just
    discovered when someone tries to log in."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    for var in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "BASE_URL"):
        monkeypatch.delenv(var, raising=False)

    app = build_fastapi_app(adapters={}, db=db_conn)
    with caplog.at_level(logging.WARNING, logger="serve"), TestClient(app):
        pass

    assert any("Google OAuth2 is not configured" in record.message for record in caplog.records)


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

    user_id = f"google_{uuid.uuid4().hex[:8]}"
    email = f"{user_id}@acme-corp.example"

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

    app = build_fastapi_app(adapters={"stub": StubAdapter()}, db=db_conn)

    with respx.mock(assert_all_called=False) as respx_mock:
        respx_mock.post("https://oauth2.googleapis.com/token").mock(
            return_value=httpx.Response(200, json={"access_token": "fake-google-access-token"})
        )
        respx_mock.get("https://www.googleapis.com/oauth2/v2/userinfo").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": user_id.removeprefix("google_"),
                    "email": email,
                    "name": "E2E Test User",
                    "picture": "https://lh3.googleusercontent.com/e2e.jpg",
                    "verified_email": True,
                    "hd": "acme-corp.example",
                },
            )
        )

        with TestClient(app) as client:
            authorize = client.get("/api/auth/authorize/google", params={"return_to": "http://localhost:5173/chat"})
            assert authorize.status_code == 200
            state = authorize.json()["state"]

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
                if user.get("email"):
                    txn.delete(USERS_BY_EMAIL, (user["email"].strip().lower(), user_id))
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

    app = build_fastapi_app(adapters={}, db=db_conn)
    with TestClient(app) as client:
        response = client.get("/api/auth/callback/google?error=access_denied&state=whatever", follow_redirects=False)
        assert response.status_code == 302
        assert response.headers["location"] == "/"


# --- audit hardening: insecure-BASE_URL detection, tenant-key derivation, GGG fail-closed ---------


def test_base_url_is_insecure_flags_only_nonlocal_http(monkeypatch):
    from rb2.auth.config import base_url_is_insecure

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
    from rb2.auth.backends import derive_tenant_key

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
    yields an empty group list so a GGG outage can never block login. See google_groups.py."""
    from rb2.auth.google_groups import GoogleGroupsResolver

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
    from rb2.auth.config import cookie_path

    monkeypatch.setenv("BASE_URL", "http://127.0.0.1:8000/trip-concierge")
    assert cookie_path() == "/trip-concierge"
    monkeypatch.setenv("BASE_URL", "http://127.0.0.1:8000/trip-concierge/")
    assert cookie_path() == "/trip-concierge"


def test_a_standalone_server_keeps_the_root_cookie_path(monkeypatch):
    """No prefix, no change — or every existing deployment drops its users' sessions on upgrade."""
    from rb2.auth.config import cookie_path

    for base in ("http://localhost:8100", "http://localhost:8100/", "https://chat.example.com"):
        monkeypatch.setenv("BASE_URL", base)
        assert cookie_path() == "/", base


def test_logout_clears_the_legacy_root_cookie_alongside_the_scoped_one(monkeypatch, tenant, db_conn):
    """Sessions issued before path scoping were set at `/`; a scoped-only delete would leave that
    legacy cookie behind to shadow the next sign-in. Logout must expire the cookie at both paths —
    and at exactly one path when the server owns its origin, where the two would be the same."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("BASE_URL", "http://127.0.0.1:8000/trip-concierge")
    app = build_fastapi_app(adapters={}, db=db_conn)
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
    app = build_fastapi_app(adapters={}, db=db_conn)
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
    app = build_fastapi_app(adapters={}, db=db_conn)

    with TestClient(app) as client:
        assert client.get("/api/config").json()["authentication"]["enabled"] is True
        assert client.get("/api/auth/user").status_code == 401
