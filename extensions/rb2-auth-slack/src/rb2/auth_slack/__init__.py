"""Sign in with Slack for ``rb2-auth`` (ADR 0165).

Slack's sign-in is OpenID Connect, so this is an issuer of known constants on the same seat Google
sits on: the ID token is verified against Slack's published keys, and identity comes from it
(ADR 0072). What Slack adds is the workspace — ``https://slack.com/team_id`` in every token — which
is both the natural tenant and, when ``team_id`` is given, the one workspace this deployment admits.

Installing this distribution offers Slack wherever ``SLACK_CLIENT_ID``/``SLACK_CLIENT_SECRET`` are
set and the app states no provider list of its own; ``SLACK_TEAM_ID`` restricts it to one workspace.
Register ``{BASE_URL}/api/auth/callback/slack`` as the Slack app's redirect URL.
"""

from __future__ import annotations

import os
from typing import Any

from rb2.adapters.pydantic import build_context, build_tools
from rb2.auth import AuthConfig, OAuth2Provider, OAuth2SignInProvider, SignInRefused, User, claim_is_true
from rb2.auth.config import (
    base_url,
    declared_roles,
    oidc_clock_skew_s,
    oidc_jwks_min_refetch_s,
    oidc_jwks_ttl_s,
)
from rb2.auth.credentials import normalize_email
from rb2.auth.providers import isolated_tenant

#: The claim Slack names the signer's workspace with. Namespaced by URL because it is not OIDC's.
TEAM_CLAIM = "https://slack.com/team_id"
_TEAM_DOMAIN_CLAIM = "https://slack.com/team_domain"


def slack_user_factory(claims: dict[str, Any]) -> User:
    """A user from Slack's *verified* ID-token claims. ``sub`` is the Slack user id."""
    subject = claims.get("sub")
    email = claims.get("email")
    if not subject:
        raise ValueError(f"the Slack id token is missing the required claim 'sub': {sorted(claims)}")
    if not email:
        raise ValueError(f"the Slack id token is missing the required claim 'email' for subject {subject}")
    return User(
        user_id=normalize_email(str(email)),
        subject=str(subject),
        username=str(email).split("@")[0],
        email=str(email),
        full_name=str(claims["name"]) if claims.get("name") else None,
        groups=[],
        metadata={
            "provider": "slack",
            "picture": claims.get("picture"),
            "verified_email": claim_is_true(claims.get("email_verified")),
            "slack_team_id": claims.get(TEAM_CLAIM),
            "slack_team_domain": claims.get(_TEAM_DOMAIN_CLAIM),
        },
    )


def team_tenant(user: User) -> str:
    """Everyone in one Slack workspace is one tenant; a user whose workspace is unknown — the
    launcher's login carries only ``sub``/``email`` — is a tenant of one."""
    team = user.metadata.get("slack_team_id")
    return f"slack:{team}" if team else isolated_tenant(user)


SlackOAuth2Provider = OAuth2Provider(
    name="slack",
    display_name="Slack",
    authorize_url="https://slack.com/openid/connect/authorize",
    token_url="https://slack.com/api/openid.connect.token",
    issuers=("https://slack.com",),
    jwks_url="https://slack.com/openid/connect/keys",
    scopes=["openid", "email", "profile"],
    user_factory=slack_user_factory,
    # No `prompt`: Slack's authorize endpoint documents none, and a parameter an issuer does not
    # know is one it is entitled to reject.
    authorize_params={},
    token_auth="body",
    tenant_from=team_tenant,
)


def for_team(team_id: str) -> OAuth2Provider:
    """Slack, admitting one workspace only.

    ``team`` on the authorization request takes the person straight to that workspace's sign-in;
    the check on the verified ``team_id`` claim is what actually refuses anyone else, because a
    query parameter is the browser's to change. A login with no ``team_id`` claim at all — the
    launcher forwards none — is refused too: it cannot be shown to be from this workspace.
    """
    if not team_id:
        raise ValueError("for_team() needs a Slack team id")

    def admit(claims: dict[str, Any]) -> None:
        if claims.get(TEAM_CLAIM) != team_id:
            raise SignInRefused("This application admits members of one Slack workspace only")

    return SlackOAuth2Provider.replace(
        authorize_params={"team": team_id},
        admit=admit,
        tenant_from=lambda _user: f"slack:{team_id}",
    )


def slack_client_id() -> str | None:
    load_env()
    return configured(os.getenv("SLACK_CLIENT_ID"))


def slack_client_secret() -> str | None:
    load_env()
    return configured(os.getenv("SLACK_CLIENT_SECRET"))


def slack_team_id() -> str | None:
    """``SLACK_TEAM_ID`` — the one workspace this deployment admits, or ``None`` for any."""
    load_env()
    return configured(os.getenv("SLACK_TEAM_ID"))


def provider_from_env() -> OAuth2SignInProvider | None:
    """The ``rb2.auth.providers`` entry point: Slack, when the environment configures it."""
    client_id, client_secret = slack_client_id(), slack_client_secret()
    if not client_id or not client_secret:
        return None
    team = slack_team_id()
    return OAuth2SignInProvider(
        AuthConfig(
            provider=for_team(team) if team else SlackOAuth2Provider,
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=f"{base_url().rstrip('/')}/api/auth/callback/slack",
            roles=declared_roles(),
        ),
        clock_skew_s=oidc_clock_skew_s(),
        jwks_ttl_s=oidc_jwks_ttl_s(),
        jwks_min_refetch_s=oidc_jwks_min_refetch_s(),
    )


__all__ = [
    "TEAM_CLAIM",
    "SlackOAuth2Provider",
    "for_team",
    "provider_from_env",
    "slack_client_id",
    "slack_client_secret",
    "slack_team_id",
    "slack_user_factory",
    "team_tenant",
]
