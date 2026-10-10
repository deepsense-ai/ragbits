"""The generic OIDC provider: discovery, what it refuses, and the sign-in it completes.

Google's endpoints are constants; every other issuer's are discovered. What is worth pinning is
that discovery is checked before it is trusted (the document's own issuer, HTTPS endpoints), that a
failure is a failed sign-in rather than a failed boot or a poisoned cache, and that once the
endpoints are known the flow is the same OAuth2 backend Google already goes through.
"""

from __future__ import annotations

import asyncio
import base64
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
import signing_issuer
from conftest import SIGN_IN_ENV
from fastapi.testclient import TestClient
from rb2.serve.app import build_fastapi_app
from rb2.web import WebChannel
from rb2.auth import auth, oidc_provider_from_env
from rb2.auth.oidc import (
    OidcConfigurationError,
    OidcDiscoveryError,
    OidcEndpoints,
    OidcSignInProvider,
    issuer_tenant_key,
    oidc_user_factory,
)
from rb2.auth.providers import OAuth2Provider
from rb2.auth.registry import DuplicateProviderError, SignInUnavailableError
from rb2.auth.types import User

ISSUER = "https://id.example.com"
DISCOVERY = f"{ISSUER}/.well-known/openid-configuration"
AUTHORIZE = f"{ISSUER}/authorize"
TOKEN = f"{ISSUER}/oauth/token"
USERINFO = f"{ISSUER}/userinfo"
JWKS = f"{ISSUER}/jwks.json"
NONCE = "nonce-for-this-flow"


def _document(**overrides) -> dict:
    return {
        "issuer": ISSUER,
        "authorization_endpoint": AUTHORIZE,
        "token_endpoint": TOKEN,
        "userinfo_endpoint": USERINFO,
        "jwks_uri": JWKS,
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


def _issuer_up(document: dict | None = None, **claims) -> None:
    """Every route a redirect sign-in touches: discovery, the key set, and a signed token grant."""
    respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=document or _document()))
    respx.get(JWKS).mock(return_value=httpx.Response(200, json=signing_issuer.jwks()))
    respx.post(TOKEN).mock(
        return_value=httpx.Response(
            200, json=signing_issuer.token_response(issuer=ISSUER, audience="client-abc", nonce=NONCE, **claims)
        )
    )


@pytest.fixture
def _clean_env(monkeypatch, tenant):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    for var in SIGN_IN_ENV:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("BASE_URL", "https://app.example.com")
    # A deployment-shaped BASE_URL has to name its own CORS origins (ADR 0052) — the localhost dev
    # default is a boot error off a local origin, and these tests build real apps.
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "https://app.example.com")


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
async def test_discovery_reads_the_endpoints_and_the_key_set():
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document()))
        endpoints = await _provider().endpoints()
    assert (endpoints.authorize_url, endpoints.token_url) == (AUTHORIZE, TOKEN)
    assert endpoints.jwks_url == JWKS


@pytest.mark.asyncio
async def test_discovery_keeps_the_issuers_own_spelling_of_its_name():
    """`iss` is compared exactly (OIDC Core §3.1.3.7 step 2), so the string it is compared against
    has to be the issuer's own — not the one an operator typed, which discovery only pins modulo a
    trailing slash."""
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document(issuer=f"{ISSUER}/")))
        endpoints = await _provider().endpoints()
    assert endpoints.issuer == f"{ISSUER}/"


@pytest.mark.asyncio
async def test_a_document_without_a_userinfo_endpoint_is_still_usable():
    """Nothing reads it any more (ADR 0072); requiring it would refuse a conformant issuer for
    nothing."""
    document = _document()
    del document["userinfo_endpoint"]
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=document))
        endpoints = await _provider().endpoints()
    assert endpoints.jwks_url == JWKS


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
@pytest.mark.parametrize("missing", ["authorization_endpoint", "token_endpoint", "jwks_uri"])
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
async def test_an_endpoint_that_already_carries_a_query_keeps_it():
    """An issuer may publish an ``authorization_endpoint`` with a query of its own — the shape
    Keycloak-style and some legacy deployments serve. Every parameter below is escaped, but the
    base is spliced whole, so an unconditional ``?`` yields ``...?realm=corp?response_type=code``:
    ``response_type`` is read as part of ``realm``'s value and the request is malformed.
    """
    with respx.mock:
        respx.get(DISCOVERY).mock(
            return_value=httpx.Response(200, json=_document(authorization_endpoint=f"{AUTHORIZE}?realm=corp"))
        )
        url = await _provider().start(None, state="state-123")
    assert url.startswith(f"{AUTHORIZE}?realm=corp&")
    assert url.count("?") == 1
    parsed = parse_qs(urlsplit(url).query)
    assert parsed["realm"] == ["corp"]
    assert parsed["response_type"] == ["code"]
    assert parsed["state"] == ["state-123"]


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
        issuers=("https://issuer",),
        jwks_url="https://issuer/jwks.json",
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


def test_the_user_factory_keys_the_account_on_the_address(_clean_env):
    """The account is the address; the subject is the identity that links to it (ADR 0069)."""
    user = oidc_user_factory("corp")({"sub": "abc", "email": "Ada@Corp.example", "name": "Ada", "email_verified": True})
    # The factory still proposes the normalized address; the store ignores it and allocates an
    # account id (ADR 0071). Kept because it is what `oidc_user_factory` puts on the User model
    # before resolution, and the normalization is the part under test.
    assert user.user_id == "ada@corp.example", "normalized"
    assert user.subject == "abc", "the issuer's opaque handle, kept for auth/identities"
    assert user.username == "Ada"
    assert user.email == "Ada@Corp.example"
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


def test_a_subject_without_an_email_is_refused(_clean_env):
    """There is nothing to key an account on, and nothing to link against (ADR 0069).

    This used to mint ``corp_abc`` with no address — an account no other provider could ever be
    recognised as, which is exactly the duplicate this decision removes.
    """
    with pytest.raises(ValueError, match="email"):
        oidc_user_factory("corp")({"sub": "abc"})


# -- the whole flow --------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_completed_sign_in_writes_a_session_and_a_directory_row(db_conn):
    from rb2.auth import AuthSessionStore

    provider = _provider()
    with respx.mock:
        _issuer_up()
        outcome = await provider.complete(db_conn, code="the-code", nonce=NONCE)

    # The id is the account the sign-in resolved to, not the address it asserted (ADR 0071) —
    # the session must name the account the directory actually holds.
    assert outcome.user.user_id == await AuthSessionStore(db_conn).account_for_address("ada@corp.example")
    assert outcome.user.subject == "abc"
    session = await AuthSessionStore(db_conn).get_session(outcome.session_id)
    assert session is not None
    assert session.provider == "corp"
    # Decided once, at authentication, and it is the *issuer*: everyone signing in through this
    # provider is one organisation (ADR 0051), not a tenant of one apiece.
    assert session.user.metadata["tenant_key"] == "corp"


@pytest.mark.asyncio
async def test_a_refused_code_is_an_exchange_failure(db_conn):
    provider = _provider()
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document()))
        respx.post(TOKEN).mock(return_value=httpx.Response(400, json={"error": "invalid_grant"}))
        outcome = await provider.complete(db_conn, code="stale", nonce=NONCE)
    assert outcome.reason == "exchange"


@pytest.mark.asyncio
async def test_a_token_response_without_an_id_token_is_an_exchange_failure(db_conn):
    """OIDC Core §3.1.3.3 makes `id_token` REQUIRED — a response without one is not an OIDC one."""
    provider = _provider()
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document()))
        respx.post(TOKEN).mock(return_value=httpx.Response(200, json={"access_token": "at-1"}))
        outcome = await provider.complete(db_conn, code="the-code", nonce=NONCE)
    assert outcome.reason == "exchange"


@pytest.mark.asyncio
async def test_an_id_token_that_does_not_verify_is_an_identity_failure(db_conn):
    """The split the router maps to 400 vs 401: the exchange was fine, the assertion is not."""
    provider = _provider()
    with respx.mock:
        _issuer_up()
        respx.post(TOKEN).mock(
            return_value=httpx.Response(
                200,
                json={
                    "access_token": "at-1",
                    "id_token": signing_issuer.id_token(
                        issuer=ISSUER,
                        audience="client-abc",
                        nonce=NONCE,
                        key=signing_issuer.unpublished_key(),
                    ),
                },
            )
        )
        outcome = await provider.complete(db_conn, code="the-code", nonce=NONCE)
    assert outcome.reason == "identity"


@pytest.mark.asyncio
async def test_a_callback_whose_nonce_does_not_match_is_refused(db_conn):
    """Replay: a token minted for one flow must not complete another (OIDC Core §15.5.2)."""
    provider = _provider()
    with respx.mock:
        _issuer_up()
        outcome = await provider.complete(db_conn, code="the-code", nonce="a-different-flows-nonce")
    assert outcome.reason == "identity"


@pytest.mark.asyncio
async def test_userinfo_is_never_fetched_on_a_completed_sign_in(db_conn):
    """The no-fallback rule, as a fact rather than a comment: the endpoint is not called at all."""
    provider = _provider()
    with respx.mock:
        _issuer_up()
        userinfo = respx.get(USERINFO).mock(return_value=httpx.Response(200, json={"sub": "abc"}))
        outcome = await provider.complete(db_conn, code="the-code", nonce=NONCE)
    assert outcome.session_id
    assert userinfo.call_count == 0


@pytest.mark.asyncio
async def test_an_unreadable_key_set_is_the_issuers_bad_minute_not_a_refusal(db_conn):
    """ "We could not check" must not answer the same as "we checked and it failed" — that is how a
    validation step becomes optional under load. A 502 (`SignInUnavailableError`), not a 401."""
    provider = _provider()
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document()))
        respx.get(JWKS).mock(return_value=httpx.Response(503))
        respx.post(TOKEN).mock(
            return_value=httpx.Response(
                200, json=signing_issuer.token_response(issuer=ISSUER, audience="client-abc", nonce=NONCE)
            )
        )
        with pytest.raises(SignInUnavailableError):
            await provider.complete(db_conn, code="the-code", nonce=NONCE)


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
    app = build_fastapi_app(adapters={}, db=db_conn, extensions={"auth": auth(), "web": WebChannel().extension()})
    with TestClient(app) as client:
        authentication = client.get("/api/config").json()["authentication"]
    assert authentication["providers"] == [
        {"name": "corp", "display_name": "Corp SSO", "kind": "redirect"},
        {"name": "password", "display_name": "Email address and password", "kind": "credentials"},
    ]
    assert authentication["oauth2_providers"] == ["corp"]


def test_authorize_sends_the_browser_to_the_discovered_endpoint(_clean_env, monkeypatch, db_conn):
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("OIDC_CLIENT_ID", "client-abc")
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "secret-xyz")
    monkeypatch.setenv("OIDC_NAME", "corp")
    app = build_fastapi_app(adapters={}, db=db_conn, extensions={"auth": auth(), "web": WebChannel().extension()})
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
    app = build_fastapi_app(adapters={}, db=db_conn, extensions={"auth": auth(), "web": WebChannel().extension()})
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
    return build_fastapi_app(adapters={}, db=db_conn, extensions={"auth": auth(), "web": WebChannel().extension()})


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


def test_two_users_of_one_issuer_share_a_tenant():
    """The point of the issuer rule: colleagues in one user pool can share with each other. Under
    the previous fallback each took their own id and could share with nobody."""
    rule = issuer_tenant_key("corp")
    ada = oidc_user_factory("corp")({"sub": "a", "email": "ada@corp.example", "email_verified": True})
    bob = oidc_user_factory("corp")({"sub": "b", "email": "bob@contractor.example", "email_verified": True})
    assert rule(ada) == rule(bob) == "corp"


def test_the_tenant_rule_reads_no_claim_the_signer_controls():
    """A domain rule has to gate on `email_verified`; this one has nothing to gate, because the
    issuer is not something a signer picks. Asserted so a later move back to a domain rule cannot
    quietly drop the gate."""
    rule = issuer_tenant_key("corp")
    forged = oidc_user_factory("corp")({"sub": "x", "email": "ada@corp.example", "email_verified": False})
    assert rule(forged) == "corp"


def test_an_explicit_tenant_rule_overrides_the_issuer_default():
    provider = _provider(tenant_from=lambda user: f"org-{user.email.rpartition('@')[2]}")
    built = provider._oauth2_provider(OidcEndpoints(AUTHORIZE, TOKEN, JWKS, ISSUER, USERINFO))
    user = oidc_user_factory("corp")({"sub": "a", "email": "ada@corp.example", "email_verified": True})
    assert built.tenant_key_for(user) == "org-corp.example"


# -- how the token endpoint wants this client authenticated -----------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("methods", "expected"),
    [
        # Absent means `client_secret_basic` (OIDC Discovery §3), and Basic is what OAuth 2.0
        # §2.3.1 makes mandatory to support — so silence reads as Basic.
        (None, "basic"),
        (["client_secret_basic"], "basic"),
        (["client_secret_basic", "client_secret_post"], "basic"),
        # Only when the issuer rules Basic out.
        (["client_secret_post"], "body"),
        (["client_secret_post", "private_key_jwt"], "body"),
    ],
)
async def test_discovery_decides_the_token_endpoint_auth_method(methods, expected):
    document = _document() if methods is None else _document(token_endpoint_auth_methods_supported=methods)
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=document))
        endpoints = await _provider().endpoints()
    assert endpoints.token_auth == expected


@pytest.mark.asyncio
async def test_a_basic_auth_issuer_gets_the_secret_in_the_header_and_not_the_form(db_conn):
    provider = _provider()
    document = _document(token_endpoint_auth_methods_supported=["client_secret_basic"])
    with respx.mock:
        _issuer_up(document)
        token_route = respx.post(TOKEN).mock(
            return_value=httpx.Response(
                200, json=signing_issuer.token_response(issuer=ISSUER, audience="client-abc", nonce=NONCE)
            )
        )
        await provider.complete(db_conn, code="the-code", nonce=NONCE)

    request = token_route.calls.last.request
    assert request.headers["authorization"].startswith("Basic ")
    assert base64.b64decode(request.headers["authorization"].split()[1]).decode() == "client-abc:secret-xyz"
    assert b"client_secret" not in request.content
    # `client_id` stays in the form under either method — redundant under Basic but harmless, and
    # it keeps one request shape instead of two.
    assert b"client_id=client-abc" in request.content


@pytest.mark.asyncio
async def test_a_post_auth_issuer_gets_the_secret_in_the_form_and_no_header(db_conn):
    provider = _provider()
    document = _document(token_endpoint_auth_methods_supported=["client_secret_post"])
    with respx.mock:
        _issuer_up(document)
        token_route = respx.post(TOKEN).mock(
            return_value=httpx.Response(
                200, json=signing_issuer.token_response(issuer=ISSUER, audience="client-abc", nonce=NONCE)
            )
        )
        await provider.complete(db_conn, code="the-code", nonce=NONCE)

    request = token_route.calls.last.request
    assert "authorization" not in request.headers
    assert b"client_secret=secret-xyz" in request.content


@pytest.mark.asyncio
async def test_pkce_and_basic_auth_compose_rather_than_replacing_each_other(db_conn):
    """They answer different questions — PKCE proves the redemption comes from the browser that
    started the flow, the secret proves it comes from this server — so a confidential client at a
    Basic-only issuer sends both."""
    provider = _provider()
    document = _document(
        token_endpoint_auth_methods_supported=["client_secret_basic"],
        code_challenge_methods_supported=["S256"],
    )
    with respx.mock:
        _issuer_up(document)
        token_route = respx.post(TOKEN).mock(
            return_value=httpx.Response(
                200, json=signing_issuer.token_response(issuer=ISSUER, audience="client-abc", nonce=NONCE)
            )
        )
        await provider.complete(db_conn, code="the-code", code_verifier="the-verifier", nonce=NONCE)

    request = token_route.calls.last.request
    assert request.headers["authorization"].startswith("Basic ")
    assert b"code_verifier=the-verifier" in request.content


# -- ending the session at the issuer too (ADR 0051) ------------------------------------------------


@pytest.mark.asyncio
async def test_a_discovered_end_session_endpoint_is_used_with_the_spec_parameter():
    with respx.mock:
        respx.get(DISCOVERY).mock(
            return_value=httpx.Response(200, json=_document(end_session_endpoint=f"{ISSUER}/logout"))
        )
        url = await _provider().sign_out_url(return_to="https://app.example.com")
    assert url is not None
    assert url.startswith(f"{ISSUER}/logout?")
    assert "post_logout_redirect_uri=https%3A%2F%2Fapp.example.com" in url
    assert "client_id=client-abc" in url


@pytest.mark.asyncio
async def test_an_issuer_that_publishes_no_end_session_endpoint_has_no_sign_out_url():
    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document()))
        assert await _provider().sign_out_url(return_to="https://app.example.com") is None


@pytest.mark.asyncio
async def test_an_explicit_sign_out_url_wins_and_can_use_the_older_parameter_name():
    """The escape hatch: an issuer publishing no `end_session_endpoint`, or one whose discovered
    endpoint is not what this deployment wants used. The parameter name is configurable because not
    every such endpoint takes the RP-Initiated Logout spelling."""
    provider = _provider(
        sign_out_url="https://pool.auth.eu-west-1.amazoncognito.com/logout",
        sign_out_return_param="logout_uri",
    )
    with respx.mock:
        respx.get(DISCOVERY).mock(
            return_value=httpx.Response(200, json=_document(end_session_endpoint=f"{ISSUER}/logout"))
        )
        url = await provider.sign_out_url(return_to="https://app.example.com")
    assert url is not None
    assert url.startswith("https://pool.auth.eu-west-1.amazoncognito.com/logout?")
    assert "logout_uri=https%3A%2F%2Fapp.example.com" in url
    assert "post_logout_redirect_uri" not in url


def test_a_non_https_sign_out_url_is_refused_at_construction():
    with pytest.raises(OidcConfigurationError, match="must be https"):
        _provider(sign_out_url="http://pool.example.com/logout")


@pytest.mark.asyncio
async def test_an_unreachable_issuer_does_not_stop_a_logout():
    """A logout that 502s because the IdP is down is a session the user cannot end. The local row
    goes either way, so this answers `None` and leaves the upstream session alone."""
    with respx.mock:
        respx.get(DISCOVERY).mock(side_effect=httpx.ConnectError("down"))
        assert await _provider().sign_out_url(return_to="https://app.example.com") is None


@pytest.mark.asyncio
async def test_an_explicit_sign_out_url_survives_an_unreachable_issuer():
    """The reason to configure one explicitly: it needs nothing from the issuer to build."""
    provider = _provider(
        sign_out_url="https://pool.auth.eu-west-1.amazoncognito.com/logout",
        sign_out_return_param="logout_uri",
    )
    with respx.mock:
        respx.get(DISCOVERY).mock(side_effect=httpx.ConnectError("down"))
        url = await provider.sign_out_url(return_to="https://app.example.com")
    assert url is not None
    assert url.startswith("https://pool.auth.eu-west-1.amazoncognito.com/logout?")


# -- a half-finished .env says so --------------------------------------------------------------------


def test_a_partial_oidc_configuration_warns_and_names_what_is_missing(_clean_env, monkeypatch, caplog):
    """Two of three set is an operator one variable short of working, and the symptom — a provider
    that is not offered — looks identical to never having configured one."""
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("OIDC_CLIENT_ID", "client-abc")
    with caplog.at_level("WARNING"):
        assert oidc_provider_from_env() is None
    assert "OIDC_CLIENT_SECRET" in caplog.text
    assert "OIDC_ISSUER" not in caplog.text  # named, not merely counted


def test_no_oidc_configuration_at_all_is_silent(_clean_env, caplog):
    """Not configuring a provider is not a mistake, and warning about it would train operators to
    ignore the warning that matters."""
    with caplog.at_level("WARNING"):
        assert oidc_provider_from_env() is None
    assert caplog.text == ""


def test_the_sign_out_parameter_is_the_providers_and_not_a_shared_default():
    """Cognito answers the spec parameter with a redirect to its *login* page rather than an error,
    so getting this wrong reads as a broken sign-out rather than a failed one (ADR 0051). Asserted
    on the built URL because that is the only place the difference is visible from here."""
    spec = OAuth2Provider(
        name="corp",
        display_name="Corp",
        authorize_url=AUTHORIZE,
        token_url=TOKEN,
        issuers=(ISSUER,),
        jwks_url=JWKS,
        scopes=["openid"],
        user_factory=oidc_user_factory("corp"),
        end_session_url="https://id.example.com/logout",
    )
    cognito = OAuth2Provider(
        name="cognito",
        display_name="Cognito",
        authorize_url=AUTHORIZE,
        token_url=TOKEN,
        issuers=(ISSUER,),
        jwks_url=JWKS,
        scopes=["openid"],
        user_factory=oidc_user_factory("cognito"),
        end_session_url="https://pool.auth.us-east-1.amazoncognito.com/logout",
        end_session_return_param="logout_uri",
    )
    back = "http://localhost:8000/travel"
    assert "post_logout_redirect_uri=" in (spec.sign_out_url(client_id="c", return_to=back) or "")
    built = cognito.sign_out_url(client_id="c", return_to=back) or ""
    assert "logout_uri=" in built
    assert "post_logout_redirect_uri" not in built


# -- the application's own user model --------------------------------------------------------------


class _CorpUser(User):
    cost_centre: str = ""


@pytest.mark.asyncio
async def test_the_apps_user_factory_replaces_the_standard_claims_mapping():
    """The same seat the Google provider has: an issuer's claims become the app's user, not a plain one."""

    def corp_user(claims: dict) -> _CorpUser:
        base = oidc_user_factory("corp")(claims)
        return _CorpUser(**base.model_dump(), cost_centre=str(claims.get("cc", "")))

    with respx.mock:
        respx.get(DISCOVERY).mock(return_value=httpx.Response(200, json=_document()))
        provider = _provider(user_factory=corp_user)
        endpoints = await provider.endpoints()

    claims = {"sub": "s-1", "email": "ada@corp.example", "email_verified": True, "cc": "R&D"}
    user = provider._oauth2_provider(endpoints).create_user_from_data(claims)
    assert isinstance(user, _CorpUser)
    assert (user.cost_centre, user.subject, user.email) == ("R&D", "s-1", "ada@corp.example")
