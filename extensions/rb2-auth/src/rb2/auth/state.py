"""The auth extension's state (ADR 0256): what its lifespan yields and its routes read back.

One object answers the questions six call sites used to answer from ``app.state`` slots of their
own — which providers this project serves, what a user is here, whether a login hook is required,
and the OAuth2 configuration the admin routes take their role vocabulary from.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import Request
from rb2.ext.http import extension_state

if TYPE_CHECKING:
    from .backends import AuthConfig
    from .registry import SignInRegistry
    from .types import User

#: The extension id, which doubles as its database module namespace (``auth/*``).
EXTENSION_ID = "auth"


@dataclass(frozen=True)
class AuthState:
    """What ``auth(...)``'s lifespan yields, held for the app's lifetime."""

    #: The providers this project serves, built once — the one place the package asks "which
    #: providers are there?".
    registry: SignInRegistry
    #: The type every session read on a request path restores (:func:`~rb2.auth.session_store.session_store`).
    user_model: type[User]
    #: Whether the application declared a login hook, so a launcher assertion without an
    #: application session is refused.
    requires_hook: bool
    #: A *view* of the registry, not a second source of truth: the OAuth2 provider's configuration,
    #: or ``None`` when the registry holds none.
    config: AuthConfig | None


def auth_state(request: Request) -> AuthState | None:
    """The running auth extension's state, or ``None`` while it has none.

    ``None`` rather than a 503 because the routes serve apps whose lifespan has not run (a schema
    probe, a test building the router alone), and each reader has a right answer for that case.
    """
    found: Any = extension_state(request, EXTENSION_ID, required=False)
    return found if isinstance(found, AuthState) else None
