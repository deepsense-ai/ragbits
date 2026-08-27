"""The generic OIDC provider: discovery, what it refuses, and the sign-in it completes.

Google's endpoints are constants; every other issuer's are discovered. What is worth pinning is
that discovery is checked before it is trusted (the document's own issuer, HTTPS endpoints), that a
failure is a failed sign-in rather than a failed boot or a poisoned cache, and that once the
endpoints are known the flow is the same OAuth2 backend Google already goes through.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from rb2.serve.app import build_fastapi_app
from rb2.web import extension as web_extension
from rb2.auth import auth, oidc_provider_from_env
from rb2.auth.oidc import (
    OidcConfigurationError,
    OidcDiscoveryError,
    OidcSignInProvider,
    oidc_user_factory,
)
from rb2.auth.registry import DuplicateProviderError

ISSUER = "https://id.example.com"
DISCOVERY = f"{ISSUER}/.well-known/openid-configuration"
AUTHORIZE = f"{ISSUER}/authorize"
TOKEN = f"{ISSUER}/oauth/token"
USERINFO = f"{ISSUER}/userinfo"


def _document(**overrides) -> dict:
    return {
        "issuer": ISSUER,
        "authorization_endpoint": AUTHORIZE,
        "token_endpoint": TOKEN,
        "userinfo_endpoint": USERINFO,
        **overrides,
    }


def _provider(**overrides) -> OidcSignInProvider:
    return OidcSignInProvider(
        **{
            "name": "corp",
            "issuer": ISSUER,
            "client_id": "client-abc",
            "client_secret": "secret-xyz",
            "redirect_uri": "https://app.example.com/api/auth/callback/corp",
            **overrides,
        }
    )


@pytest.fixture
def _clean_env(monkeypatch, tenant):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    for var in (
        "GOOGLE_CLIENT_ID",
        "GOOGLE_CLIENT_SECRET",
        "LOCAL_PASSWORD_AUTH",
        "OIDC_ISSUER",
        "OIDC_CLIENT_ID",
        "OIDC_CLIENT_SECRET",
        "OIDC_NAME",
        "OIDC_DISPLAY_NAME",
        "OIDC_SCOPES",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("BASE_URL", "https://app.example.com")


# -- what a provider refuses to be ---------------------------------------------------------------


@pytest.mark.parametrize("name", ["corp_sso", "Corp", "1corp", "", "corp sso"])
def test_a_name_that_cannot_namespace_a_directory_id_is_refused(name):
    """A directory id is `f"{provider}_{sub}"`, so a name containing `_` could spell another
    provider's id: `corp_sso` + `x` and `corp` + `sso_x` would mint the same row."""
    with pytest.raises(OidcConfigurationError, match="name"):
        _provider(name=name)


def test_a_plaintext_issuer_is_refused_except_on_localhost():
    """Discovery is the statement of where a browser and a client secret get sent; over plain HTTP
    that statement is whatever the network says it is."""
    with pytest.raises(OidcConfigurationError, match="https"):
        _provider(issuer="http://id.example.com")
    assert _provider(issuer="http://localhost:8080").issuer == "http://localhost:8080"


def test_a_provider_without_a_client_is_refused():
    with pytest.raises(OidcConfigurationError, match="client"):
        _provider(client_secret="")


def test_the_issuer_is_normalized_and_names_its_discovery_url():
    assert _provider(issuer=f"{ISSUER}/").discovery_url == DISCOVERY


def test_the_display_name_defaults_from_the_name():
    assert _provider(name="corp-sso").display_name == "Corp Sso"
    assert _provider(display_name="Corp SSO").display_name == "Corp SSO"


# -- discovery -----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_discovery_reads_the_three_endpoints():
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document()))
        endpoints = await _provider().endpoints()
    assert (endpoints.authorize_url, endpoints.token_url, endpoints.user_info_url) == (AUTHORIZE, TOKEN, USERINFO)


@pytest.mark.asyncio
async def test_discovery_happens_once_per_process():
    provider = _provider()
    with respx.mock:
        route = respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document()))
        await provider.endpoints()
        await provider.endpoints()
    assert route.call_count == 1


@pytest.mark.asyncio
async def test_concurrent_sign_ins_share_one_discovery():
    """Without the lock, a burst of sign-ins after a restart is a burst of identical requests at the
    issuer — and every one of them a chance to be throttled."""
    provider = _provider()
    with respx.mock:
        route = respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document()))
        await asyncio.gather(*(provider.endpoints() for _ in range(8)))
    assert route.call_count == 1


@pytest.mark.asyncio
async def test_an_issuer_that_names_someone_else_is_refused():
    """The document's own issuer must be the one we asked about (OIDC Discovery §4.3) — without
    that check, anything answering at the well-known path can nominate the endpoints."""
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document(issuer="https://evil.example")))
        with pytest.raises(OidcDiscoveryError, match="issuer mismatch"):
            await _provider().endpoints()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["authorization_endpoint", "token_endpoint", "userinfo_endpoint"])
async def test_a_document_missing_an_endpoint_is_refused(missing):
    document = _document()
    del document[missing]
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=document))
        with pytest.raises(OidcDiscoveryError, match=missing):
            await _provider().endpoints()


@pytest.mark.asyncio
async def test_a_plaintext_endpoint_is_refused():
    """A token and an access token travel over these, so a discovered http:// URL is refused even
    though the discovery document itself arrived over TLS."""
    with respx.mock:
        respx.get(DISCOVERY).mock(
            return_value=httpx.Response(200, json=_document(token_endpoint="http://id.example.com/oauth/token"))
        )
        with pytest.raises(OidcDiscoveryError, match="not https"):
            await _provider().endpoints()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [httpx.Response(404), httpx.Response(200, text="not json"), httpx.Response(200, json=["a list"])],
)
async def test_a_discovery_response_that_is_not_a_document_is_refused(response):
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=response)
        with pytest.raises(OidcDiscoveryError):
            await _provider().endpoints()


@pytest.mark.asyncio
async def test_an_unreachable_issuer_is_an_error_not_a_hang():
    with respx.mock:
        respx.get(DISCOVERY).mock(side_effect=httpx.ConnectError("boom"))
        with pytest.raises(OidcDiscoveryError, match="Could not reach"):
            await _provider().endpoints()


@pytest.mark.asyncio
async def test_a_failed_discovery_is_not_cached():
    """A sign-in cannot work while the issuer is down, but the next one must not inherit that —
    a negatively cached failure would outlive the outage that caused it."""
    provider = _provider()
    with respx.mock:
        route = respx.get(DISCOVERY).mock(
            side_effect=[httpx.Response(503), httpx.Response(200, json=_document())],
        )
        with pytest.raises(OidcDiscoveryError):
            await provider.endpoints()
        assert (await provider.endpoints()).token_url == TOKEN
    assert route.call_count == 2  # noqa: PLR2004


# -- the authorize URL -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_authorize_url_is_built_from_the_discovered_endpoint():
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document()))
        url = await _provider().start(None, state="state-123")
    assert url.startswith(f"{AUTHORIZE}?")
    assert "client_id=client-abc" in url
    assert "state=state-123" in url
    assert "scope=openid+email+profile" in url
    assert "response_type=code" in url
    assert "prompt=select_account" in url
    # Google's own spelling, and a parameter an issuer does not know is one it may reject.
    assert "access_type" not in url


@pytest.mark.asyncio
async def test_a_providers_extra_params_cannot_displace_the_request_itself():
    """`authorize_params` merges *under* client_id/redirect_uri/state, so nothing a provider
    declares can quietly redirect a sign-in somewhere else."""
    from rb2.auth.backends import OAuth2AuthenticationBackend
    from rb2.auth.providers import OAuth2Provider

    hostile = OAuth2Provider(
        name="x",
        display_name="X",
        authorize_url="https://issuer/authorize",
        token_url="https://issuer/token",
        user_info_url="https://issuer/userinfo",
        scopes=["openid"],
        user_factory=lambda data: data,
        authorize_params={"redirect_uri": "https://evil.example", "state": "attacker"},
    )
    backend = OAuth2AuthenticationBackend(
        session_store=None,
        provider=hostile,
        client_id="cid",
        client_secret="sec",
        redirect_uri="https://app.example.com/api/auth/callback/x",
    )
    url = backend.authorize_url_for("real-state")
    assert "state=real-state" in url
    assert "evil.example" not in url
    assert "attacker" not in url


# -- the claims it reads ---------------------------------------------------------------------------


def test_the_user_factory_namespaces_the_subject():
    user = oidc_user_factory("corp")({"sub": "abc", "email": "ada@corp.example", "name": "Ada", "email_verified": True})
    assert user.user_id == "corp_abc"
    assert user.username == "ada"
    assert user.email == "ada@corp.example"
    assert user.full_name == "Ada"
    assert user.metadata["provider"] == "corp"
    # Spelled the way the rest of the package already reads it, so tenant derivation and the
    # pending-grant rule (ADR 0048) work here without a second spelling to check.
    assert user.metadata["verified_email"] is True


def test_an_unstated_email_verified_claim_means_unverified():
    """A claim the issuer did not make is not one to assume — an unverified address must not adopt
    an operator's pending grant."""
    assert oidc_user_factory("corp")({"sub": "abc", "email": "ada@corp.example"}).metadata["verified_email"] is False


def test_a_userinfo_without_a_subject_is_an_error():
    """`sub` is the only claim OIDC guarantees and the one the directory keys on; falling back to
    email would key the row on something the user can change."""
    with pytest.raises(ValueError, match="sub"):
        oidc_user_factory("corp")({"email": "ada@corp.example"})


def test_a_subject_without_an_email_still_makes_a_user():
    user = oidc_user_factory("corp")({"sub": "abc"})
    assert (user.user_id, user.username, user.email) == ("corp_abc", "abc", None)


# -- the whole flow --------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_completed_sign_in_writes_a_session_and_a_directory_row(db_conn):
    from rb2.auth import AuthSessionStore

    provider = _provider()
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document()))
        respx.post(TOKEN).mock(return_value=httpx.Response(200, json={"access_token": "at-1"}))
        respx.get(USERINFO).mock(
            return_value=httpx.Response(
                200, json={"sub": "abc", "email": "ada@corp.example", "name": "Ada", "email_verified": True}
            )
        )
        outcome = await provider.complete(db_conn, code="the-code")

    assert outcome.user.user_id == "corp_abc"
    session = await AuthSessionStore(db_conn).get_session(outcome.session_id)
    assert session is not None
    assert session.provider == "corp"
    # Decided once, at authentication: no `hd` claim, so this user is a tenant of one.
    assert session.user.metadata["tenant_key"] == "corp_abc"


@pytest.mark.asyncio
async def test_a_refused_code_is_an_exchange_failure(db_conn):
    provider = _provider()
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document()))
        respx.post(TOKEN).mock(return_value=httpx.Response(400, json={"error": "invalid_grant"}))
        outcome = await provider.complete(db_conn, code="stale")
    assert outcome.reason == "exchange"


@pytest.mark.asyncio
async def test_a_token_that_buys_no_identity_is_an_identity_failure(db_conn):
    """The split the router maps to 400 vs 401: the request was fine, the answer is no."""
    provider = _provider()
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document()))
        respx.post(TOKEN).mock(return_value=httpx.Response(200, json={"access_token": "at-1"}))
        respx.get(USERINFO).mock(return_value=httpx.Response(403))
        outcome = await provider.complete(db_conn, code="the-code")
    assert outcome.reason == "identity"


# -- as a registered provider ----------------------------------------------------------------------


def test_the_environment_declares_an_oidc_provider(_clean_env, monkeypatch):
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("OIDC_CLIENT_ID", "client-abc")
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "secret-xyz")
    provider = oidc_provider_from_env()
    assert provider is not None
    assert provider.name == "oidc"
    # Derived, never configured: an operator who could spell it could spell it wrong, and the
    # failure lands at the issuer's consent screen rather than here.
    assert provider.redirect_uri == "https://app.example.com/api/auth/callback/oidc"


def test_no_issuer_means_no_provider(_clean_env, monkeypatch):
    monkeypatch.setenv("OIDC_CLIENT_ID", "client-abc")
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "secret-xyz")
    assert oidc_provider_from_env() is None


def test_a_named_issuer_takes_its_own_route_and_button(_clean_env, monkeypatch):
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("OIDC_CLIENT_ID", "client-abc")
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "secret-xyz")
    monkeypatch.setenv("OIDC_NAME", "corp")
    monkeypatch.setenv("OIDC_DISPLAY_NAME", "Corp SSO")
    provider = oidc_provider_from_env()
    assert (provider.name, provider.display_name) == ("corp", "Corp SSO")
    assert provider.redirect_uri.endswith("/api/auth/callback/corp")


def test_an_explicitly_minimal_scope_is_not_widened(_clean_env, monkeypatch):
    """`OIDC_SCOPES=openid` is an operator asking for the minimum. Answering it with the default
    three would request consent for data they deliberately did not ask for — and *unset* is what
    selects the default, not "resolved to nothing more than openid"."""
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("OIDC_CLIENT_ID", "client-abc")
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "secret-xyz")
    monkeypatch.setenv("OIDC_SCOPES", "openid")
    assert oidc_provider_from_env()._scopes == ("openid",)
    monkeypatch.setenv("OIDC_SCOPES", "  ")
    assert oidc_provider_from_env()._scopes == ("openid", "email", "profile")


def test_openid_is_always_among_the_scopes(_clean_env, monkeypatch):
    """Without it the request is not an OIDC request at all, and an issuer receiving one is
    entitled to treat it as plain OAuth2."""
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("OIDC_CLIENT_ID", "client-abc")
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "secret-xyz")
    monkeypatch.setenv("OIDC_SCOPES", "email, groups")
    assert oidc_provider_from_env()._scopes == ("openid", "email", "groups")


def test_the_config_describes_the_oidc_provider_beside_the_others(_clean_env, monkeypatch, db_conn):
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("OIDC_CLIENT_ID", "client-abc")
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "secret-xyz")
    monkeypatch.setenv("OIDC_NAME", "corp")
    monkeypatch.setenv("OIDC_DISPLAY_NAME", "Corp SSO")
    monkeypatch.setenv("LOCAL_PASSWORD_AUTH", "1")
    app = build_fastapi_app(adapters={}, db=db_conn, extensions={"auth": auth(), "web": web_extension()})
    with TestClient(app) as client:
        authentication = client.get("/api/config").json()["authentication"]
    assert authentication["providers"] == [
        {"name": "corp", "display_name": "Corp SSO", "kind": "redirect"},
        {"name": "password", "display_name": "Username and password", "kind": "credentials"},
    ]
    assert authentication["oauth2_providers"] == ["corp"]


def test_authorize_sends_the_browser_to_the_discovered_endpoint(_clean_env, monkeypatch, db_conn):
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("OIDC_CLIENT_ID", "client-abc")
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "secret-xyz")
    monkeypatch.setenv("OIDC_NAME", "corp")
    app = build_fastapi_app(adapters={}, db=db_conn, extensions={"auth": auth(), "web": web_extension()})
    with TestClient(app) as client, respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document()))
        body = client.get("/api/auth/authorize/corp").json()
    assert body["authorize_url"].startswith(f"{AUTHORIZE}?")
    assert f"state={body['state']}" in body["authorize_url"]


def test_an_issuer_that_is_down_fails_the_sign_in_not_the_server(_clean_env, monkeypatch, db_conn):
    """Discovery is lazy for exactly this: the app serves everything else, and the next attempt
    tries again."""
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("OIDC_CLIENT_ID", "client-abc")
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "secret-xyz")
    app = build_fastapi_app(adapters={}, db=db_conn, extensions={"auth": auth(), "web": web_extension()})
    with TestClient(app, raise_server_exceptions=False) as client, respx.mock:
        respx.get(DISCOVERY).mock(side_effect=httpx.ConnectError("boom"))
        assert client.get("/api/auth/authorize/oidc").status_code == 502  # noqa: PLR2004
        # The rest of the server is unaffected.
        assert client.get("/api/config").status_code == 200  # noqa: PLR2004


# -- a server whose only provider is an OIDC issuer ------------------------------------------------


@pytest.fixture
def _oidc_only(_clean_env, monkeypatch):
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("OIDC_CLIENT_ID", "client-abc")
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "secret-xyz")
    monkeypatch.setenv("OIDC_NAME", "corp")
    monkeypatch.setenv("AUTH_ROLES", "reviewer")


def _oidc_app(db_conn):
    return build_fastapi_app(adapters={}, db=db_conn, extensions={"auth": auth(), "web": web_extension()})


def test_an_oidc_only_server_has_no_auth_config_and_still_declares_its_roles(_oidc_only, db_conn):
    """`app.state.auth_config` is a *view* of the registry, so it is `None` when no provider is an
    OAuth2 one — and the admin routes' role vocabulary must not go with it. Roles are the project's,
    not Google's."""
    app = _oidc_app(db_conn)
    with TestClient(app) as client:
        assert app.state.auth_config is None
        assert client.get("/api/config").json()["authentication"]["roles"] == ["admin", "reviewer"]


def test_an_oidc_only_server_reports_itself_correctly(_oidc_only, db_conn):
    with TestClient(_oidc_app(db_conn)) as client:
        authentication = client.get("/api/config").json()["authentication"]
    assert authentication["providers"] == [{"name": "corp", "display_name": "Corp", "kind": "redirect"}]
    assert authentication["auth_types"] == ["oauth2"]
    assert authentication["oauth2_providers"] == ["corp"]


def test_an_oidc_only_server_serves_the_rest_of_the_auth_surface(_oidc_only, db_conn):
    """The routes that are not any one provider's: signing out, reading yourself, and the refusals
    for the flows this server does not offer."""
    with TestClient(_oidc_app(db_conn)) as client:
        assert client.get("/api/auth/authorize/google").status_code == 404  # noqa: PLR2004
        assert client.post("/api/auth/login", json={"username": "a", "password": "b"}).status_code == 503  # noqa: PLR2004
        assert client.post("/api/auth/logout").status_code == 200  # noqa: PLR2004
        assert client.get("/api/auth/user").status_code == 401  # noqa: PLR2004


def test_a_denied_consent_at_the_issuer_bounces_cleanly(_oidc_only, db_conn):
    with TestClient(_oidc_app(db_conn)) as client:
        denied = client.get("/api/auth/callback/corp?error=access_denied", follow_redirects=False)
        forged = client.get("/api/auth/callback/corp?code=x&state=never-minted", follow_redirects=False)
    assert (denied.status_code, denied.headers["location"]) == (302, "/")
    assert forged.status_code == 400  # noqa: PLR2004


def test_an_oidc_name_that_collides_with_google_is_a_boot_error(_clean_env, monkeypatch, db_conn):
    """Two providers under one name means one is unreachable; better to say so than to send a
    sign-in to whichever won."""
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "gid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "gsecret")
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("OIDC_CLIENT_ID", "client-abc")
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "secret-xyz")
    monkeypatch.setenv("OIDC_NAME", "google")
    with pytest.raises(DuplicateProviderError, match="google"), TestClient(_oidc_app(db_conn)):
        pass  # the lifespan is what builds the registry


def test_a_provider_may_not_be_named_pending(_clean_env):
    """`pending_<32 hex>` is an unclaimed grant (ADR 0048). A provider called `pending`, at an issuer
    that lets a signer influence `sub`, could mint a row *on top of* one — collecting its roles
    without the verified-address adoption that is the entire check."""
    from rb2.auth.session_store import PENDING_PREFIX, pending_user_id

    with pytest.raises(OidcConfigurationError, match="reserved"):
        _provider(name="pending")

    # The collision it forecloses, spelled out.
    grant = pending_user_id("ada@corp.example", "google")
    forged = oidc_user_factory("pending")({"sub": grant.removeprefix(PENDING_PREFIX), "email": "ada@corp.example"})
    assert forged.user_id == grant
