"""The launcher's login hook, hosted by rb2-auth (ADR 0154).

The launcher verified the person; the hook maps them to an application account and session with
the declared provider's own factory, answers with the profile the launcher expects, and refuses
what the application refuses.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from conftest import SIGN_IN_ENV
from fastapi.testclient import TestClient
from rb2.auth import AuthConfig, AuthSessionStore, LauncherSignInProvider, SignInRefused, User, auth
from rb2.auth.launcher_login import HOOK_PATH, HOOK_SCOPE, LauncherLogin, launcher_sign_in_description
from rb2.auth.registry import OAuth2SignInProvider, PasswordSignInProvider
from rb2.auth.session_store import SESSIONS
from rb2.auth_google import GoogleOAuth2Provider
from rb2.core.extension import Extension, Policy
from rb2.serve.app import build_fastapi_app
from rb2.serve.identity import Absent, IdentityContribution, IdentityOutcome
from rb2.serve.routes import api_endpoints
from rb2.web import WebChannel


class _AcmeUser(User):
    department: str = ""


def _acme_user(claims: dict) -> _AcmeUser:
    domain = claims["email"].rsplit("@", 1)[-1]
    if domain == "blocked.example":
        raise SignInRefused("outside the allowlist")
    if domain == "flaky.example":
        raise SignInRefused("the group service is unavailable; try again", status_code=503)
    base = GoogleOAuth2Provider.create_user_from_data(claims)
    return _AcmeUser(**base.model_dump(), department=domain)


def _google() -> OAuth2SignInProvider:
    config = AuthConfig(
        provider=GoogleOAuth2Provider,
        client_id="test-client-id",
        client_secret="test-secret",
        redirect_uri="http://localhost:8100/api/auth/callback/google",
    )
    return OAuth2SignInProvider(config, user_factory=_acme_user)


@pytest.fixture
def _clean_env(monkeypatch, tenant):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    for var in SIGN_IN_ENV:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("LOCAL_PASSWORD_AUTH", raising=False)


def _client(db_conn, *, raise_server_exceptions: bool = True, **kwargs):
    app = build_fastapi_app(
        adapters={}, db=db_conn, extensions={"auth": auth(**kwargs), "web": WebChannel().extension()}
    )
    return TestClient(app, raise_server_exceptions=raise_server_exceptions)


def _login(email: str = "ada@acme.example", provider: str = "google", **overrides) -> dict:
    return {
        "version": 1,
        "provider": provider,
        "subject": f"sub-{email}",
        "email": email,
        "email_verified": True,
        "access_token": "at-1",
        "refresh_token": "rt-1",
        "expires_in": 3600,
        **overrides,
    }


def test_the_hook_builds_the_apps_user_and_answers_the_launcher(_clean_env, db_conn, launcher):
    seen: list[LauncherLogin] = []

    async def on_login(login: LauncherLogin) -> None:
        seen.append(login)

    def console_role(user: User) -> str:
        return "admin" if user.department == "acme.example" else ""  # type: ignore[attr-defined]

    with _client(
        db_conn, providers=[_google()], user_model=_AcmeUser, console_role=console_role, on_login=on_login
    ) as client:
        response = client.post(HOOK_PATH, json=_login(), headers=launcher.headers(HOOK_SCOPE))
    assert response.status_code == 200  # noqa: PLR2004
    profile = response.json()
    assert profile["email"] == "ada@acme.example"
    assert profile["console_role"] == "admin"
    assert profile["user_id"] and profile["session_id"]

    restored = asyncio.run(AuthSessionStore(db_conn, user_model=_AcmeUser).get_session(profile["session_id"]))
    assert restored is not None
    assert isinstance(restored.user, _AcmeUser)
    assert (restored.user.department, restored.user.user_id, restored.provider) == (
        "acme.example",
        profile["user_id"],
        "google",
    )

    [login] = seen
    assert login.session_id == profile["session_id"]
    assert login.user.user_id == profile["user_id"]
    assert login.login.refresh_token is not None
    assert login.login.refresh_token.get_secret_value() == "rt-1"


def test_a_launcher_provider_needs_no_client_to_admit_the_launchers_sign_in(_clean_env, db_conn, launcher):
    google = LauncherSignInProvider(GoogleOAuth2Provider, user_factory=_acme_user)
    with _client(db_conn, providers=[google], user_model=_AcmeUser) as client:
        response = client.post(HOOK_PATH, json=_login(), headers=launcher.headers(HOOK_SCOPE))
        config = client.get("/api/config").json()
    assert response.status_code == 200  # noqa: PLR2004
    restored = asyncio.run(AuthSessionStore(db_conn, user_model=_AcmeUser).get_session(response.json()["session_id"]))
    assert restored is not None
    assert (restored.user.department, restored.provider) == ("acme.example", "google")  # type: ignore[attr-defined]
    assert config["authentication"]["authority"] == "launcher"
    assert config["authentication"]["providers"] == []


def test_the_hook_is_inert_without_a_launcher_signature(_clean_env, db_conn, launcher):
    with _client(db_conn, providers=[_google()]) as client:
        assert client.post(HOOK_PATH, json=_login()).status_code == 401  # noqa: PLR2004
        other_scope = client.post(HOOK_PATH, json=_login(), headers=launcher.headers("admin"))
        assert other_scope.status_code == 401  # noqa: PLR2004


@pytest.mark.parametrize(
    ("login", "status"),
    [
        (_login(provider="corp"), 403),
        (_login(email_verified=False), 403),
        (_login(email="eve@blocked.example"), 403),
        (_login(email="eve@flaky.example"), 503),
    ],
)
def test_the_hook_refuses_what_the_application_refuses(_clean_env, db_conn, launcher, login, status):
    """Undeclared providers and unverified addresses are refused by the host; the factory's own
    refusals keep the status the application chose."""
    with _client(db_conn, providers=[_google(), PasswordSignInProvider()]) as client:
        response = client.post(HOOK_PATH, json=login, headers=launcher.headers(HOOK_SCOPE))
    assert response.status_code == status
    assert "session_id" not in response.json()


@pytest.mark.parametrize(
    ("failure", "status"),
    [(RuntimeError("the vault is down"), 500), (SignInRefused("no credential vault; try again", status_code=503), 503)],
)
def test_a_failing_login_callback_takes_the_session_back(_clean_env, db_conn, launcher, failure, status):
    """The session is written before the application's callbacks run; when one fails the sign-in
    is refused as a whole, and the row it would have left in `auth/sessions` goes with it."""

    async def on_login(login: LauncherLogin) -> None:
        raise failure

    with db_conn.read() as view:
        before = {key for key, _ in view.prefix(SESSIONS)}
    with _client(db_conn, providers=[_google()], on_login=on_login, raise_server_exceptions=False) as client:
        response = client.post(HOOK_PATH, json=_login(), headers=launcher.headers(HOOK_SCOPE))
    assert response.status_code == status
    assert "session_id" not in response.text
    with db_conn.read() as view:
        assert {key for key, _ in view.prefix(SESSIONS)} == before


def test_no_console_role_rule_means_no_opinion(_clean_env, db_conn, launcher):
    with _client(db_conn, providers=[_google()]) as client:
        profile = client.post(HOOK_PATH, json=_login(), headers=launcher.headers(HOOK_SCOPE)).json()
    assert "console_role" not in profile

    with _client(db_conn, providers=[_google()], console_role=lambda user: "") as client:
        profile = client.post(HOOK_PATH, json=_login(), headers=launcher.headers(HOOK_SCOPE)).json()
    assert profile["console_role"] == ""


def test_the_hook_reports_the_id_the_applications_principals_carry(_clean_env, db_conn, launcher):
    """What the launcher links its account to (ADR 0222): the application's key where it keeps its
    own, the auth store's otherwise."""
    with _client(db_conn, providers=[_google()]) as client:
        profile = client.post(HOOK_PATH, json=_login(), headers=launcher.headers(HOOK_SCOPE)).json()
    assert profile["account_id"] == profile["user_id"]

    # Another person: the first sign-in recorded Ada's key, and a changed key is refused (ADR 0235).
    with _client(db_conn, providers=[_google()], account_id=lambda user: f"google_{user.subject}") as client:
        profile = client.post(HOOK_PATH, json=_login("cy@acme.example"), headers=launcher.headers(HOOK_SCOPE)).json()
    assert profile["account_id"].startswith("google_") and profile["account_id"] != profile["user_id"]


def test_behind_the_launcher_the_config_names_the_launchers_providers(_clean_env, db_conn, monkeypatch):
    monkeypatch.setenv("RAGBITS_AUTH_PROVIDERS", json.dumps([{"name": "google", "display_name": "Google"}]))
    with _client(db_conn, providers=[_google()]) as client:
        described = client.get("/api/config").json()["authentication"]
    assert described["authority"] == "launcher"
    assert described["providers"] == [{"name": "google", "display_name": "Google", "kind": "redirect"}]
    assert "auth_types" not in described


@pytest.mark.parametrize(
    ("providers", "offered"),
    [
        ([{"name": "google", "kind": "oidc"}], False),
        ([{"name": "google", "kind": "oidc"}, {"name": "microsoft", "kind": "oidc"}], True),
        ([{"name": "google", "kind": "oidc"}, {"name": "password", "kind": "credentials"}], True),
        ([{"name": "password", "kind": "credentials"}], False),
        ([{"name": "developer", "kind": "developer"}, {"name": "password", "kind": "credentials"}], False),
    ],
)
def test_sign_in_methods_are_offered_only_when_there_is_another_to_link(
    providers: list[dict[str, str]], offered: bool
) -> None:
    described = launcher_sign_in_description(providers, roles=[])
    assert ("account_links_url" in described) is offered


def test_an_unadmitted_password_form_leaves_a_single_provider_nothing_to_link(
    _clean_env: None, db_conn: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "RAGBITS_AUTH_PROVIDERS",
        json.dumps([{"name": "google", "kind": "oidc"}, {"name": "password", "kind": "credentials"}]),
    )
    with _client(db_conn, providers=[_google()]) as client:
        described = client.get("/api/config").json()["authentication"]
    assert "account_links_url" not in described


class _AppProvider:
    """An application's own principal resolution, the kind that reads the launcher's assertion."""

    async def resolve(self, request) -> IdentityOutcome:
        return Absent()


def _app_identity() -> Extension:
    return Extension(
        id="app_identity", policy=Policy(identity=lambda: IdentityContribution(providers=[_AppProvider()]))
    )


def test_an_app_with_its_own_identity_provider_leaves_the_seam_to_it(_clean_env, db_conn):
    app = build_fastapi_app(
        adapters={},
        db=db_conn,
        extensions={"auth": auth(providers=[_google()], contribute_identity=False), "app_identity": _app_identity()},
    )
    with TestClient(app):
        assert [type(provider).__name__ for provider in app.state.identity_providers] == ["_AppProvider"]
    paths = {path for path, _method in api_endpoints(app.routes)}
    assert {HOOK_PATH, "/api/auth/admin/users", "/api/auth/admin/users/{user_id}"} <= paths
    assert not {"/api/auth/login", "/api/auth/user", "/api/auth/authorize/{provider}", "/api/auth/logout"} & paths


def test_two_identity_contributors_are_still_refused(_clean_env, db_conn):
    with pytest.raises(ValueError, match="both contribute identity"):
        build_fastapi_app(
            adapters={}, db=db_conn, extensions={"auth": auth(providers=[_google()]), "app_identity": _app_identity()}
        )


def test_a_role_callback_alone_uses_the_default_launcher_identity(_clean_env, db_conn, launcher):
    seen = []

    async def on_login(login):
        seen.append(login.user.user_id)

    with _client(db_conn, console_role=lambda user: "admin", on_login=on_login) as client:
        # Its own address: another provider's identity at an address already in use is refused,
        # not joined (ADR 0237).
        login = _login(email="bo@acme.example", provider="company")
        profile = client.post(HOOK_PATH, json=login, headers=launcher.headers(HOOK_SCOPE)).json()
        assert profile["console_role"] == "admin"
        assert profile["session_id"] and seen == [profile["user_id"]]


def test_a_factory_may_build_the_hook_user_asynchronously(_clean_env, db_conn, launcher):
    async def factory(claims):
        return _acme_user(claims)

    provider = LauncherSignInProvider(GoogleOAuth2Provider, user_factory=factory)
    with _client(db_conn, providers=[provider], user_model=_AcmeUser) as client:
        response = client.post(HOOK_PATH, json=_login(), headers=launcher.headers(HOOK_SCOPE))
        assert response.status_code == 200
        session = asyncio.run(
            AuthSessionStore(db_conn, user_model=_AcmeUser).get_session(response.json()["session_id"])
        )
        assert session.user.department == "acme.example"
