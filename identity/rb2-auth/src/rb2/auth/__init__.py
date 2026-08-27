"""Google OAuth2/SSO for ragbits apps — a serve extension.

Two ways in, one :class:`~rb2.serve.identity.Principal` out: the full OAuth2 redirect flow for a
browser (session cookie), and an HMAC embed token for the widget on a third-party page that cannot
run that flow. Both are contributed to core as :class:`~rb2.serve.identity.IdentityProvider`\\ s; core
walks them and knows nothing about Google (ADR 0039).

Installing this distribution is what turns sign-in on. The ``rb2.extensions`` entry point below
contributes:

- the ``auth/*`` tables (:data:`AUTH_SCHEMA`) — the deliberate tenant-exception namespace, since
  identity precedes tenancy;
- the ``/api/auth/*`` routes, including the launcher's private user-administration channel;
- the two identity providers, in precedence order, the user directory core renders shares from,
  and the sign-in description ``/api/config`` reports;
- a cleanup loop that sweeps expired sessions and OAuth2 states.

Configuration comes from the environment (``GOOGLE_CLIENT_ID``/``GOOGLE_CLIENT_SECRET``/
``BASE_URL``) unless the app builds an :class:`AuthConfig` itself and hands it over the way every
other parameterized extension is configured::

    app.use(google_oauth(AuthConfig(provider=GoogleOAuth2Provider, client_id=..., ...)))

With neither, the extension still installs — the routes exist and report that auth is not
configured — because the embed-token path is independently useful and needs no Google client.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from rb2.core.extension import Extension
from rb2.serve.identity import IdentityContribution

from .backends import AuthConfig, OAuth2AuthenticationBackend, derive_tenant_key, new_session
from .config import (
    ADMIN_ROLE,
    PASSWORD_AUTH_ENV,
    base_url,
    declared_roles,
    ggg_token,
    ggg_url,
    google_client_id,
    google_client_secret,
    password_auth_enabled,
)
from .credentials import PASSWORD_PROVIDER, Credential, InvalidCredentialError
from .embed_tokens import mint_embed_token, verify_embed_token
from .google_groups import GoogleGroupsResolver, fetch_google_groups
from .identity import EmbedTokenProvider, SessionCookieProvider
from .password import PasswordAuthenticationBackend
from .providers import GoogleOAuth2Provider
from .router import router
from .session_store import AuthSessionStore
from .tables import AUTH_SCHEMA
from .throttle import LoginThrottles
from .types import (  # noqa: F401 — Principal is re-exported for the dependency's callers
    AuthenticationResponse,
    DirectoryUser,
    Principal,
    Session,
    SessionStore,
    User,
)

logger = logging.getLogger("serve")

#: The extension id, which doubles as its database module namespace (``auth/*``).
EXTENSION_ID = "auth"

#: How often the sweep below runs. Sessions and OAuth2 states are only ever filtered at read time,
#: so without it those tables grow without bound.
_CLEANUP_INTERVAL_S = 3600


def auth_config_from_env() -> AuthConfig | None:
    """An :class:`AuthConfig` from ``GOOGLE_CLIENT_ID``/``GOOGLE_CLIENT_SECRET``/``BASE_URL``, or
    ``None`` when Google OAuth2 isn't configured — the embed-token path still works, and cookie
    sign-in reports itself unavailable rather than failing confusingly at Google."""
    client_id, client_secret = google_client_id(), google_client_secret()
    if not client_id or not client_secret:
        return None
    return AuthConfig(
        provider=GoogleOAuth2Provider,
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=f"{base_url().rstrip('/')}/api/auth/callback/google",
        ggg_url=ggg_url(),
        ggg_token=ggg_token(),
        roles=declared_roles(),
    )


async def sweep_expired_rows(db: Any) -> None:
    """One cleanup pass over the auth tables that accumulate expired rows: login sessions and their
    OAuth2 states. The connection step-up flow's CSRF states are the connections extension's own
    sweep (``rb2.connections``).

    Factored out of the loop so a test can run a pass without waiting out its sleep.
    """
    await AuthSessionStore(db).cleanup_expired()


async def _cleanup_loop(db: Any) -> None:
    """Periodically purge expired sessions and OAuth2 states.

    The first sweep runs **immediately**, not an hour in. Sleeping first would mean a server that
    restarts more often than the interval — a deploy, a crash loop, every local dev run — never
    sweeps at all, which is exactly the unbounded growth this loop exists to prevent.
    """
    while True:
        try:
            await sweep_expired_rows(db)
        except Exception:
            logger.exception("auth cleanup failed")
        await asyncio.sleep(_CLEANUP_INTERVAL_S)


def google_oauth(auth_config: AuthConfig | None = None, *, password_auth: bool | None = None) -> Extension:
    """This package's :class:`~rb2.core.extension.Extension`, optionally with explicit config.

    ``auth_config`` left ``None`` means read the environment at startup
    (:func:`auth_config_from_env`). This extension owns ``app.state.auth_config`` outright — core
    has no auth-shaped parameter any more, so passing a config here is the only
    way to configure sign-in other than the environment. It also owns the sign-in description core
    serves from ``/api/config`` (``app.state.authentication``), for the same reason: the shape of a
    Google client is this package's to know.

    ``password_auth`` turns the local username/password provider on; ``None`` means
    read ``LOCAL_PASSWORD_AUTH`` from the environment. It is a separate switch from ``auth_config``
    because the two are independent — a deployment may want either, both, or neither — and because
    a local provider needs no configuration to work, so nothing about the environment could imply
    consent to it.
    """

    @asynccontextmanager
    async def _lifespan(app: Any) -> AsyncIterator[None]:
        app.state.auth_config = auth_config if auth_config is not None else auth_config_from_env()
        local_password = password_auth if password_auth is not None else password_auth_enabled()
        # Held on the app, not built per request: these are the failed-login windows, and a counter
        # rebuilt for each attempt counts to one forever. Its presence is also what the login route
        # reads as "this deployment asked for password sign-in".
        app.state.password_throttles = LoginThrottles() if local_password else None

        # What `/api/config` reports to a browser, published rather than left for core to derive:
        # core has no business knowing what an AuthConfig is or that an OAuth2 provider carries a
        # `name` (see rb2.serve.identity.sign_in_description).
        #
        # Assembled from each provider independently. Reporting one `auth_types` entry per
        # *available* flow is what lets the SPA render a Google button, a password form, or both,
        # without a second endpoint to ask — and it is why an unconfigured Google client no longer
        # suppresses the whole description, only its own entry.
        auth_types = [
            *(["oauth2"] if app.state.auth_config is not None else []),
            *([PASSWORD_PROVIDER] if local_password else []),
        ]
        if auth_types:
            app.state.authentication = {
                "enabled": True,
                "auth_types": auth_types,
                "oauth2_providers": (
                    [app.state.auth_config.provider.name] if app.state.auth_config is not None else []
                ),
                # The roles an operator may hand out, published for the same reason the provider
                # list is: the launcher's console renders a checkbox per declared role when adding
                # or editing a user, and it has no other way to learn what this project's roles are.
                #
                # Read off the OAuth2 config when there is one and from the environment otherwise —
                # a password-only deployment has no `AuthConfig` at all, and its directory still
                # hands out roles.
                "roles": list(app.state.auth_config.roles if app.state.auth_config is not None else declared_roles()),
            }
        else:
            # Nothing here can start a sign-in a browser could complete. Left unpublished, so a
            # client is told there is no sign-in rather than shown a screen with no button behind
            # it; the embed-token path is unaffected and still works.
            logger.warning(
                "No sign-in flow is configured: Google OAuth2 is unset (GOOGLE_CLIENT_ID/"
                "GOOGLE_CLIENT_SECRET are missing or still the .env.example placeholder) and "
                f"{PASSWORD_AUTH_ENV} is off — cookie-based sign-in is unavailable; protected "
                "endpoints will 401 for any request without a valid embed bearer token."
            )
        task = asyncio.create_task(_cleanup_loop(app.state.db))
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    return Extension(
        id=EXTENSION_ID,
        schema=AUTH_SCHEMA,
        routers=[router],
        lifespan=_lifespan,
        # Order is precedence and precedence is a security property, so it is stated here rather
        # than left to the alphabetical ordering extensions get everywhere else. Bearer first: a
        # host that minted a token for a specific user is more specific than whatever session the
        # browser happens to be carrying.
        identity=lambda: IdentityContribution(
            providers=(EmbedTokenProvider(), SessionCookieProvider()),
            # AuthSessionStore satisfies rb2.serve.identity.UserDirectory structurally — same two
            # methods, already returning DirectoryUser. No adapter needed.
            directory=AuthSessionStore,
        ),
    )


def extension() -> Extension:
    """The zero-argument factory the ``rb2.extensions`` entry point names."""
    return google_oauth()


__all__ = [
    "ADMIN_ROLE",
    "AUTH_SCHEMA",
    "PASSWORD_AUTH_ENV",
    "PASSWORD_PROVIDER",
    "AuthConfig",
    "AuthSessionStore",
    "AuthenticationResponse",
    "Credential",
    "DirectoryUser",
    "EmbedTokenProvider",
    "GoogleGroupsResolver",
    "GoogleOAuth2Provider",
    "InvalidCredentialError",
    "LoginThrottles",
    "OAuth2AuthenticationBackend",
    "PasswordAuthenticationBackend",
    "Principal",
    "Session",
    "SessionCookieProvider",
    "SessionStore",
    "User",
    "auth_config_from_env",
    "derive_tenant_key",
    "extension",
    "fetch_google_groups",
    "google_oauth",
    "mint_embed_token",
    "new_session",
    "password_auth_enabled",
    "router",
    "sweep_expired_rows",
    "verify_embed_token",
]
