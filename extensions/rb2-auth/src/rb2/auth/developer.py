"""The developer sign-in (ADR 0159): whoever the launcher's developer page describes.

The launcher owns browser sign-in (ADR 0144) and may declare a ``kind = "developer"`` provider,
which it serves only on loopback. A developer picks or describes a person there — address, name,
groups, roles, scopes, attributes — and the launcher calls the login hook with ``provider`` set to
that entry's name, ``email_verified`` true and the description as ``developer``. This provider is
the application's half: declared like any other, it is a :class:`~rb2.auth.registry.ClaimsSignInProvider`
the hook resolves by name, so an application that does not declare it refuses every developer
sign-in (the hook's "undeclared is unadmitted").

The account, tenant and session go through the backend every other issuer shares. After the
session exists the hook asks :meth:`DeveloperSignInProvider.apply_record` to make the description
true: the roles become the account's roles in the project's access directory, and the scopes become
the person's direct grants through core's scope seam (:func:`rb2.core.scopes.grant_user_scopes`),
so this package never imports whoever keeps them.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any, Generic

from pydantic import BaseModel, Field
from rb2.config import base_url, base_url_is_local
from rb2.core.scopes import grant_user_scopes
from rb2.ext.identity import grant_user_scopes

from .backends import OAuth2AuthenticationBackend
from .providers import OAuth2Provider
from .registry import ProviderKind, RedirectOutcome, SignInFailed, outcome_of
from .session_store import AuthSessionStore
from .types import SignInRefused, TUser, User

logger = logging.getLogger(__name__)

#: The name a launcher's developer entry carries unless its operator chose another.
DEVELOPER_PROVIDER = "developer"


class DeveloperRecord(BaseModel):
    """What the launcher's developer page said about this person, beside the verified address."""

    full_name: str = ""
    groups: list[str] = Field(default_factory=list)
    roles: list[str] = Field(default_factory=list)
    scopes: list[str] = Field(default_factory=list)
    attributes: dict[str, str] = Field(default_factory=dict)

    @classmethod
    def of(cls, claims: dict[str, Any]) -> DeveloperRecord:
        """The record a login's claims carry, empty when the launcher sent none."""
        return cls.model_validate(claims.get("developer") or {})


def developer_user(claims: dict[str, Any]) -> User:
    """The default factory: the described person as a :class:`~rb2.auth.types.User`.

    ``metadata`` carries the provider, the verified address, the roles and the attributes, so an
    application that resolves its own principals reads them off the session as it reads Google's.
    """
    record = DeveloperRecord.of(claims)
    email = str(claims["email"])
    return User(
        user_id=email,
        subject=str(claims.get("sub") or email),
        username=email.split("@", 1)[0],
        email=email,
        full_name=record.full_name or None,
        groups=list(record.groups),
        metadata={
            "provider": str(claims.get("provider") or DEVELOPER_PROVIDER),
            "verified_email": True,
            "roles": list(record.roles),
            "attributes": dict(record.attributes),
        },
    )


def address_domain(user: User) -> str:
    """The default tenant rule: everyone at one address domain shares a tenant, as a Workspace
    domain does — so two developer users can test sharing without configuring anything."""
    return (user.email or user.user_id).rsplit("@", 1)[-1]


class DeveloperSignInProvider(Generic[TUser]):
    """The application's half of the launcher's developer sign-in (ADR 0159).

    Declare it only where development happens — the launcher refuses the entry off loopback, and
    this provider refuses every sign-in when ``BASE_URL`` is not local, so a debug build that
    reaches a deployment still admits nobody this way.

    ``user_factory`` is the application's seat, as on every provider; ``tenant_from`` decides the
    tenant a new account is stamped with (the address domain by default).
    """

    def __init__(
        self,
        *,
        name: str = DEVELOPER_PROVIDER,
        display_name: str = "Developer",
        user_factory: Callable[[dict[str, Any]], TUser | Awaitable[TUser]] | None = None,
        tenant_from: Callable[[User], str] = address_domain,
        session_expiry_hours: int = 24,
    ) -> None:
        # The issuer shape with no endpoints and no ID token (ADR 0157): nothing here is redirected
        # to or verified against — the launcher vouched for the address, on loopback.
        self._provider: OAuth2Provider[Any] = OAuth2Provider(
            name=name,
            display_name=display_name,
            authorize_url="",
            token_url="",
            scopes=[],
            user_factory=user_factory or developer_user,
            tenant_from=tenant_from,
        )
        self._session_expiry_hours = session_expiry_hours

    @property
    def name(self) -> str:
        return self._provider.name

    @property
    def display_name(self) -> str:
        return self._provider.display_name

    @property
    def kind(self) -> ProviderKind:
        return "launcher"

    async def sign_in_with_claims(self, db: Database, claims: dict[str, Any]) -> RedirectOutcome:
        """Resolve the described person to an account and write their session."""
        if not base_url_is_local():
            logger.warning("Refused a developer sign-in: BASE_URL %s is not local", base_url())
            return SignInFailed("refused", "Developer sign-in is served on localhost only", status_code=403)
        backend = OAuth2AuthenticationBackend(
            session_store=AuthSessionStore(db),
            provider=self._provider,
            client_id="",
            client_secret="",
            redirect_uri="",
            session_expiry_hours=self._session_expiry_hours,
        )
        return outcome_of(await backend.authenticate_with_claims(claims))

    async def apply_record(self, app: Any, user: User, claims: dict[str, Any]) -> None:
        """Make the record true for the account ``user`` resolved to: its roles in the access
        directory, its scopes as direct grants. Raises :class:`~rb2.auth.types.SignInRefused`
        when the scopes cannot be recorded, so the hook takes the session back."""
        record = DeveloperRecord.of(claims)
        await AuthSessionStore(app.state.db).update_user_access(user.user_id, roles=record.roles, disabled=False)
        tenant = str(user.metadata.get("tenant_key") or user.user_id)
        try:
            granted = await grant_user_scopes(app, tenant_key=tenant, user_id=user.user_id, scopes=record.scopes)
        except ValueError as exc:
            raise SignInRefused(f"The picked scopes cannot be granted: {exc}") from exc
        if record.scopes and not granted:
            raise SignInRefused("Scopes were picked, but no installed extension records per-user grants")
