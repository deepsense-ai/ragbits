"""The Slack connection: the panel's Connect runs Slack's OAuth v2 consent for a user token through
the connections extension (ADR 0177), who consented is read from ``oauth.v2.access`` and their
address from ``users.info``, the identity seam records the link (and owns the refusals), the user
token is stored for the agent's Slack tools, and Disconnect forgets the link too. The connection is
restricted: only a caller holding ``connections:slack`` (ADR 0143) reaches Slack's consent.

End to end through the real connections router and the real rb2-auth directory, so what is pinned
is the whole path a person clicks through — with Slack's Web API mocked."""

from __future__ import annotations

import asyncio
import uuid
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from launcher_credential import signed_user_headers
from rb2.auth import auth as auth_extension
from rb2.auth.session_store import AuthSessionStore
from rb2.auth.tables import ADDRESSES, IDENTITIES, USERS
from rb2.connections import connections
from rb2.connections.store import ConnectionGrantStore, GrantRevoked
from rb2.core.identity import Absent, Resolved
from rb2.connections.store import ConnectionGrantStore
from rb2.permissions import extension as permissions_extension
from rb2.serve.app import build_fastapi_app
from rb2.slack import SlackAccountLink, declare_connection, slack
from rb2.slack.account_link import SLACK_AUTHORIZE_URL
from rb2.slack.web_api import SLACK_API_URL
from test_slack_channel import FakeSlackClient

EMBED_SECRET = "test-link-embed-secret"
TEAM = "T-link"
GATE = "connections:slack"
CLIENT = {"client_id": "slack-client-id", "client_secret": "slack-client-secret"}


def _declarations() -> Declarations:
    """The scope catalog the app registers — the link's derived scope among it (ADR 0143)."""
    conns = connections()
    declare_connection(conns, **CLIENT)
    return Declarations.build(scopes=conns.scopes())


@pytest.fixture
def link_env(monkeypatch):
    monkeypatch.setenv("EMBED_SIGNING_SECRET", EMBED_SECRET)
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "http://localhost:5173")
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET", raising=False)


@pytest.fixture
def link_app(db_conn, link_env, request):
    conns = connections()
    link = declare_connection(conns, **CLIENT)
    app = build_fastapi_app(
        adapters={},
        db=db_conn,
        extensions={
            "auth": auth_extension(),
            "connections": conns,
            "permissions": permissions_extension(declarations=_declarations()),
            "slack": slack(
                signing_secret="sig",
                bot_token="xoxb-test",
                team_id=TEAM,
                public_url=getattr(request, "param", None),
                callback_on_public_url=bool(getattr(request, "param", None)),
                client_factory=lambda token: FakeSlackClient(),
            ),
        },
    )
    with TestClient(app) as client:
        yield client, app, link


@pytest.fixture
def account(db_conn):
    """A signed-in person of this project, granted the link's scope, with the bearer they present."""
    store = AuthSessionStore(db_conn)
    email = f"link-{uuid.uuid4().hex[:8]}@example.com"
    resolved = asyncio.run(store.upsert_user(email=email, name="Linker", email_verified=True))
    asyncio.run(
        PermissionStore(db_conn, _declarations()).aset_user_scopes(resolved.tenant_key, resolved.user_id, [GATE], [])
    )
    headers = signed_user_headers(resolved.user_id, resolved.tenant_key)
    yield {
        "user_id": resolved.user_id,
        "tenant": resolved.tenant_key,
        "email": email,
        "headers": headers,
    }
    with db_conn.write_sync("auth") as txn:
        for key, row in txn.prefix(IDENTITIES, "slack"):
            if row.get("user_id") == resolved.user_id:
                txn.delete(IDENTITIES, key)
        txn.delete(USERS, (resolved.user_id,))
        txn.delete(ADDRESSES, (email,))
    scope_key = SlackAccountLink(**CLIENT).scope_key_for(user_id=resolved.user_id, tenant_id=resolved.tenant_key)
    asyncio.run(ConnectionGrantStore(db_conn).delete_grant(scope_key, "slack"))
    asyncio.run(
        PermissionStore(db_conn, _declarations()).aset_user_scopes(resolved.tenant_key, resolved.user_id, [], [])
    )


def _slack(*, team: str = TEAM, user: str = "U-alice", email: str, verified: bool = True, scope: str | None = None):
    """What Slack answers: the code exchange (a rotating user token) and ``users.info``."""
    scopes = scope if scope is not None else ",".join(SlackAccountLink(**CLIENT).user_scopes)
    return {
        "exchange": {
            "ok": True,
            "app_id": "A1",
            "authed_user": {
                "id": user,
                "scope": scopes,
                "access_token": "xoxe.xoxp-user",
                "token_type": "user",
                "refresh_token": "xoxe-1-refresh",
                "expires_in": 43200,
            },
            "team": {"id": team, "name": "Acme"},
        },
        "users.info": {
            "ok": True,
            "user": {"id": user, "is_email_confirmed": verified, "profile": {"email": email}},
        },
    }


def _consent(
    client,
    headers,
    *,
    slack: dict,
    token_ok: bool = True,
    redirect_uri="http://localhost:8100/api/connections/callback",
):
    """Authorize, then come back from Slack: the Web API answers as told. Returns the callback
    response and the respx router, so a test can ask what was called."""
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{SLACK_API_URL}/oauth.v2.access").mock(
            return_value=httpx.Response(
                200, json=slack["exchange"] if token_ok else {"ok": False, "error": "invalid_code"}
            )
        )
        mock.post(f"{SLACK_API_URL}/users.info").mock(return_value=httpx.Response(200, json=slack["users.info"]))
        revoke = mock.post(f"{SLACK_API_URL}/auth.revoke").mock(
            return_value=httpx.Response(200, json={"ok": True, "revoked": True})
        )
        authorize = client.get(
            "/api/connections/slack/authorize", params={"return_to": "http://localhost:5173/"}, headers=headers
        )
        assert authorize.status_code == 200, authorize.text
        url, state = authorize.json()["authorize_url"], authorize.json()["state"]
        assert url.startswith(SLACK_AUTHORIZE_URL)
        assert (
            f"team={TEAM}" in url
            and "user_scope=users%3Aread%2Cusers%3Aread.email%2Csearch%3Aread" in url
            and parse_qs(urlparse(url).query)["redirect_uri"] == [redirect_uri]
        )
        callback = client.get(f"/api/connections/callback?code=fake-code&state={state}")
        exchange = mock.calls[0].request
        assert parse_qs(exchange.content.decode())["redirect_uri"] == [redirect_uri]
        callback.revoked = revoke.called
        return callback


def _runtime_outcome(app, subject: str):
    return asyncio.run(app.state.runtime.principal_for_identity("slack", subject))


def test_a_grant_that_cannot_be_stored_leaves_no_link_and_gives_the_token_back(link_app, account, monkeypatch):
    client, app, _ = link_app

    async def fail(*args, **kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(ConnectionGrantStore, "upsert_grant", fail)
    callback = _consent(client, account["headers"], slack=_slack(email=account["email"]))

    assert "window.close()" not in callback.text
    assert callback.revoked
    assert not isinstance(_runtime_outcome(app, f"{TEAM}:U-alice"), Resolved)


def test_a_reconnect_whose_grant_cannot_be_stored_keeps_the_link_it_had(link_app, account, monkeypatch):
    client, app, _ = link_app
    _consent(client, account["headers"], slack=_slack(email=account["email"]))

    async def fail(*args, **kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(ConnectionGrantStore, "upsert_grant", fail)
    callback = _consent(client, account["headers"], slack=_slack(email=account["email"]))

    assert callback.revoked
    assert isinstance(_runtime_outcome(app, f"{TEAM}:U-alice"), Resolved)


def test_the_token_is_given_back_even_when_the_link_cannot_be_undone(link_app, account, monkeypatch):
    client, app, _ = link_app

    async def fail(*args, **kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(ConnectionGrantStore, "upsert_grant", fail)
    monkeypatch.setattr(app.state.runtime, "unlink_identity", fail)
    callback = _consent(client, account["headers"], slack=_slack(email=account["email"]))

    assert "window.close()" not in callback.text
    assert callback.revoked


def test_connecting_links_the_slack_user_to_the_signed_in_account_and_disconnecting_forgets_it(
    link_app, account, db_conn
):
    client, app, link = link_app
    callback = _consent(client, account["headers"], slack=_slack(email=account["email"]))
    assert callback.status_code == 200
    assert "window.close()" in callback.text, callback.text
    scope_key = link.scope_key_for(user_id=account["user_id"], tenant_id=account["tenant"])
    grant = asyncio.run(ConnectionGrantStore(db_conn).get_grant(scope_key, "slack"))
    assert grant.credential_data["access_token"] == "xoxe.xoxp-user"
    assert grant.credential_data["refresh_token"] == "xoxe-1-refresh"
    assert (grant.credential_data["team_id"], grant.credential_data["slack_user_id"]) == (TEAM, "U-alice")
    assert grant.expires_at is not None

    outcome = _runtime_outcome(app, f"{TEAM}:U-alice")
    assert isinstance(outcome, Resolved)
    assert outcome.principal.user_id == account["user_id"]
    # The scope the link gated on is the one every message will be held to.
    assert GATE in asyncio.run(app.state.runtime.held_scopes(outcome.principal))
    listed = client.get("/api/connections", headers=account["headers"]).json()["connections"]
    (slack,) = [c for c in listed if c["id"] == "slack"]
    assert slack["connected"] is True and slack["authorized"] is True

    assert client.request("DELETE", "/api/connections/slack", headers=account["headers"]).json() == {"success": True}
    assert _runtime_outcome(app, f"{TEAM}:U-alice") == Absent()
    assert asyncio.run(ConnectionGrantStore(db_conn).get_grant(scope_key, "slack")) is None


def test_another_workspace_is_refused_with_the_reason_and_nothing_is_recorded(link_app, account, db_conn):
    client, app, link = link_app
    callback = _consent(client, account["headers"], slack=_slack(team="T-other", email=account["email"]))
    assert callback.status_code == 200
    assert "different workspace" in callback.text
    assert callback.revoked, "a token the connection will not keep is given back to Slack"
    assert "window.close()" not in callback.text
    assert _runtime_outcome(app, "T-other:U-alice") == Absent()
    scope_key = link.scope_key_for(user_id=account["user_id"], tenant_id=account["tenant"])
    assert asyncio.run(ConnectionGrantStore(db_conn).get_grant(scope_key, "slack")) is None


def test_the_identity_seams_refusal_reaches_the_popup_verbatim(link_app, account, db_conn):
    """The e-mail rule is rb2-auth's (ADR 0186); the connector only relays what it was told."""
    client, app, link = link_app
    callback = _consent(client, account["headers"], slack=_slack(email="someone.else@example.com"))
    assert "not one of the addresses on your account" in callback.text
    assert callback.revoked
    assert _runtime_outcome(app, f"{TEAM}:U-alice") == Absent()
    scope_key = link.scope_key_for(user_id=account["user_id"], tenant_id=account["tenant"])
    assert asyncio.run(ConnectionGrantStore(db_conn).get_grant(scope_key, "slack")) is None

    unverified = _consent(client, account["headers"], slack=_slack(email=account["email"], verified=False))
    assert "did not vouch for a verified e-mail" in unverified.text


def test_a_failed_code_exchange_is_a_declined_connection(link_app, account):
    client, app, _ = link_app
    callback = _consent(client, account["headers"], slack=_slack(email=account["email"]), token_ok=False)
    assert "declined" in callback.text
    assert _runtime_outcome(app, f"{TEAM}:U-alice") == Absent()


def test_a_consent_short_of_the_declared_user_scopes_is_refused_and_nothing_is_recorded(link_app, account, db_conn):
    client, app, link = link_app
    short = _slack(email=account["email"], scope="users:read,users:read.email")
    callback = _consent(client, account["headers"], slack=short)
    assert "fewer permissions" in callback.text and "search:read" in callback.text
    assert callback.revoked
    assert _runtime_outcome(app, f"{TEAM}:U-alice") == Absent()
    scope_key = link.scope_key_for(user_id=account["user_id"], tenant_id=account["tenant"])
    assert asyncio.run(ConnectionGrantStore(db_conn).get_grant(scope_key, "slack")) is None


def test_a_link_recorded_before_the_user_token_reads_disconnected_until_connected_again(link_app, account, db_conn):
    """The OpenID-only link's grant carries no token: the panel says Disconnected, and Connect
    replaces the grant with one that does."""
    client, _, link = link_app
    scope_key = link.scope_key_for(user_id=account["user_id"], tenant_id=account["tenant"])
    asyncio.run(
        ConnectionGrantStore(db_conn).upsert_grant(
            scope_key=scope_key,
            connection_id="slack",
            credential_data={"team_id": TEAM, "slack_user_id": "U-alice", "linked_at": "2026-10-01T00:00:00+00:00"},
            expires_at=None,
        )
    )
    listed = client.get("/api/connections", headers=account["headers"]).json()["connections"]
    assert [c["connected"] for c in listed if c["id"] == "slack"] == [False]

    _consent(client, account["headers"], slack=_slack(email=account["email"]))
    listed = client.get("/api/connections", headers=account["headers"]).json()["connections"]
    assert [c["connected"] for c in listed if c["id"] == "slack"] == [True]


def test_without_the_scope_an_administrator_has_not_granted_nobody_reaches_slacks_consent(link_app, account, db_conn):
    client, _, _ = link_app
    asyncio.run(
        PermissionStore(db_conn, _declarations()).aset_user_scopes(account["tenant"], account["user_id"], [], [])
    )
    response = client.get("/api/connections/slack/authorize", headers=account["headers"])
    assert response.status_code == 403
    assert GATE in response.json()["detail"]


def test_the_link_refuses_a_missing_client_at_the_call(monkeypatch):
    """No environment variable configures the link: what the main file left out is refused, named."""
    monkeypatch.setenv("SLACK_CLIENT_ID", "ignored")  # the library reads nothing from the environment
    with pytest.raises(ValueError, match="client_id"):
        declare_connection(connections(), client_secret="s")
    with pytest.raises(ValueError, match="client_secret"):
        SlackAccountLink(client_id="c", client_secret="")


def test_the_scope_key_round_trips_any_tenant_and_user_and_refuses_anything_else():
    link = SlackAccountLink(**CLIENT)
    for tenant, user in (("acme.example", "acct_1"), ("a:b", "c:d"), ("12", "34")):
        assert link.decode_scope_key(link.scope_key_for(user_id=user, tenant_id=tenant)) == (tenant, user)
    assert link.scope_key_for(user_id="", tenant_id="t") == ""
    for malformed in ("3:abcd", "2:ab", "2:ab:", "0::u", "x:ab:u", "", ":"):
        with pytest.raises(ValueError, match="not a scope key"):
            link.decode_scope_key(malformed)


@pytest.fixture(autouse=True)
def launcher_application_identity(application_launcher):
    return application_launcher


@pytest.mark.parametrize("link_app", ["https://slack.example.com/dev/"], indirect=True)
def test_the_tunnel_callback_is_used_for_consent_and_code_exchange(link_app, account):
    client, app, link = link_app
    callback = _consent(
        client,
        account["headers"],
        slack=_slack(email=account["email"]),
        redirect_uri="https://slack.example.com/dev/api/connections/callback",
    )
    assert callback.status_code == 200
    assert "window.close()" in callback.text
    assert isinstance(_runtime_outcome(app, f"{TEAM}:U-alice"), Resolved)
