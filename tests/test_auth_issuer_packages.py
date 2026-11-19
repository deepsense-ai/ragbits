"""The issuer distributions — rb2-auth-google, -slack, -github — and how rb2-auth
finds them (ADR 0165).

Google's own flow is pinned in `test_auth_providers.py`; what is new here is that an issuer is found
through an entry point rather than named by `rb2.auth`, that Slack's workspace is both its tenant
and its admission rule, and that GitHub — with no ID token — reads identity off its API and nowhere
else.
"""

from __future__ import annotations

import asyncio
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
import signing_issuer
from auth_protocol import complete_provider, principal_route, start_provider
from conftest import SIGN_IN_ENV
from fastapi.testclient import TestClient
from rb2.auth import AuthConfig, AuthSessionStore, OAuth2Provider, OAuth2SignInProvider, auth
from rb2.auth.launcher_login import HOOK_PATH, HOOK_SCOPE, LinkProvider
from rb2.auth.registry import ClaimsSignInProvider
from rb2.auth_github import GitHubSignInProvider
from rb2.auth_slack import TEAM_CLAIM, SlackOAuth2Provider, for_team
from rb2.serve.app import build_fastapi_app
from rb2.web import WebChannel

BASE = "http://localhost:8100"


@pytest.fixture
def _clean_env(monkeypatch, tenant):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    monkeypatch.delenv("LOCAL_PASSWORD_AUTH", raising=False)
    for var in SIGN_IN_ENV:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("BASE_URL", BASE)


def _client(db_conn, **kwargs):
    app = build_fastapi_app(
        adapters={}, db=db_conn, extensions={"auth": auth(**kwargs), "web": WebChannel().extension()}
    )
    principal_route(app)
    return TestClient(app)


def _tenant_of(db_conn, address: str) -> str:
    store = AuthSessionStore(db_conn)
    return asyncio.run(store.account_tenant(asyncio.run(store.account_for_address(address))))


# -- discovery -----------------------------------------------------------------------------------


def test_every_installed_and_configured_issuer_is_offered_in_entry_point_order(_clean_env, db_conn, monkeypatch):
    for prefix in ("GOOGLE", "SLACK", "GITHUB"):
        monkeypatch.setenv(f"{prefix}_CLIENT_ID", f"{prefix.lower()}-id")
        monkeypatch.setenv(f"{prefix}_CLIENT_SECRET", f"{prefix.lower()}-secret")
    with _client(db_conn) as client:
        assert client.app.state.extension_states["auth"].registry.names() == ("github", "google", "slack")


def test_an_installed_but_unconfigured_issuer_is_not_offered(_clean_env, db_conn, monkeypatch):
    monkeypatch.setenv("SLACK_CLIENT_ID", "slack-id")  # no secret: not configured
    with _client(db_conn) as client:
        assert client.app.state.extension_states["auth"].registry.names() == ()


def test_the_id_token_seat_refuses_an_issuer_that_mints_none():
    no_id_token = OAuth2Provider(
        name="plain",
        display_name="Plain",
        authorize_url="https://plain.example/authorize",
        token_url="https://plain.example/token",
        scopes=[],
        user_factory=lambda claims: None,
    )
    config = AuthConfig(provider=no_id_token, client_id="id", client_secret="secret", redirect_uri=BASE)
    with pytest.raises(ValueError, match="no ID token"):
        OAuth2SignInProvider(config)


# -- Slack ---------------------------------------------------------------------------------------


def _slack(provider: OAuth2Provider = SlackOAuth2Provider) -> OAuth2SignInProvider:
    return OAuth2SignInProvider(
        AuthConfig(
            provider=provider,
            client_id="slack-id",
            client_secret="slack-secret",
            redirect_uri=f"{BASE}/api/auth/callback/slack",
        )
    )


def _slack_sign_in(client, respx_mock, *, claims):
    respx_mock.get("https://slack.com/openid/connect/keys").mock(
        return_value=httpx.Response(200, json=signing_issuer.jwks())
    )
    started = start_provider(client, "slack")
    query = parse_qs(urlsplit(started["authorize_url"]).query)
    respx_mock.post("https://slack.com/api/openid.connect.token").mock(
        return_value=httpx.Response(
            200,
            json={
                "ok": True,
                "access_token": "xoxp-1",
                "id_token": signing_issuer.id_token(
                    issuer="https://slack.com", audience="slack-id", nonce=query["nonce"][0], claims=claims
                ),
            },
        )
    )
    landed = complete_provider(client, "slack")
    return query, landed


def _slack_claims(team: str, email: str = "ada@slack-issuer.example") -> dict:
    return {"sub": "U1", "email": email, "email_verified": True, "name": "Ada", TEAM_CLAIM: team}


def test_a_slack_sign_in_lands_in_its_workspaces_tenant(_clean_env, db_conn):
    with respx.mock(assert_all_called=False) as respx_mock, _client(db_conn, providers=[_slack()]) as client:
        _, landed = _slack_sign_in(client, respx_mock, claims=_slack_claims("T1"))
        assert landed.status_code == 302  # noqa: PLR2004
        assert client.get("/test/principal").json()["email"] == "ada@slack-issuer.example"
    assert _tenant_of(db_conn, "ada@slack-issuer.example") == "slack:T1"


def test_a_workspace_restricted_slack_asks_for_that_workspace_and_refuses_another(_clean_env, db_conn):
    with respx.mock(assert_all_called=False) as respx_mock, _client(db_conn, providers=[_slack(for_team("T1"))]) as c:
        query, landed = _slack_sign_in(c, respx_mock, claims=_slack_claims("T2", "eve@other.example"))
        assert query["team"] == ["T1"]
        assert landed.status_code == 403  # noqa: PLR2004
        assert "session_id" not in c.cookies


def test_the_shipped_slack_constant_is_untouched_by_a_restriction():
    for_team("T1")
    assert SlackOAuth2Provider.authorize_params == {}


# -- GitHub --------------------------------------------------------------------------------------


def _github(**kwargs) -> GitHubSignInProvider:
    return GitHubSignInProvider(
        client_id="gh-id", client_secret="gh-secret", redirect_uri=f"{BASE}/api/auth/callback/github", **kwargs
    )


def _github_sign_in(client, respx_mock, *, user_id: int, emails, membership: httpx.Response | None = None):
    respx_mock.post("https://github.com/login/oauth/access_token").mock(
        return_value=httpx.Response(200, json={"access_token": "gho_1", "token_type": "bearer", "scope": "read:user"})
    )
    respx_mock.get("https://api.github.com/user").mock(
        return_value=httpx.Response(
            200, json={"id": user_id, "login": f"user-{user_id}", "name": "Ada", "avatar_url": None}
        )
    )
    respx_mock.get("https://api.github.com/user/emails").mock(return_value=httpx.Response(200, json=emails))
    if membership is not None:
        respx_mock.get("https://api.github.com/user/memberships/orgs/acme").mock(return_value=membership)
    started = start_provider(client, "github")
    landed = complete_provider(client, "github")
    return started, landed


def _addresses(primary: str) -> list[dict]:
    return [
        {"email": "old@elsewhere.example", "primary": False, "verified": True},
        {"email": primary, "primary": True, "verified": True},
    ]


def test_a_github_sign_in_reads_the_primary_address_and_is_a_tenant_of_one(_clean_env, db_conn):
    with respx.mock(assert_all_called=False) as respx_mock, _client(db_conn, providers=[_github()]) as client:
        started, landed = _github_sign_in(
            client, respx_mock, user_id=1, emails=_addresses("linus@github-issuer.example")
        )
        assert "read:org" not in parse_qs(urlsplit(started["authorize_url"]).query)["scope"][0]
        assert landed.status_code == 302  # noqa: PLR2004
        assert client.get("/test/principal").json()["email"] == "linus@github-issuer.example"
    assert _tenant_of(db_conn, "linus@github-issuer.example") == "linus@github-issuer.example"


@pytest.mark.parametrize(
    ("membership", "status"),
    [
        (httpx.Response(200, json={"state": "active"}), 302),
        (httpx.Response(200, json={"state": "pending"}), 403),
        (httpx.Response(404, json={"message": "Not Found"}), 403),
    ],
)
def test_an_organization_restricted_github_admits_active_members_only(_clean_env, db_conn, membership, status):
    with (
        respx.mock(assert_all_called=False) as respx_mock,
        _client(db_conn, providers=[_github(organization="Acme")]) as c,
    ):
        started, landed = _github_sign_in(
            c, respx_mock, user_id=2, emails=_addresses("grace@github-issuer.example"), membership=membership
        )
        assert "read:org" in parse_qs(urlsplit(started["authorize_url"]).query)["scope"][0]
        assert landed.status_code == status
    if status == 302:  # noqa: PLR2004
        assert _tenant_of(db_conn, "grace@github-issuer.example") == "github:acme"


def test_a_github_account_with_no_primary_address_is_not_signed_in(_clean_env, db_conn):
    with respx.mock(assert_all_called=False) as respx_mock, _client(db_conn, providers=[_github()]) as client:
        _, landed = _github_sign_in(client, respx_mock, user_id=3, emails=[{"email": "x@y.example", "primary": False}])
        assert landed.status_code == 401  # noqa: PLR2004


# -- GitHub behind the launcher (ADR 0276) --------------------------------------------------------


def _launcher_github_login(email: str, *, verified: bool = True, **forwarded) -> dict:
    """What the launcher's ``kind = "github"`` provider hands the hook: the identity it read off
    GitHub's API, the profile as forwarded claims, and no token."""
    return {
        "version": 1,
        "provider": "github",
        # One GitHub account per address: the database outlives a test, and a subject is an identity.
        "subject": f"gh-{email}",
        "email": email,
        "email_verified": verified,
        "forwarded_claims": {"login": "octocat", "name": "The Octocat", **forwarded},
    }


def test_github_takes_the_launchers_login_hook_and_can_be_linked():
    assert isinstance(_github(), ClaimsSignInProvider)
    assert isinstance(_github(), LinkProvider)


def test_a_github_sign_in_through_the_launcher_builds_the_user_from_the_forwarded_profile(
    _clean_env, db_conn, launcher
):
    with _client(db_conn, providers=[_github()]) as client:
        login = _launcher_github_login("octo@github-launcher.example", picture="https://avatars.example/u/1")
        response = client.post(HOOK_PATH, json=login, headers=launcher.headers(HOOK_SCOPE))

    assert response.status_code == 200, response.text  # noqa: PLR2004
    assert response.json()["email"] == "octo@github-launcher.example"
    assert response.json()["full_name"] == "The Octocat"
    # No organization anywhere, so there is no boundary to share: a tenant of one.
    assert _tenant_of(db_conn, "octo@github-launcher.example") == "octo@github-launcher.example"


def test_an_organization_the_launcher_checked_is_the_tenant_even_when_the_app_names_none(_clean_env, db_conn, launcher):
    with _client(db_conn, providers=[_github()]) as client:
        login = _launcher_github_login("grace@github-launcher.example", organization="Acme")
        assert client.post(HOOK_PATH, json=login, headers=launcher.headers(HOOK_SCOPE)).status_code == 200  # noqa: PLR2004

    assert _tenant_of(db_conn, "grace@github-launcher.example") == "github:acme"


@pytest.mark.parametrize(
    ("forwarded", "status"),
    [
        ({"organization": "acme"}, 200),
        # Nobody checked, or somebody checked another organization: this application's rule refuses both.
        ({}, 403),
        ({"organization": "other"}, 403),
        # Not an organization login at all, so not a claim about one.
        ({"organization": "acme/teams"}, 403),
        ({"organization": ["acme"]}, 403),
    ],
)
def test_an_organization_restricted_github_requires_the_launcher_to_have_checked_that_organization(
    _clean_env, db_conn, launcher, forwarded, status
):
    with _client(db_conn, providers=[_github(organization="Acme")]) as client:
        login = _launcher_github_login("ada@github-launcher.example", **forwarded)
        response = client.post(HOOK_PATH, json=login, headers=launcher.headers(HOOK_SCOPE))

    assert response.status_code == status, response.text
    if status == 200:  # noqa: PLR2004
        assert _tenant_of(db_conn, "ada@github-launcher.example") == "github:acme"
    else:
        assert "acme GitHub organization" in response.json()["detail"]


def test_a_malformed_organization_claim_never_reaches_a_tenant_key(_clean_env, db_conn, launcher):
    with _client(db_conn, providers=[_github()]) as client:
        login = _launcher_github_login("eve@github-launcher.example", organization="acme/../other")
        assert client.post(HOOK_PATH, json=login, headers=launcher.headers(HOOK_SCOPE)).status_code == 200  # noqa: PLR2004

    assert _tenant_of(db_conn, "eve@github-launcher.example") == "eve@github-launcher.example"


def test_an_unverified_github_address_is_not_signed_in_through_the_launcher(_clean_env, db_conn, launcher):
    with _client(db_conn, providers=[_github()]) as client:
        login = _launcher_github_login("mallory@github-launcher.example", verified=False)
        response = client.post(HOOK_PATH, json=login, headers=launcher.headers(HOOK_SCOPE))

    assert response.status_code == 403  # noqa: PLR2004


@pytest.fixture(autouse=True)
def launcher_application_identity(application_launcher):
    return application_launcher
