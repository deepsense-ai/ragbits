"""An issuer the launcher signs people in with, declared without a client (ADR 0172).

Behind the launcher (ADR 0144) the application never runs a redirect flow: the launcher holds the
issuer's client, verifies the person and calls the login hook. What the hook needs from the
application is only its half — the issuer's name, the ``user_factory``, the tenant rule — so this
provider takes the issuer constant and no client id, secret or redirect URI.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Generic

from rb2.db import Database

from .backends import OAuth2AuthenticationBackend
from .groups import GroupRoleMapping
from .providers import OAuth2Provider
from .registry import ProviderKind, RedirectOutcome, outcome_of
from .session_store import AuthSessionStore
from .types import TUser, User


class LauncherSignInProvider(Generic[TUser]):
    """A :class:`~rb2.auth.registry.ClaimsSignInProvider` over an issuer the launcher verifies.

    ``issuer`` is the issuer constant (``GoogleOAuth2Provider``, say): its name is the one the
    launcher's provider entry carries, and its tenant rule stamps new accounts. ``user_factory`` is
    the application's seat, as on every provider. Reached through the login hook only, so a server
    without the launcher offers no button for it.
    """

    def __init__(
        self,
        issuer: OAuth2Provider[Any],
        *,
        user_factory: Callable[[dict[str, Any]], TUser | Awaitable[TUser]] | None = None,
        session_expiry_hours: int = 24,
    ) -> None:
        self._provider = issuer.with_user_factory(user_factory) if user_factory is not None else issuer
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

    @property
    def group_roles(self) -> GroupRoleMapping | None:
        """The issuer's group-to-role mapping (ADR 0237), checked against the project's roles at boot."""
        return self._provider.group_roles

    async def sign_in_with_claims(self, db: Database, claims: dict[str, Any]) -> RedirectOutcome:
        """Resolve the person the launcher verified to an account and write their session."""
        backend = OAuth2AuthenticationBackend(
            session_store=AuthSessionStore(db),
            provider=self._provider,
            client_id="",
            client_secret="",
            redirect_uri="",
            session_expiry_hours=self._session_expiry_hours,
        )
        return outcome_of(await backend.authenticate_with_claims(claims))

    async def prepare_link(self, db: Database, claims: dict[str, Any]) -> User:
        """Apply this provider's admission policy without starting a new session."""
        backend = OAuth2AuthenticationBackend(
            session_store=AuthSessionStore(db),
            provider=self._provider,
            client_id="",
            client_secret="",
            redirect_uri="",
            session_expiry_hours=self._session_expiry_hours,
        )
        return await backend.prepare_link(claims)
