"""The MCP channel (ADR 0265), service account keys (ADR 0266) and the project's OAuth authorization
server (ADR 0267), end to end over HTTP.

What is worth pinning: nobody reaches a tool without a credential the identity seam resolves, and the
challenge says where to get one; a person's token comes only from their consent, through PKCE, and opens
only the endpoint it was issued for; a refresh token works once; a service account key is minted from
the console, shown once, opens only its own endpoint, and stops when revoked or when its account is
disabled; and a tool's scope hides it from a caller who does not hold it.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import secrets
import uuid
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from rb2.auth import auth
from rb2.auth.session_store import AuthSessionStore
from rb2.ext import Principal
from rb2.ext.tools import annotate_tool
from rb2.mcp import McpResource, mcp
from rb2.serve.app import build_fastapi_app
from rb2.serve.channel_console import SCOPE_CHANNELS_MANAGE, SCOPE_CHANNELS_READ

BASE = "http://testserver"
RESOURCE = f"{BASE}/mcp"
REDIRECT = "http://127.0.0.1:33418/callback"
ACCEPT = {"Accept": "application/json, text/event-stream"}


async def lookup_flights(origin: str, destination: str) -> list[str]:
    """Find flights between two airports.

    Args:
        origin: Where from.
        destination: Where to.
    """
    return [f"{origin}-{destination}-1"]


async def whoami(principal: Principal) -> dict:
    """Who is calling."""
    return {"user_id": principal.user_id, "kind": principal.kind}


@annotate_tool(scope="flights-admin", destructive=True)
async def cancel_everything() -> str:
    """Cancel every booking."""
    return "cancelled"


async def broken() -> str:
    """Always fails."""
    raise RuntimeError("secret https://upstream/?key=abc")


@pytest.fixture
def env(monkeypatch, tenant):
    monkeypatch.setenv("BASE_URL", BASE)
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "")
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)


def _app(db_conn, *, authorization_server: bool = True, **channel):
    channel.setdefault("tools", [lookup_flights, whoami, cancel_everything, broken])
    channel.setdefault(
        "resources",
        [McpResource("travel://policy", "Travel policy", read="Economy only.", mime_type="text/markdown")],
    )
    return build_fastapi_app(
        adapters={},
        db=db_conn,
        extensions={"auth": auth(authorization_server=authorization_server), "mcp": mcp(**channel)},
    )


@pytest.fixture
def person(db_conn, application_launcher):
    """A signed-up person and the launcher headers that say this browser is them."""
    email = f"ada-{uuid.uuid4().hex[:8]}@example.com"
    user = asyncio.run(AuthSessionStore(db_conn).upsert_user(email=email, name="Ada", email_verified=True))
    headers = application_launcher.application_headers(
        {
            "user_id": user.user_id,
            "tenant_key": user.tenant_key,
            "session_id": "",
            "email": email,
            "email_verified": True,
            "permissions": {"allow": [], "deny": []},
        }
    )
    return user, headers


def _rpc(client: TestClient, method: str, params: dict | None = None, *, token: str | None = None):
    headers = {**ACCEPT, "Authorization": f"Bearer {token}"} if token else dict(ACCEPT)
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    response = client.post("/mcp", json=body, headers=headers)
    if response.status_code != 200:  # noqa: PLR2004
        return response, None
    text = response.text
    if response.headers["content-type"].startswith("text/event-stream"):
        text = next(line[len("data:") :].strip() for line in text.splitlines() if line.startswith("data:"))
    return response, json.loads(text)


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _register(client: TestClient) -> str:
    response = client.post("/oauth/register", json={"client_name": "Test IDE", "redirect_uris": [REDIRECT]})
    assert response.status_code == 201, response.text  # noqa: PLR2004
    assert response.json()["token_endpoint_auth_method"] == "none"
    return response.json()["client_id"]


def _authorize_query(client_id: str, challenge: str, **overrides) -> dict:
    return {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "st-1",
        "resource": RESOURCE,
        **overrides,
    }


def _consent(client: TestClient, person_headers: dict, client_id: str, challenge: str, decision: str = "allow"):
    page = client.get("/oauth/authorize", params=_authorize_query(client_id, challenge), headers=person_headers)
    assert page.status_code == 200, page.text  # noqa: PLR2004
    assert "Test IDE" in page.text
    request_id = re.search(r"name='request' value='([0-9a-f]+)'", page.text).group(1)
    return client.post(
        "/oauth/authorize",
        data={"request": request_id, "decision": decision},
        headers={**person_headers, "Origin": BASE},
        follow_redirects=False,
    )


def _tokens(client: TestClient, person_headers: dict) -> tuple[str, dict]:
    client_id = _register(client)
    verifier, challenge = _pkce()
    decided = _consent(client, person_headers, client_id, challenge)
    assert decided.status_code == 303  # noqa: PLR2004
    returned = parse_qs(urlparse(decided.headers["location"]).query)
    assert returned["state"] == ["st-1"]
    assert returned["iss"] == [BASE]
    token = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": returned["code"][0],
            "redirect_uri": REDIRECT,
            "client_id": client_id,
            "code_verifier": verifier,
            "resource": RESOURCE,
        },
    )
    assert token.status_code == 200, token.text  # noqa: PLR2004
    return client_id, token.json()


# --- discovery ---------------------------------------------------------------------------------------


def test_an_unauthenticated_call_is_challenged_with_where_to_get_a_token(env, db_conn, application_launcher):
    with TestClient(_app(db_conn)) as client:
        response, _ = _rpc(client, "tools/list")
        assert response.status_code == 401  # noqa: PLR2004
        challenge = response.headers["www-authenticate"]
        assert challenge.startswith("Bearer ")
        assert f'resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp"' in challenge

        metadata = client.get("/.well-known/oauth-protected-resource/mcp").json()
        assert metadata["resource"] == RESOURCE
        assert metadata["authorization_servers"] == [BASE]
        assert client.get("/.well-known/oauth-protected-resource").json() == metadata

        server = client.get("/.well-known/oauth-authorization-server").json()
        assert server["issuer"] == BASE
        assert server["code_challenge_methods_supported"] == ["S256"]
        assert server["registration_endpoint"] == f"{BASE}/oauth/register"


def test_without_the_authorization_server_the_resource_names_none(env, db_conn, application_launcher):
    with TestClient(_app(db_conn, authorization_server=False)) as client:
        metadata = client.get("/.well-known/oauth-protected-resource/mcp").json()
        assert "authorization_servers" not in metadata
        assert client.get("/.well-known/oauth-authorization-server").status_code == 404  # noqa: PLR2004


def test_a_forged_bearer_is_refused_and_named_invalid(env, db_conn, application_launcher):
    with TestClient(_app(db_conn)) as client:
        response, _ = _rpc(client, "tools/list", token="ragbits_at_0123456789abcdef_nope")
        assert response.status_code == 401  # noqa: PLR2004
        assert 'error="invalid_token"' in response.headers["www-authenticate"]


# --- a person, through OAuth ------------------------------------------------------------------------


def test_a_person_connects_a_client_and_calls_the_tools_as_themselves(env, db_conn, person):
    user, headers = person
    with TestClient(_app(db_conn)) as client:
        _, issued = _tokens(client, headers)
        assert issued["token_type"] == "Bearer"
        assert issued["access_token"].startswith("ragbits_at_")
        assert issued["refresh_token"].startswith("ragbits_rt_")
        access = issued["access_token"]

        _, listed = _rpc(client, "tools/list", token=access)
        names = {tool["name"] for tool in listed["result"]["tools"]}
        # A tool gated on a scope the caller does not hold is not even listed.
        assert names == {"lookup_flights", "whoami", "broken"}
        flights = next(tool for tool in listed["result"]["tools"] if tool["name"] == "lookup_flights")
        assert flights["inputSchema"]["required"] == ["origin", "destination"]
        whoami_tool = next(tool for tool in listed["result"]["tools"] if tool["name"] == "whoami")
        assert "principal" not in json.dumps(whoami_tool["inputSchema"])

        _, called = _rpc(client, "tools/call", {"name": "whoami", "arguments": {}}, token=access)
        assert called["result"]["structuredContent"] == {"user_id": user.user_id, "kind": "person"}

        _, called = _rpc(client, "tools/call", {"name": "lookup_flights", "arguments": {"origin": "WAW"}}, token=access)
        assert called["result"]["isError"] is True
        assert "invalid arguments" in called["result"]["content"][0]["text"]

        _, called = _rpc(client, "tools/call", {"name": "broken", "arguments": {}}, token=access)
        assert called["result"]["content"][0]["text"] == "Tool broken failed: RuntimeError"

        _, called = _rpc(client, "tools/call", {"name": "cancel_everything", "arguments": {}}, token=access)
        assert called["result"]["isError"] is True
        assert "is available to you" in called["result"]["content"][0]["text"]

        _, read = _rpc(client, "resources/read", {"uri": "travel://policy"}, token=access)
        assert read["result"]["contents"][0]["text"] == "Economy only."

        # The token opens this endpoint and nothing else of the project.
        elsewhere = client.get("/api/conversations", headers={"Authorization": f"Bearer {access}"})
        assert elsewhere.status_code == 403  # noqa: PLR2004


def test_signing_in_first_offers_the_launchers_providers_with_a_way_back(env, db_conn, application_launcher):
    with TestClient(_app(db_conn)) as client:
        client.app.state.authentication = {
            "providers": [
                {"name": "google", "display_name": "Google", "kind": "redirect"},
                {"name": "password", "display_name": "Password", "kind": "credentials"},
            ]
        }
        client_id = _register(client)
        _, challenge = _pkce()
        page = client.get("/oauth/authorize", params=_authorize_query(client_id, challenge))
        assert page.status_code == 200  # noqa: PLR2004
        assert "Sign in to continue" in page.text
        assert "/api/auth/login/google?application=true&amp;return_to=%2Foauth%2Fauthorize%3Frequest%3D" in page.text
        assert "/admin/?return_to=%2Foauth%2Fauthorize%3Frequest%3D" in page.text
        assert page.headers["x-frame-options"] == "DENY"


@pytest.mark.parametrize("foreign_origin", ["null", "https://evil.example"])
def test_consent_preserves_its_origin_and_rejects_foreign_posts(env, db_conn, person, foreign_origin):
    _, headers = person
    with TestClient(_app(db_conn)) as client:
        client_id = _register(client)
        _, challenge = _pkce()
        page = client.get("/oauth/authorize", params=_authorize_query(client_id, challenge), headers=headers)
        assert page.status_code == 200
        assert page.headers["referrer-policy"] == "same-origin"
        request_id = re.search(r"name='request' value='([0-9a-f]+)'", page.text).group(1)
        form = {"request": request_id, "decision": "allow"}
        rejected = client.post(
            "/oauth/authorize", data=form, headers={**headers, "Origin": foreign_origin}, follow_redirects=False
        )
        assert rejected.status_code == 403
        accepted = client.post(
            "/oauth/authorize", data=form, headers={**headers, "Origin": BASE}, follow_redirects=False
        )
        assert accepted.status_code == 303
        assert "code" in parse_qs(urlparse(accepted.headers["location"]).query)


def test_a_denied_consent_returns_access_denied(env, db_conn, person):
    _, headers = person
    with TestClient(_app(db_conn)) as client:
        client_id = _register(client)
        _, challenge = _pkce()
        decided = _consent(client, headers, client_id, challenge, decision="deny")
        assert parse_qs(urlparse(decided.headers["location"]).query)["error"] == ["access_denied"]


def test_an_unregistered_return_address_is_never_redirected_to(env, db_conn, person):
    _, headers = person
    with TestClient(_app(db_conn)) as client:
        client_id = _register(client)
        _, challenge = _pkce()
        query = _authorize_query(client_id, challenge, redirect_uri="https://evil.example/steal")
        page = client.get("/oauth/authorize", params=query, headers=headers, follow_redirects=False)
        assert page.status_code == 400  # noqa: PLR2004
        assert "location" not in page.headers


def test_a_request_without_pkce_or_a_resource_goes_back_with_an_error(env, db_conn, person):
    _, headers = person
    with TestClient(_app(db_conn)) as client:
        client_id = _register(client)
        _, challenge = _pkce()
        for overrides, error in (
            ({"code_challenge_method": "plain"}, "invalid_request"),
            ({"resource": "https://elsewhere.example/mcp"}, "invalid_target"),
        ):
            query = _authorize_query(client_id, challenge, **overrides)
            page = client.get("/oauth/authorize", params=query, headers=headers, follow_redirects=False)
            assert parse_qs(urlparse(page.headers["location"]).query)["error"] == [error]


def test_a_code_needs_its_verifier_and_works_once(env, db_conn, person):
    _, headers = person
    with TestClient(_app(db_conn)) as client:
        client_id = _register(client)
        verifier, challenge = _pkce()
        decided = _consent(client, headers, client_id, challenge)
        code = parse_qs(urlparse(decided.headers["location"]).query)["code"][0]
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT,
            "client_id": client_id,
            "code_verifier": secrets.token_urlsafe(48),
        }
        wrong = client.post("/oauth/token", data=form)
        assert wrong.json()["error"] == "invalid_grant"
        # The wrong verifier spent it: a code is tried once.
        again = client.post("/oauth/token", data={**form, "code_verifier": verifier})
        assert again.json()["error"] == "invalid_grant"


def test_a_refresh_token_rotates_and_a_reused_one_revokes_the_grant(env, db_conn, person):
    _, headers = person
    with TestClient(_app(db_conn)) as client:
        client_id, issued = _tokens(client, headers)
        form = {"grant_type": "refresh_token", "refresh_token": issued["refresh_token"], "client_id": client_id}
        rotated = client.post("/oauth/token", data=form)
        assert rotated.status_code == 200  # noqa: PLR2004
        fresh = rotated.json()
        assert fresh["refresh_token"] != issued["refresh_token"]
        assert _rpc(client, "tools/list", token=fresh["access_token"])[0].status_code == 200  # noqa: PLR2004

        replayed = client.post("/oauth/token", data=form)
        assert replayed.json()["error"] == "invalid_grant"
        # Every token of the grant went with it.
        assert _rpc(client, "tools/list", token=fresh["access_token"])[0].status_code == 401  # noqa: PLR2004
        reuse = {**form, "refresh_token": fresh["refresh_token"]}
        assert client.post("/oauth/token", data=reuse).json()["error"] == "invalid_grant"


def test_a_disabled_person_is_stopped_on_the_next_request(env, db_conn, person):
    user, headers = person
    with TestClient(_app(db_conn)) as client:
        _, issued = _tokens(client, headers)
        asyncio.run(AuthSessionStore(db_conn).update_user_access(user.user_id, roles=[], disabled=True))
        response, _ = _rpc(client, "tools/list", token=issued["access_token"])
        assert response.status_code == 403  # noqa: PLR2004


def test_a_revoked_token_is_refused(env, db_conn, person):
    _, headers = person
    with TestClient(_app(db_conn)) as client:
        _, issued = _tokens(client, headers)
        assert client.post("/oauth/revoke", data={"token": issued["access_token"]}).status_code == 200  # noqa: PLR2004
        assert _rpc(client, "tools/list", token=issued["access_token"])[0].status_code == 401  # noqa: PLR2004


def test_registration_refuses_a_redirect_that_could_run_in_the_browser(env, db_conn, application_launcher):
    with TestClient(_app(db_conn)) as client:
        for uri in ("javascript:alert(1)", "http://example.com/cb", "https://ok.example/cb#frag"):
            response = client.post("/oauth/register", json={"redirect_uris": [uri]})
            assert response.status_code == 400, uri  # noqa: PLR2004
        native = client.post("/oauth/register", json={"redirect_uris": ["cursor://anysphere.cursor/oauth"]})
        assert native.status_code == 201  # noqa: PLR2004


# --- a service account, through a key ---------------------------------------------------------------


def _act(client: TestClient, launcher, name: str, **arguments):
    return client.post(
        "/api/console/channels/mcp/actions",
        json={"name": name, "by": "ops@example.com", "arguments": arguments},
        headers=launcher.headers(SCOPE_CHANNELS_MANAGE),
    )


def test_an_operator_mints_a_key_a_service_account_calls_with_and_revokes(env, db_conn, application_launcher):
    account = f"ci-{uuid.uuid4().hex[:6]}"
    with TestClient(_app(db_conn)) as client:
        minted = _act(client, application_launcher, "mint_key", service_account=account, label="nightly")
        assert minted.status_code == 200, minted.text  # noqa: PLR2004
        result = minted.json()["result"]
        secret = result["secret"]
        assert secret.startswith("ragbits_sk_")
        assert result["key"]["service_account"] == account
        assert result["key"]["resource"] == RESOURCE
        assert secret not in json.dumps(result["key"])

        _, called = _rpc(client, "tools/call", {"name": "whoami", "arguments": {}}, token=secret)
        assert called["result"]["structuredContent"]["kind"] == "service_account"

        listed = client.get("/api/console/channels", headers=application_launcher.headers(SCOPE_CHANNELS_READ))
        channel = next(entry for entry in listed.json()["channels"] if entry["id"] == "mcp")
        assert [key["id"] for key in channel["keys"]] == [result["key"]["id"]]
        assert channel["actions"] == ["mint_key", "revoke_key"]
        assert account in channel["options"]["service_accounts"]
        assert secret not in listed.text

        # A key opens its own endpoint only.
        assert client.get("/api/conversations", headers={"Authorization": f"Bearer {secret}"}).status_code == 403  # noqa: PLR2004

        revoked = _act(client, application_launcher, "revoke_key", key=result["key"]["id"])
        assert revoked.json()["result"] == {"revoked": result["key"]["id"]}
        assert _rpc(client, "tools/list", token=secret)[0].status_code == 401  # noqa: PLR2004


def test_disabling_the_service_account_stops_its_keys(env, db_conn, application_launcher):
    from rb2.auth.identity import LinkedIdentityDirectory

    account = f"bot-{uuid.uuid4().hex[:6]}"
    with TestClient(_app(db_conn)) as client:
        secret = _act(client, application_launcher, "mint_key", service_account=account, label="k").json()["result"][
            "secret"
        ]
        tenant_key = client.app.state.runtime.extensions["mcp"].channel.administer.__self__.tenant_key()
        asyncio.run(
            LinkedIdentityDirectory(db_conn).update_service_account(tenant_key=tenant_key, name=account, disabled=True)
        )
        assert _rpc(client, "tools/list", token=secret)[0].status_code == 403  # noqa: PLR2004


def test_a_key_is_never_minted_for_a_name_without_a_label(env, db_conn, application_launcher):
    with TestClient(_app(db_conn)) as client:
        refused = _act(client, application_launcher, "mint_key", service_account="x", label=" ")
        assert refused.status_code == 422  # noqa: PLR2004


def test_a_channel_scope_is_one_every_caller_must_hold(env, db_conn, application_launcher):
    with TestClient(_app(db_conn, scope="mcp-use")) as client:
        secret = _act(client, application_launcher, "mint_key", service_account=f"s-{uuid.uuid4().hex[:6]}", label="k")
        response, _ = _rpc(client, "tools/list", token=secret.json()["result"]["secret"])
        assert response.status_code == 403  # noqa: PLR2004
        assert 'error="insufficient_scope"' in response.headers["www-authenticate"]


def test_a_declaration_runs_through_bind_for_its_caller(env, db_conn, application_launcher):
    from rb2.ext.tools import declare_tool

    async def greet(name: str, caller: str) -> str:
        """Greet someone."""
        return f"hello {name} from {caller}"

    declaration = declare_tool(greet, name="greet", hidden_parameters=("caller",))
    seen: list[Principal] = []

    def bind(found, principal):
        seen.append(principal)
        return lambda name: greet(name, principal.kind)

    with TestClient(_app(db_conn, tools=[declaration], bind=bind)) as client:
        secret = _act(client, application_launcher, "mint_key", service_account=f"s-{uuid.uuid4().hex[:6]}", label="k")
        _, called = _rpc(
            client,
            "tools/call",
            {"name": "greet", "arguments": {"name": "Ada"}},
            token=secret.json()["result"]["secret"],
        )
        assert called["result"]["content"][0]["text"] == "hello Ada from service_account"


def test_a_declaration_without_bind_is_refused_at_construction():
    from rb2.ext.tools import declare_tool

    async def greet(name: str) -> str:
        """Greet."""
        return name

    with pytest.raises(ValueError, match="needs `bind`"):
        mcp(tools=[declare_tool(greet, name="greet")])


def test_launcher_only_person_can_exchange_refresh_and_revoke(env, db_conn, application_launcher):
    """The launcher owns this id; no application login hook has created a local row."""
    from rb2.auth.tables import AUTH, USERS

    account = f"launcher-{uuid.uuid4().hex}"
    headers = application_launcher.application_headers(
        {
            "user_id": account,
            "tenant_key": "launcher-tenant",
            "session_id": "",
            "email": f"{account}@example.com",
            "email_verified": True,
            "permissions": {"allow": [], "deny": []},
        }
    )
    with TestClient(_app(db_conn)) as client:
        client_id, issued = _tokens(client, headers)
        _, called = _rpc(client, "tools/call", {"name": "whoami"}, token=issued["access_token"])
        assert json.loads(called["result"]["content"][0]["text"])["user_id"] == account
        refreshed = client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": issued["refresh_token"],
            },
        )
        assert refreshed.status_code == 200, refreshed.text

        async def disable():
            await db_conn.awrite(
                lambda txn: txn.put(
                    USERS,
                    (account,),
                    {
                        **txn.get(USERS, (account,)),
                        "disabled": True,
                    },
                ),
                AUTH.module_id,
            )

        asyncio.run(disable())
        # A still-valid browser assertion must never re-enable the account.
        denied = client.get("/oauth/authorize", params=_authorize_query(client_id, _pkce()[1]), headers=headers)
        assert denied.status_code == 403
        refused = client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": refreshed.json()["refresh_token"],
            },
        )
        assert refused.status_code == 400
        assert "not admitted" in refused.text


def test_launcher_person_does_not_claim_another_accounts_address(env, db_conn, person, application_launcher):
    user, _ = person
    from rb2.auth.tables import USERS

    with db_conn.read() as view:
        email = view.get(USERS, (user.user_id,))["email"]
    headers = application_launcher.application_headers(
        {
            "user_id": f"different-{uuid.uuid4().hex}",
            "tenant_key": "other-tenant",
            "session_id": "",
            "email": email,
            "email_verified": True,
            "permissions": {"allow": [], "deny": []},
        }
    )
    with TestClient(_app(db_conn)) as client:
        client_id = _register(client)
        page = client.get("/oauth/authorize", params=_authorize_query(client_id, _pkce()[1]), headers=headers)
        assert page.status_code == 403
        assert "another application account" in page.text
