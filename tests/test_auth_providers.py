"""The sign-in provider registry and the provider-neutral routes over it.

One registry answers "which providers does this project serve?" for the routes, the `/api/config`
description, the `x-ragbits-directory-providers` header and the console's create-user validation —
four call sites that each used to re-derive it from a pair of app-state sentinels. What is worth
pinning here is that they cannot disagree, and that the routes tell the three refusals apart.
"""

from __future__ import annotations

import asyncio
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
import signing_issuer
from conftest import SIGN_IN_ENV
from fastapi.testclient import TestClient
from rb2.serve.app import build_fastapi_app
from rb2.auth.oidc import OidcDiscoveryError
from rb2.web import WebChannel
from rb2.auth import (
    AuthConfig,
    AuthSessionStore,
    SignInRefused,
    SignInRegistry,
    User,
    auth,
    google_oauth,
)
from rb2.auth.backends import new_session
from rb2.auth.registry import (
    DuplicateProviderError,
    OAuth2SignInProvider,
    PasswordSignInProvider,
)
from rb2.auth.tables import OAUTH_STATES
from rb2.auth_google import GoogleOAuth2Provider


def _google_config() -> AuthConfig:
    return AuthConfig(
        provider=GoogleOAuth2Provider,
        client_id="test-client-id",
        client_secret="test-secret",
        redirect_uri="http://localhost:8100/api/auth/callback/google",
    )


@pytest.fixture
def _clean_env(monkeypatch, tenant):
    """No ambient provider of any kind — every test here states its own.

    `SIGN_IN_ENV` rather than a list spelled out here: this fixture cleared only the Google
    variables, so once a generic OIDC provider existed, a developer with `OIDC_ISSUER` in their
    `.env` failed seven of these tests for reasons unrelated to the code under test.
    """
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    for var in SIGN_IN_ENV:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("LOCAL_PASSWORD_AUTH", raising=False)


def _google_provider() -> OAuth2SignInProvider:
    return OAuth2SignInProvider(_google_config())


def _client(db_conn, **kwargs):
    """An app with auth and the web channel — the latter because `/api/config` is its route."""
    app = build_fastapi_app(
        adapters={}, db=db_conn, extensions={"auth": auth(**kwargs), "web": WebChannel().extension()}
    )
    return TestClient(app)


# -- the registry itself -------------------------------------------------------------------------


def test_two_providers_under_one_name_is_a_boot_error():
    """Named rather than last-wins: one of the two would be unreachable, and finding that out from
    a login that silently went to the wrong issuer is worse than not booting."""
    with pytest.raises(DuplicateProviderError, match="google"):
        SignInRegistry((OAuth2SignInProvider(_google_config()), OAuth2SignInProvider(_google_config())))


def test_the_registry_keeps_the_order_it_was_given():
    """Order is the order a sign-in screen offers them, so it is the app author's to choose."""
    password, google = PasswordSignInProvider(), OAuth2SignInProvider(_google_config())
    assert SignInRegistry((password, google)).names() == ("password", "google")
    assert SignInRegistry((google, password)).names() == ("google", "password")


def test_the_registry_sorts_providers_by_kind():
    registry = SignInRegistry((OAuth2SignInProvider(_google_config()), PasswordSignInProvider()))
    assert [p.name for p in registry.redirect_providers()] == ["google"]
    assert [p.name for p in registry.credentials_providers()] == ["password"]
    assert registry.by_name("google") is not None
    assert registry.by_name("nope") is None
    assert registry.descriptions() == [
        {"name": "google", "display_name": "Google", "kind": "redirect"},
        {"name": "password", "display_name": "Email address and password", "kind": "credentials"},
    ]


def test_an_empty_registry_is_falsy_rather_than_an_error():
    """A server with no provider still verifies embed tokens and still serves its directory — it
    just cannot start a sign-in, which is what it then reports."""
    assert not SignInRegistry()
    assert SignInRegistry().names() == ()


def test_each_password_provider_gets_its_own_windows():
    """The throttle used to live on app state, where its presence doubled as the feature flag. Held
    on the provider, a second credentials provider gets its own counters instead of none."""
    assert PasswordSignInProvider().throttles is not PasswordSignInProvider().throttles


# -- the installer -------------------------------------------------------------------------------


def test_an_explicit_provider_list_is_served_verbatim(_clean_env, db_conn):
    """The order given is the order offered — and it is taken over the environment, not merged with
    it, so a caller who states the list gets exactly the list."""
    app = build_fastapi_app(
        adapters={},
        db=db_conn,
        extensions={
            "auth": auth([PasswordSignInProvider(), OAuth2SignInProvider(_google_config())]),
            "web": WebChannel().extension(),
        },
    )
    with TestClient(app) as client:
        names = [p["name"] for p in client.get("/api/config").json()["authentication"]["providers"]]
        assert names == ["password", "google"]
        # `auth_config` is a view of the registry, so it names the client the registry actually uses.
        assert app.state.auth_config.client_id == "test-client-id"


def test_mixing_an_explicit_list_with_the_config_switches_is_refused():
    """Which one wins, and in what order, would be pure guesswork — so it is a call-site error."""
    with pytest.raises(ValueError, match="not both"):
        auth([PasswordSignInProvider()], password_auth=True)


def test_a_duplicate_name_fails_at_the_call_site_not_at_startup(_clean_env):
    with pytest.raises(DuplicateProviderError):
        auth([OAuth2SignInProvider(_google_config()), OAuth2SignInProvider(_google_config())])


def test_google_oauth_still_works_and_says_it_is_deprecated(_clean_env, db_conn):
    """The name stopped being true when this extension gained a second provider, but an app that
    already calls it must not break on the release that renames it."""
    with pytest.deprecated_call():
        extension = google_oauth(_google_config(), password_auth=True)
    app = build_fastapi_app(adapters={}, db=db_conn, extensions={"auth": extension, "web": WebChannel().extension()})
    with TestClient(app) as client:
        names = [p["name"] for p in client.get("/api/config").json()["authentication"]["providers"]]
        assert names == ["google", "password"]


# -- what the routes do with it ------------------------------------------------------------------


def test_authorize_names_the_provider_in_the_path(_clean_env, db_conn):
    """`/authorize/google` is the parameterized route, not a second endpoint — which is what keeps
    every existing deployment's registered callback URL resolving."""
    with _client(db_conn, auth_config=_google_config()) as client:
        body = client.get("/api/auth/authorize/google").json()
        assert "test-client-id" in body["authorize_url"]
        assert body["state"]


def test_starting_a_sign_in_is_capped_per_address(_clean_env, db_conn, monkeypatch):
    """The one unauthenticated write in the server (ADR 0058): every call mints a state and a PKCE
    verifier and parks a row the hourly sweep is the only thing that removes. Counted per source
    address, which is all a caller who has not signed in yet has."""
    monkeypatch.setenv("RAGBITS_SIGN_IN_STARTS_PER_HOUR", "2")
    with _client(db_conn, auth_config=_google_config()) as client:
        for _ in range(2):
            assert client.get("/api/auth/authorize/google").status_code == 200
        with db_conn.read() as view:
            minted = len(view.prefix(OAUTH_STATES))

        refused = client.get("/api/auth/authorize/google")
        assert refused.status_code == 429
        assert 0 < int(refused.headers["Retry-After"]) <= 3600

        # The point of the cap: a refused call writes nothing. Checking after the mint would have
        # left the row behind and only saved the response.
        with db_conn.read() as view:
            assert len(view.prefix(OAUTH_STATES)) == minted


def test_a_sign_in_cap_is_per_app_not_per_process(_clean_env, db_conn, monkeypatch):
    """The window hangs off the registry, which is this app's — so a second server in the same
    process (an embedding host, this test suite) starts with a full allowance rather than someone
    else's spent one."""
    monkeypatch.setenv("RAGBITS_SIGN_IN_STARTS_PER_HOUR", "1")
    with _client(db_conn, auth_config=_google_config()) as client:
        assert client.get("/api/auth/authorize/google").status_code == 200
        assert client.get("/api/auth/authorize/google").status_code == 429
    with _client(db_conn, auth_config=_google_config()) as second:
        assert second.get("/api/auth/authorize/google").status_code == 200


def test_an_unknown_provider_is_a_404(_clean_env, db_conn):
    with _client(db_conn, auth_config=_google_config()) as client:
        response = client.get("/api/auth/authorize/github")
        assert response.status_code == 404
        assert "github" in response.json()["detail"]


def test_a_credentials_provider_has_no_authorize_url(_clean_env, db_conn):
    """400, not 404: the password provider exists and `/api/config` just said so. Telling a caller
    it does not exist moments later would be the more confusing lie."""
    with _client(db_conn, password_auth=True) as client:
        response = client.get("/api/auth/authorize/password")
        assert response.status_code == 400
        assert "redirect" in response.json()["detail"]


def test_a_server_with_no_providers_says_it_is_unconfigured(_clean_env, db_conn):
    """503 rather than 404 — this server may serve google once someone configures it, which is a
    different answer from "there is no such provider"."""
    with _client(db_conn) as client:
        assert client.get("/api/auth/authorize/google").status_code == 503


def test_a_password_only_server_has_no_google_to_authorize(_clean_env, db_conn):
    """404, not 503: this server *is* configured for sign-in and google is simply not one of the
    providers it serves. The distinction is the whole reason there are two statuses."""
    with _client(db_conn, password_auth=True) as client:
        assert client.get("/api/auth/authorize/google").status_code == 404


def test_a_denied_consent_bounces_before_the_provider_is_resolved(_clean_env, db_conn):
    """A user who clicked "cancel" lands somewhere sensible rather than on an error page about a
    provider name they never typed — so the error check comes first."""
    with _client(db_conn) as client:
        response = client.get("/api/auth/callback/whatever?error=access_denied", follow_redirects=False)
        assert response.status_code == 302
        assert response.headers["location"] == "/"


def test_a_bounce_lands_inside_this_agent_not_on_the_launcher(_clean_env, db_conn, monkeypatch):
    """The fallback is *this server's* home, never a bare ``/``.

    Every agent behind the launcher is served under ``…/{agent}/`` on an origin it shares with the
    launcher's console. A bare ``/`` sent someone signing in to the *chat* onto the console, which
    now answers with an administrator login screen — a successful sign-in that looks like a failed
    one aimed at the wrong system.
    """
    monkeypatch.setenv("BASE_URL", "http://localhost:8000/travel")
    with _client(db_conn) as client:
        response = client.get("/api/auth/callback/whatever?error=access_denied", follow_redirects=False)
        assert response.status_code == 302
        assert response.headers["location"] == "/travel/"


# -- the one fact, published four ways -----------------------------------------------------------


def test_the_config_describes_every_provider_it_serves(_clean_env, db_conn):
    with _client(db_conn, auth_config=_google_config(), password_auth=True) as client:
        authentication = client.get("/api/config").json()["authentication"]
        assert authentication["providers"] == [
            {"name": "google", "display_name": "Google", "kind": "redirect"},
            {"name": "password", "display_name": "Email address and password", "kind": "credentials"},
        ]
        # Derived from the same registry, for the clients that already parse them.
        assert authentication["auth_types"] == ["oauth2", "password"]
        assert authentication["oauth2_providers"] == ["google"]


def test_a_password_only_server_advertises_no_redirect_provider(_clean_env, db_conn):
    with _client(db_conn, password_auth=True) as client:
        authentication = client.get("/api/config").json()["authentication"]
        assert authentication["providers"] == [
            {"name": "password", "display_name": "Email address and password", "kind": "credentials"}
        ]
        assert authentication["auth_types"] == ["password"]
        assert authentication["oauth2_providers"] == []


def test_a_server_with_no_provider_publishes_no_sign_in(_clean_env, db_conn):
    with _client(db_conn) as client:
        assert client.get("/api/config").json()["authentication"] == {
            "enabled": False,
            "auth_types": [],
            "oauth2_providers": [],
        }


def test_the_directory_header_and_the_config_name_the_same_providers(_clean_env, db_conn, launcher):
    """The header the console reads and the description the SPA reads are one registry, so they
    cannot drift — which is the whole point of the seam."""
    with _client(db_conn, auth_config=_google_config(), password_auth=True) as client:
        listed = client.get("/api/auth/admin/users", headers=launcher.headers(SCOPE_ADMIN))
        assert listed.status_code == 200
        header = listed.headers["x-ragbits-directory-providers"].split(",")
        described = [p["name"] for p in client.get("/api/config").json()["authentication"]["providers"]]
        assert header == described == ["google", "password"]


# -- the provider list a client reads before it can sign in ---------------------------------------


def test_the_providers_endpoint_lists_every_way_in(_clean_env, db_conn):
    with _client(db_conn, providers=[OAuth2SignInProvider(_google_config()), PasswordSignInProvider()]) as client:
        assert client.get("/api/auth/providers").json() == [
            {"name": "google", "display_name": "Google", "kind": "redirect"},
            {"name": "password", "display_name": "Email address and password", "kind": "credentials"},
        ]


def test_the_providers_endpoint_needs_no_web_channel(_clean_env, db_conn):
    """The reason it exists: `/api/config` is the *web channel's* route, so a server that installs
    sign-in without the chat SPA has every auth route and, without this one, no way to learn which
    providers they answer for — unguessable once an operator names an OIDC issuer."""
    app = build_fastapi_app(adapters={}, db=db_conn, extensions={"auth": auth(providers=[PasswordSignInProvider()])})
    with TestClient(app) as client:
        assert client.get("/api/config").status_code == 404  # noqa: PLR2004
        assert client.get("/api/auth/providers").json() == [
            {"name": "password", "display_name": "Email address and password", "kind": "credentials"}
        ]


def test_the_providers_endpoint_answers_before_a_caller_is_signed_in(_clean_env, db_conn):
    """Unauthenticated, necessarily — it is what a caller reads *before* signing in. It discloses
    nothing `/api/config` does not already hand to an anonymous browser."""
    with _client(db_conn, providers=[OAuth2SignInProvider(_google_config())]) as client:
        assert client.get("/api/auth/user").status_code == 401  # noqa: PLR2004
        assert client.get("/api/auth/providers").status_code == 200  # noqa: PLR2004


def test_a_server_with_no_provider_lists_none_rather_than_refusing(_clean_env, db_conn):
    """An empty list is a real answer: this server signs nobody in, and a client that renders
    nothing is correct. The 503 belongs to `/authorize/{provider}`, where a caller asked to *do*
    something that cannot be done."""
    with _client(db_conn) as client:
        assert client.get("/api/auth/providers").json() == []
        assert client.get("/api/auth/authorize/google").status_code == 503  # noqa: PLR2004


def test_the_providers_endpoint_and_the_config_cannot_disagree(_clean_env, db_conn):
    """One `registry.descriptions()` call behind both, so a fourth publication of this fact cannot
    drift from the other three."""
    with _client(db_conn, providers=[OAuth2SignInProvider(_google_config()), PasswordSignInProvider()]) as client:
        listed = client.get("/api/auth/providers").json()
        described = client.get("/api/config").json()["authentication"]["providers"]
    assert listed == described


# -- Google is verified too (ADR 0072) -----------------------------------------------------------


def _google_sign_in(
    client, respx_mock, *, claims, audience="test-client-id", issuer="https://accounts.google.com", **token_overrides
):
    """One Google round trip against a signing double. Returns the callback response.

    ``token_overrides`` edit the minted token's registered claims (``exp``, ``iat``…), for the tests
    about what the relying party tolerates rather than what the token says."""
    respx_mock.get("https://www.googleapis.com/oauth2/v3/certs").mock(
        return_value=httpx.Response(200, json=signing_issuer.jwks())
    )
    started = client.get("/api/auth/authorize/google").json()
    nonce = parse_qs(urlsplit(started["authorize_url"]).query)["nonce"][0]
    respx_mock.post("https://oauth2.googleapis.com/token").mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "at-1",
                "id_token": signing_issuer.id_token(
                    issuer=issuer, audience=audience, nonce=nonce, claims=claims, **token_overrides
                ),
            },
        )
    )
    return client.get(f"/api/auth/callback/google?code=the-code&state={started['state']}", follow_redirects=False)


@pytest.mark.parametrize("binding", [None, "wrong-browser"])
def test_callback_from_another_browser_cannot_consume_state(_clean_env, db_conn, monkeypatch, binding):
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    with _client(db_conn, providers=[_google_provider()]) as client:
        started = client.get("/api/auth/authorize/google")
        state = started.json()["state"]
        cookie = client.cookies.get("rb2.oauth_state")
        assert cookie
        assert "httponly" in started.headers["set-cookie"].lower()
        client.cookies.clear()
        if binding is not None:
            client.cookies.set("rb2.oauth_state", binding)
        refused = client.get(f"/api/auth/callback/google?code=attacker-code&state={state}", follow_redirects=False)
        assert refused.status_code == 400  # noqa: PLR2004
        assert "browser" in refused.json()["detail"]
        assert "session_id=" not in refused.headers.get("set-cookie", "")
        consumed = asyncio.run(AuthSessionStore(db_conn).consume_oauth_state(state))
        assert consumed.valid


def test_a_google_sign_in_verifies_the_id_token_against_googles_published_certs(_clean_env, db_conn, monkeypatch):
    """Google is the default provider and the one whose `hd` claim decides a shared tenant, so it is
    not the one to leave on unverified claims — its issuer and key set are two more constants beside
    the three endpoints it already names."""
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    with respx.mock(assert_all_called=False) as respx_mock, _client(db_conn, providers=[_google_provider()]) as client:
        claims = {"sub": "g-1", "email": "ada@acme.example", "email_verified": True, "hd": "acme.example"}
        assert _google_sign_in(client, respx_mock, claims=claims).status_code == 302  # noqa: PLR2004
        assert client.get("/api/auth/user").json()["email"] == "ada@acme.example"
        assert client.cookies.get("rb2.oauth_state") is None


def test_the_hosted_domain_that_decides_the_tenant_comes_from_the_verified_token(_clean_env, db_conn, monkeypatch):
    """`hd` is not a display detail: `derive_tenant_key` makes it a tenant *shared* by everyone who
    carries it — the outer isolation boundary for every conversation and memory row (ADR 0045). It
    used to be read off an unsigned REST body."""
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    with respx.mock(assert_all_called=False) as respx_mock, _client(db_conn, providers=[_google_provider()]) as client:
        claims = {"sub": "g-2", "email": "grace@acme.example", "email_verified": True, "hd": "acme.example"}
        assert _google_sign_in(client, respx_mock, claims=claims).status_code == 302  # noqa: PLR2004

    store = AuthSessionStore(db_conn)
    account = asyncio.run(store.account_for_address("grace@acme.example"))
    assert asyncio.run(store.account_tenant(account)) == "acme.example"


def test_a_google_token_from_the_bare_issuer_spelling_is_accepted(_clean_env, db_conn, monkeypatch):
    """Google genuinely mints both `https://accounts.google.com` and the bare host, which is why the
    rule is a tuple of issuers — a single-string one would refuse real tokens at random."""
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    with respx.mock(assert_all_called=False) as respx_mock, _client(db_conn, providers=[_google_provider()]) as client:
        claims = {"sub": "g-3", "email": "bare@acme.example", "email_verified": True}
        landed = _google_sign_in(client, respx_mock, claims=claims, issuer="accounts.google.com")
        assert landed.status_code == 302  # noqa: PLR2004


def test_a_google_token_from_a_lookalike_issuer_is_refused(_clean_env, db_conn, monkeypatch):
    """`accounts.google.com.attacker.example` starts with the accepted spelling and is not it."""
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    with respx.mock(assert_all_called=False) as respx_mock, _client(db_conn, providers=[_google_provider()]) as client:
        claims = {"sub": "g-4", "email": "evil@acme.example", "email_verified": True}
        landed = _google_sign_in(client, respx_mock, claims=claims, issuer="accounts.google.com.attacker.example")
        assert landed.status_code == 401  # noqa: PLR2004


def test_the_clock_skew_setting_reaches_the_google_provider_too(_clean_env, db_conn, monkeypatch):
    """The three tuning settings are the relying party's, not the issuer's (ADR 0072): a Google-only
    deployment whose clock has drifted gets the same knob the generic provider gets. The default
    minute covers a token 30 s past `exp`; a provider built with 5 s does not."""
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    claims = {"sub": "g-6", "email": "late@acme.example", "email_verified": True}
    stale = {"exp": int(time.time()) - 30, "iat": int(time.time()) - 330}

    with respx.mock(assert_all_called=False) as respx_mock, _client(db_conn, providers=[_google_provider()]) as client:
        assert _google_sign_in(client, respx_mock, claims=claims, **stale).status_code == 302  # noqa: PLR2004

    tight = OAuth2SignInProvider(_google_config(), clock_skew_s=5)
    with respx.mock(assert_all_called=False) as respx_mock, _client(db_conn, providers=[tight]) as client:
        assert _google_sign_in(client, respx_mock, claims=claims, **stale).status_code == 401  # noqa: PLR2004


def test_a_google_token_for_another_client_is_refused(_clean_env, db_conn, monkeypatch):
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    with respx.mock(assert_all_called=False) as respx_mock, _client(db_conn, providers=[_google_provider()]) as client:
        claims = {"sub": "g-5", "email": "aud@acme.example", "email_verified": True}
        landed = _google_sign_in(client, respx_mock, claims=claims, audience="somebody-elses-client-id")
        assert landed.status_code == 401  # noqa: PLR2004


# -- the application's own user model --------------------------------------------------------------


class _AcmeUser(User):
    department: str = ""
    #: Server-side only: what the directory said about this person, never shown to the browser.
    cost_center: str = ""
    public_fields = frozenset({"department"})


def _acme_user(claims: dict) -> _AcmeUser:
    base = GoogleOAuth2Provider.create_user_from_data(claims)
    return _AcmeUser(**base.model_dump(), department=str(claims.get("hd", "")))


def test_a_sign_in_builds_the_apps_user_model_and_the_user_route_reports_its_fields(_clean_env, db_conn, monkeypatch):
    """The factory the app hands its provider decides what a user *is* here; `user_model` is how the
    session row comes back as that type and how `/api/auth/user` learns which fields to report."""
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")
    provider = OAuth2SignInProvider(_google_config(), user_factory=_acme_user)
    with (
        respx.mock(assert_all_called=False) as respx_mock,
        _client(db_conn, providers=[provider], user_model=_AcmeUser) as client,
    ):
        claims = {"sub": "g-9", "email": "ada@acme.example", "email_verified": True, "hd": "acme.example"}
        assert _google_sign_in(client, respx_mock, claims=claims).status_code == 302  # noqa: PLR2004
        me = client.get("/api/auth/user").json()
        assert me["department"] == "acme.example"
        assert "metadata" not in me
        assert "cost_center" not in me
        session_id = client.cookies.get("session_id")

    restored = asyncio.run(AuthSessionStore(db_conn, user_model=_AcmeUser).get_session(session_id))
    assert restored is not None
    assert isinstance(restored.user, _AcmeUser)
    assert restored.user.department == "acme.example"
    # The default store is what every reader had before `user_model` existed: a plain `User`.
    plain = asyncio.run(AuthSessionStore(db_conn).get_session(session_id))
    assert plain is not None
    assert type(plain.user) is User


def test_the_shipped_google_provider_is_untouched_by_an_apps_factory():
    """`with_user_factory` copies: the constant is shared by every app in the process."""
    OAuth2SignInProvider(_google_config(), user_factory=_acme_user)
    assert type(GoogleOAuth2Provider.create_user_from_data({"sub": "g-1", "email": "a@b.example"})) is User


def test_a_session_another_provider_wrote_is_restored_as_the_apps_model(db_conn):
    """A password login knows no app factory and writes a plain `User`; read back under the app's
    model it validates with that model's defaults, which is why those fields must have them."""
    session = new_session(User(user_id="acme-local", username="local"), provider="password", expiry_hours=1)
    session_id = asyncio.run(AuthSessionStore(db_conn).create_session(session))

    restored = asyncio.run(AuthSessionStore(db_conn, user_model=_AcmeUser).get_session(session_id))

    assert restored is not None
    assert isinstance(restored.user, _AcmeUser)
    assert restored.user.department == ""


@pytest.mark.parametrize("model", [int, "AcmeUser", object])
def test_a_user_model_that_is_not_a_user_is_refused_at_the_call_site(model):
    with pytest.raises(TypeError, match="user_model"):
        auth([PasswordSignInProvider()], user_model=model)


def test_a_user_model_publishing_a_field_it_does_not_declare_is_refused_at_the_call_site():
    class _Misspelt(User):
        department: str = ""
        public_fields = frozenset({"departmnet"})

    with pytest.raises(TypeError, match="departmnet"):
        auth([PasswordSignInProvider()], user_model=_Misspelt)


def test_a_user_model_whose_extra_fields_lack_defaults_is_refused_at_the_call_site():
    """A row the password login wrote is a plain User; a model that cannot read it would break
    every such session on the first request, so it is refused where the app declares it."""

    class _Strict(User):
        department: str

    with pytest.raises(TypeError, match="defaults"):
        auth([PasswordSignInProvider()], user_model=_Strict)


def test_a_factory_may_be_a_coroutine_function(_clean_env, db_conn, monkeypatch):
    """An app that asks a directory who this person is awaits the answer inside its factory."""
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")

    async def acme_user_from_directory(claims: dict) -> _AcmeUser:
        await asyncio.sleep(0)
        return _acme_user(claims)

    provider = OAuth2SignInProvider(_google_config(), user_factory=acme_user_from_directory)
    with (
        respx.mock(assert_all_called=False) as respx_mock,
        _client(db_conn, providers=[provider], user_model=_AcmeUser) as client,
    ):
        claims = {"sub": "g-10", "email": "lin@acme.example", "email_verified": True, "hd": "acme.example"}
        assert _google_sign_in(client, respx_mock, claims=claims).status_code == 302  # noqa: PLR2004
        assert client.get("/api/auth/user").json()["department"] == "acme.example"


def test_a_factorys_refusal_reaches_the_browser_with_its_status(_clean_env, db_conn, monkeypatch):
    """`SignInRefused` is the application's answer, and the callback says it in the app's words and status."""
    monkeypatch.setenv("BASE_URL", "http://localhost:8100")

    def refusing(claims: dict) -> User:
        raise SignInRefused("outside the allowlist")

    provider = OAuth2SignInProvider(_google_config(), user_factory=refusing)
    with (
        respx.mock(assert_all_called=False) as respx_mock,
        _client(db_conn, providers=[provider]) as client,
    ):
        claims = {"sub": "g-3", "email": "eve@acme.example", "email_verified": True}
        response = _google_sign_in(client, respx_mock, claims=claims)
    assert response.status_code == 403  # noqa: PLR2004
    assert response.json()["detail"] == "outside the allowlist"
    assert client.cookies.get("session_id") is None
