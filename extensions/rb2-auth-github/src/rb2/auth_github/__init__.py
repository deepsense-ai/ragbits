"""Sign in with GitHub for ``rb2-auth`` (ADR 0157).

Installing this distribution offers GitHub wherever ``GITHUB_CLIENT_ID``/``GITHUB_CLIENT_SECRET``
are set and the app states no provider list of its own; ``GITHUB_ORG`` admits that organization's
members only. Register ``{BASE_URL}/api/auth/callback/github`` as the OAuth app's callback URL.

GitHub mints no ID token, so this provider cannot sit behind the launcher's sign-in, which verifies
one (ADR 0144): the launcher's login hook refuses it as an undeclared provider.
"""

from __future__ import annotations

import os

from rb2.adapters.pydantic import build_context, build_tools
from rb2.ext.config import configured, load_env

from .provider import GitHubIdentityError, GitHubSignInProvider, github_user_factory


def github_client_id() -> str | None:
    load_env()
    return configured(os.getenv("GITHUB_CLIENT_ID"))


def github_client_secret() -> str | None:
    load_env()
    return configured(os.getenv("GITHUB_CLIENT_SECRET"))


def github_organization() -> str | None:
    """``GITHUB_ORG`` — the one organization whose members this deployment admits, or ``None`` for any."""
    load_env()
    return configured(os.getenv("GITHUB_ORG"))


def provider_from_env() -> GitHubSignInProvider | None:
    """The ``rb2.auth.providers`` entry point: GitHub, when the environment configures it."""
    client_id, client_secret = github_client_id(), github_client_secret()
    if not client_id or not client_secret:
        return None
    return GitHubSignInProvider(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=f"{base_url().rstrip('/')}/api/auth/callback/github",
        organization=github_organization(),
        roles=declared_roles(),
    )


__all__ = [
    "GitHubIdentityError",
    "GitHubSignInProvider",
    "github_client_id",
    "github_client_secret",
    "github_organization",
    "github_user_factory",
    "provider_from_env",
]
