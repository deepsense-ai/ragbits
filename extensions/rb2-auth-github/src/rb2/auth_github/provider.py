"""GitHub as a redirect sign-in provider — the one issuer here with no ID token (ADR 0165).

GitHub's OAuth apps speak OAuth 2.0 and not OpenID Connect: the token endpoint answers with an
access token and nothing signed about who the person is. So identity comes from GitHub's own API,
asked with that token during the sign-in — ``/user`` for the stable numeric id, ``/user/emails`` for
the primary address and whether GitHub verified it — and the token is dropped when the sign-in ends.
That is a weaker assertion than a verified ID token, and it is confined to this provider: nothing in
``rb2-auth`` reads identity off an API for an issuer that mints a signed one (ADR 0072).

What a GitHub sign-in has no answer for is a tenant. Without ``organization`` every user is a tenant
of one; with it, only that organization's active members are admitted and they share one tenant.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any, Generic

import httpx
from rb2.auth import (
    ADMIN_ROLE,
    AuthConfig,
    OAuth2Provider,
    SignInRefused,
    SignInUnavailableError,
    User,
    claim_is_true,
    isolated_tenant,
    outcome_of,
)
from rb2.auth.credentials import normalize_email
from rb2.auth.registry import ProviderKind, RedirectOutcome, SignInFailed
from rb2.auth.types import TUser
from rb2.db import Database

logger = logging.getLogger(__name__)

PROVIDER_NAME = "github"
AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
TOKEN_URL = "https://github.com/login/oauth/access_token"
API_URL = "https://api.github.com"

#: GitHub's organization login shape. Checked at construction because the name is a path segment of
#: the membership request, and a slash in it would ask GitHub a different question.
_ORGANIZATION = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")

_API_HEADERS = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}


class GitHubIdentityError(ValueError):
    """GitHub answered, and what it said is not an identity this server can sign in."""


def github_user_factory(claims: dict[str, Any]) -> User:
    """A user from the claims :class:`GitHubSignInProvider` read off GitHub's API.

    The same claim names an ID token carries (``sub``, ``email``, ``email_verified``), so an app's
    factory reads one shape whichever issuer it serves; ``login`` is GitHub's own addition.
    """
    subject, email = claims.get("sub"), claims.get("email")
    if not subject or not email:
        raise ValueError("a GitHub identity needs both 'sub' and 'email'")
    login = str(claims.get("login") or str(email).split("@")[0])
    return User(
        user_id=normalize_email(str(email)),
        subject=str(subject),
        username=login,
        email=str(email),
        full_name=str(claims["name"]) if claims.get("name") else None,
        groups=[],
        metadata={
            "provider": PROVIDER_NAME,
            "picture": claims.get("picture"),
            "verified_email": claim_is_true(claims.get("email_verified")),
            "github_login": login,
        },
    )


class GitHubSignInProvider(Generic[TUser]):
    """GitHub as a :class:`~rb2.auth.registry.RedirectProvider`.

    The authorization URL, the code exchange, the account resolution and the session write are the
    shared backend's (:class:`~rb2.auth.backends.OAuth2AuthenticationBackend`); only where the
    identity comes from is this class's own.
    """

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        organization: str | None = None,
        display_name: str = "GitHub",
        user_factory: Callable[[dict[str, Any]], TUser | Awaitable[TUser]] | None = None,
        session_expiry_hours: int = 24,
        roles: tuple[str, ...] = (ADMIN_ROLE,),
        timeout_s: float = 10.0,
    ) -> None:
        if not client_id or not client_secret:
            raise ValueError("GitHub sign-in needs a client id and secret")
        if organization is not None and not _ORGANIZATION.match(organization):
            raise ValueError(f"{organization!r} is not a GitHub organization login")
        self._organization = organization.lower() if organization else None
        # `read:org` only when membership is checked: a scope the sign-in does not use is consent
        # the person is asked for and nothing is done with.
        scopes = ["read:user", "user:email", *(["read:org"] if self._organization else [])]
        provider = OAuth2Provider(
            name=PROVIDER_NAME,
            display_name=display_name,
            authorize_url=AUTHORIZE_URL,
            token_url=TOKEN_URL,
            scopes=scopes,
            user_factory=user_factory or github_user_factory,
            token_auth="body",
            tenant_from=self._tenant_of,
        )
        self._config = AuthConfig(
            provider=provider,
            client_id=client_id,
            client_secret=client_secret,
            redirect_uri=redirect_uri,
            session_expiry_hours=session_expiry_hours,
            roles=roles,
        )
        self._timeout_s = timeout_s

    @property
    def config(self) -> AuthConfig:
        return self._config

    @property
    def name(self) -> str:
        return PROVIDER_NAME

    @property
    def display_name(self) -> str:
        return self._config.provider.display_name

    @property
    def kind(self) -> ProviderKind:
        return "redirect"

    @property
    def organization(self) -> str | None:
        return self._organization

    def _tenant_of(self, user: User) -> str:
        # Every admitted user is a verified member of the organization, so the organization is a
        # boundary GitHub itself stands behind; without one there is no shared boundary to claim.
        return f"github:{self._organization}" if self._organization else isolated_tenant(user)

    async def start(
        self, db: Database, *, state: str, code_challenge: str | None = None, nonce: str | None = None
    ) -> str:
        # No nonce: there is no ID token for GitHub to copy it into.
        return self._config.backend(db).authorize_url_for(state, code_challenge)

    async def sign_out_url(self, *, return_to: str) -> str | None:
        return None

    async def complete(
        self, db: Database, *, code: str, code_verifier: str | None = None, nonce: str | None = None
    ) -> RedirectOutcome:
        backend = self._config.backend(db)
        access_token = await backend.exchange_code_for_access_token(code, code_verifier)
        if access_token is None:
            return SignInFailed("exchange", "Failed to exchange authorization code")
        try:
            claims = await self.identity(access_token)
        except SignInRefused as exc:
            return SignInFailed("refused", exc.detail, status_code=exc.status_code)
        except GitHubIdentityError as exc:
            logger.warning("Refused a GitHub sign-in: %s", exc)
            return SignInFailed("identity", str(exc))
        except httpx.HTTPError as exc:
            raise SignInUnavailableError(f"Could not reach the GitHub API: {exc}") from exc
        return outcome_of(await backend.authenticate_with_claims(claims))

    async def identity(self, access_token: str) -> dict[str, Any]:
        """Who ``access_token`` belongs to, as ID-token-shaped claims, asked of GitHub's API."""
        headers = {**_API_HEADERS, "Authorization": f"Bearer {access_token}"}
        async with httpx.AsyncClient(base_url=API_URL, headers=headers, timeout=self._timeout_s) as client:
            profile = self._json(await client.get("/user"), "the profile")
            emails = self._json(await client.get("/user/emails"), "the addresses")
            if self._organization:
                await self._require_membership(client)
        if not isinstance(profile, dict) or not profile.get("id") or not profile.get("login"):
            raise GitHubIdentityError("GitHub's profile answer names no account")
        primary = self._primary_address(emails)
        return {
            "sub": str(profile["id"]),
            "email": primary["email"],
            "email_verified": primary.get("verified") is True,
            "name": profile.get("name") or profile["login"],
            "picture": profile.get("avatar_url"),
            "login": profile["login"],
        }

    async def _require_membership(self, client: httpx.AsyncClient) -> None:
        response = await client.get(f"/user/memberships/orgs/{self._organization}")
        # 404 and 403 are both "not a member, as far as this token can tell": GitHub answers 404 for
        # an organization the person cannot see, and 403 when the organization restricts OAuth apps.
        if response.status_code in (403, 404):
            raise SignInRefused(f"This application admits members of the {self._organization} GitHub organization only")
        membership = self._json(response, "the organization membership")
        if not isinstance(membership, dict) or membership.get("state") != "active":
            raise SignInRefused(f"This application admits members of the {self._organization} GitHub organization only")

    @staticmethod
    def _json(response: httpx.Response, what: str) -> Any:
        if response.status_code == 401:  # noqa: PLR2004
            raise GitHubIdentityError(f"GitHub refused the access token when asked for {what}")
        if response.status_code != 200:  # noqa: PLR2004
            # Not the caller's fault and possibly transient (a rate limit, an outage): a 502.
            raise httpx.HTTPStatusError(
                f"GitHub answered HTTP {response.status_code} for {what}", request=response.request, response=response
            )
        return response.json()

    @staticmethod
    def _primary_address(emails: Any) -> dict[str, Any]:
        """The primary address. Never another one: the primary is the one GitHub sends mail to and the
        one a person controls today; a secondary may be an address they have long since left."""
        if not isinstance(emails, list):
            raise GitHubIdentityError("GitHub's address answer is not a list")
        for entry in emails:
            if isinstance(entry, dict) and entry.get("primary") and isinstance(entry.get("email"), str):
                return entry
        raise GitHubIdentityError("GitHub shared no primary address (the user:email scope is required)")
