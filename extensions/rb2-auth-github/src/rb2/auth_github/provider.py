"""GitHub as a redirect sign-in provider — the one issuer here with no ID token (ADR 0165).

GitHub's OAuth apps speak OAuth 2.0 and not OpenID Connect: the token endpoint answers with an
access token and nothing signed about who the person is. So identity comes from GitHub's own API,
asked with that token during the sign-in — ``/user`` for the stable numeric id, ``/user/emails`` for
the primary address and whether GitHub verified it — and the token is dropped when the sign-in ends.
That is a weaker assertion than a verified ID token, and it is confined to this provider: nothing in
``rb2-auth`` reads identity off an API for an issuer that mints a signed one (ADR 0072).

What a GitHub sign-in has no answer for is a tenant. Without ``organization`` every user is a tenant
of one; with it, only that organization's active members are admitted and they share one tenant.

Behind the launcher, the launcher runs that exchange and those API calls itself (ADR 0276) and hands
this provider the result through its login hook: ``sub``, ``email``, ``email_verified``, the profile's
``login``, ``name`` and ``picture``, and ``organization`` when its entry names one and it found an
active membership. :meth:`GitHubSignInProvider.sign_in_with_claims` takes it from there. No access
token reaches this side, so the membership is the launcher's to have checked: an ``organization``
set here is then a rule about which organization the launcher must have checked.
"""

from __future__ import annotations

import dataclasses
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


#: The claim that names the organization whose active membership was checked: by :meth:`GitHubSignInProvider.identity`
#: on this side, or by the launcher's ``kind = "github"`` provider on its own (ADR 0276).
ORGANIZATION_CLAIM = "organization"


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
            "github_organization": _checked_organization(claims),
        },
    )


def _checked_organization(claims: dict[str, Any]) -> str | None:
    """The organization the claims say membership was checked of, lower-cased, or ``None``.

    The value becomes part of a tenant key, so anything that is not a GitHub organization login is
    read as no organization at all rather than passed along.
    """
    value = claims.get(ORGANIZATION_CLAIM)
    if not isinstance(value, str) or not _ORGANIZATION.match(value):
        return None
    return value.lower()


class GitHubSignInProvider(Generic[TUser]):
    """GitHub as a :class:`~rb2.auth.registry.RedirectProvider`, and behind the launcher as a
    :class:`~rb2.auth.registry.ClaimsSignInProvider` (ADR 0276).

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
            # On the provider, not in the factory: an application that swaps the factory keeps the rule.
            admit=self._admit if self._organization else None,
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

    def _admit(self, claims: dict[str, Any]) -> None:
        """Refuse claims that do not say this provider's organization was checked.

        Its own :meth:`identity` says so after asking GitHub. Behind the launcher the claim is the
        launcher's, and a missing one means its ``github`` entry names no ``organization``: nobody
        checked, so nobody is admitted, the rule Slack's workspace restriction follows too.
        """
        if _checked_organization(claims) != self._organization:
            if ORGANIZATION_CLAIM not in claims:
                logger.warning(
                    "Refused a GitHub sign-in: this application admits the %s organization, and the sign-in "
                    "carried no organization claim. Set organization = %r on the launcher's github provider.",
                    self._organization,
                    self._organization,
                )
            raise SignInRefused(f"This application admits members of the {self._organization} GitHub organization only")

    def _config_for(self, claims: dict[str, Any]) -> AuthConfig:
        """This provider's config, with the tenant the claims earn.

        With no ``organization`` of its own, the provider still takes the launcher's word for one it
        checked: those people are verified members of one organization, which is the same boundary.
        The tenant rule reads only the user, so the organization rides on a copy of the provider
        rather than through the factory, which an application may have replaced.
        """
        checked = _checked_organization(claims)
        if self._organization or checked is None:
            return self._config
        provider = self._config.provider.replace(tenant_from=lambda _user: f"github:{checked}")
        return dataclasses.replace(self._config, provider=provider)

    async def sign_in_with_claims(self, db: Database, claims: dict[str, Any]) -> RedirectOutcome:
        """Finish a sign-in from the identity the launcher read off GitHub's API (ADR 0276).

        The same second half as :meth:`complete`: the factory, the organization rule, the tenant, the
        account resolution and the session write. What differs is who asked GitHub.
        """
        return outcome_of(await self._config_for(claims).backend(db).authenticate_with_claims(claims))

    async def prepare_link(self, db: Database, claims: dict[str, Any]) -> User:
        """Check a GitHub identity against this provider's rules before it is linked to an account
        that is already signed in (ADR 0235). Creates no account and no session."""
        return await self._config_for(claims).backend(db).prepare_link(claims)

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
            # Said only after `_require_membership` above let the sign-in through.
            **({ORGANIZATION_CLAIM: self._organization} if self._organization else {}),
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
