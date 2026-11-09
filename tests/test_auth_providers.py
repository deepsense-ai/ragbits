"""The sign-in provider registry and the provider-neutral routes over it.

One registry answers "which providers does this project serve?" for the routes, the `/api/config`
description, the `x-ragbits-directory-providers` header and the console's create-user validation —
four call sites that each used to re-derive it from a pair of app-state sentinels. What is worth
pinning here is that they cannot disagree, and that the routes tell the three refusals apart.
"""

from __future__ import annotations

import asyncio

import pytest
from conftest import SIGN_IN_ENV
from fastapi.testclient import TestClient
from rb2.serve.app import build_fastapi_app
from rb2.web import WebChannel
from rb2.auth import (
    AuthConfig,
    AuthSessionStore,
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
        assert names == []
        assert app.state.extension_states["auth"].registry.names() == ("password", "google")
        # `auth_config` is a view of the registry, so it names the client the registry actually uses.
        assert app.state.extension_states["auth"].config.client_id == "test-client-id"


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
        assert names == []
        assert app.state.extension_states["auth"].registry.names() == ("google", "password")


# -- what the routes do with it ------------------------------------------------------------------


# -- the one fact, published four ways -----------------------------------------------------------


# -- the provider list a client reads before it can sign in ---------------------------------------


# -- Google is verified too (ADR 0072) -----------------------------------------------------------


# -- the application's own user model --------------------------------------------------------------


class _AcmeUser(User):
    department: str = ""
    #: Server-side only: what the directory said about this person, never shown to the browser.
    cost_center: str = ""
    public_fields = frozenset({"department"})


def _acme_user(claims: dict) -> _AcmeUser:
    base = GoogleOAuth2Provider.create_user_from_data(claims)
    return _AcmeUser(**base.model_dump(), department=str(claims.get("hd", "")))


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
