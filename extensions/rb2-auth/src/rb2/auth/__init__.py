"""Sign-in for ragbits apps — a serve extension.

**Two different lists, and confusing them is the trap this docstring exists to avoid.**

:mod:`rb2.auth.registry` holds the *sign-in providers*: the ways a caller can become signed in —
an OAuth2/OIDC redirect to an issuer, a local username and password. They are this package's own,
and the routes below dispatch across them.

:class:`~rb2.serve.identity.IdentityProvider` is core's seam for *recognizing an already-
authenticated caller* on each request — the session cookie, the HMAC embed token — and there are
exactly two, contributed in precedence order (ADR 0039). Core walks them and knows nothing about
any issuer, or about passwords.

Every sign-in provider ends at the same session row, so the first list can grow without the second
one changing at all.

Installing this distribution is what turns sign-in on. The ``rb2.extensions`` entry point below
contributes:

- the ``auth/*`` tables (:data:`AUTH_SCHEMA`) — the deliberate tenant-exception namespace, since
  identity precedes tenancy;
- the ``/api/auth/*`` routes, including the launcher's private user-administration channel;
- the two identity providers, in precedence order, the user directory core renders shares from,
  and the sign-in description ``/api/config`` reports;
- a cleanup loop that sweeps expired sessions and OAuth2 states.

This package knows no issuer by name. Google, Slack and GitHub are distributions of their own —
``rb2-auth-google``, ``rb2-auth-slack``, ``rb2-auth-github`` — each registering an environment
factory under the :data:`PROVIDERS_ENTRY_POINT` group (ADR 0165). Which sign-in providers a project
serves comes from those factories, ``OIDC_*`` and ``LOCAL_PASSWORD_AUTH`` unless the app states them
itself, the way every other parameterized extension is configured::

    app.use(auth([OAuth2SignInProvider(...), PasswordSignInProvider()]))

With none of them, the extension still installs — the routes exist and report that sign-in is not
configured — because the embed-token path is independently useful and needs no provider at all.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import warnings
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from importlib.metadata import entry_points
from typing import Any

from pydantic import ValidationError
from rb2.core.extension import Extension
from rb2.serve.identity import IdentityContribution

from .backends import AuthConfig, GroupResolver, OAuth2AuthenticationBackend, new_session
from .config import (
    ADMIN_ROLE,
    PASSWORD_AUTH_ENV,
    base_url,
    declared_roles,
    oidc_audience,
    oidc_client_id,
    oidc_client_secret,
    oidc_clock_skew_s,
    oidc_display_name,
    oidc_issuer,
    oidc_jwks_min_refetch_s,
    oidc_jwks_ttl_s,
    oidc_name,
    oidc_scopes,
    oidc_sign_out_return_param,
    oidc_sign_out_url,
    password_auth_enabled,
)
from .credential_status import CredentialStatus, credential_status_router
from .credentials import PASSWORD_PROVIDER, Credential, InvalidCredentialError
from .developer import DEVELOPER_PROVIDER, DeveloperRecord, DeveloperSignInProvider, developer_user
from .embed_tokens import mint_embed_token, verify_embed_token
from .identity import EmbedTokenProvider, LinkedIdentityDirectory, SessionCookieProvider
from .launcher_login import (  # noqa: F401 — LauncherLogin and VerifiedLogin are re-exported for apps
    ConsoleRole,
    LauncherLogin,
    OnLogin,
    VerifiedLogin,
    launcher_login_router,
    launcher_sign_in_description,
    launcher_sign_in_providers,
)
from .launcher_provider import LauncherSignInProvider
from .oidc import OidcConfigurationError, OidcDiscoveryError, OidcSignInProvider
from .password import PasswordAuthenticationBackend
from .providers import OAuth2Provider, claim_is_true, isolated_tenant
from .registry import (
    CredentialsProvider,
    OAuth2SignInProvider,
    PasswordSignInProvider,
    RedirectProvider,
    SignInProvider,
    SignInRegistry,
    SignInUnavailableError,
    outcome_of,
)
from .router import admin_router, router
from .session_store import AuthSessionStore, session_store, user_model_of  # noqa: F401 — re-exported for apps
from .tables import AUTH_SCHEMA
from .throttle import LoginThrottles
from .types import (  # noqa: F401 — Principal is re-exported for the dependency's callers
    AuthenticationResponse,
    DirectoryUser,
    Principal,
    Session,
    SessionStore,
    SignInRefused,
    TUser,
    User,
)

logger = logging.getLogger("serve")

#: The extension id, which doubles as its database module namespace (``auth/*``).
EXTENSION_ID = "auth"

#: The entry-point group a provider distribution registers under: each value is a zero-argument
#: callable returning the :class:`~rb2.auth.registry.SignInProvider` its environment configures, or
#: ``None`` when that issuer is not configured here (ADR 0165).
PROVIDERS_ENTRY_POINT = "rb2.auth.providers"

#: How often the sweep below runs. Sessions and OAuth2 states are only ever filtered at read time,
#: so without it those tables grow without bound.
_CLEANUP_INTERVAL_S = 3600


def installed_providers_from_env() -> list[SignInProvider]:
    """The providers every installed issuer distribution configures from the environment.

    Ordered by entry-point name, so the sign-in screen is the same on every boot; an app that wants
    another order states the list itself. An issuer that is installed but not configured answers
    ``None`` and is left out — installing ``rb2-auth-github`` alone offers nobody GitHub.
    """
    providers: list[SignInProvider] = []
    for entry in sorted(entry_points(group=PROVIDERS_ENTRY_POINT), key=lambda entry: entry.name):
        provider = entry.load()()
        if provider is not None:
            providers.append(provider)
    return providers


def oidc_provider_from_env() -> OidcSignInProvider | None:
    """A generic OIDC provider from ``OIDC_ISSUER``/``OIDC_CLIENT_ID``/``OIDC_CLIENT_SECRET``, or
    ``None`` when this deployment declares no such issuer.

    Its redirect URI is derived, never configured: it is ``{BASE_URL}/api/auth/callback/{name}``,
    which is the route that exists — an operator who could spell it themselves could spell it
    wrong, and the failure lands at the issuer's consent screen rather than here.

    A misconfigured issuer (a name that cannot namespace ids, a plaintext URL) raises
    :class:`~rb2.auth.oidc.OidcConfigurationError` from here, at startup. That is deliberate: the
    alternative is a sign-in button that 500s, and unlike an unreachable issuer this is a mistake no
    amount of waiting fixes.
    """
    issuer, client_id, client_secret = oidc_issuer(), oidc_client_id(), oidc_client_secret()
    declared = (("OIDC_ISSUER", issuer), ("OIDC_CLIENT_ID", client_id), ("OIDC_CLIENT_SECRET", client_secret))
    missing = [name for name, value in declared if not value]
    if missing:
        # A *partial* configuration warns; none at all is silent. Two of the three set is an
        # operator one variable short of working, and the symptom — a provider simply not offered —
        # is indistinguishable from never having configured it. Skipping is still right (raising
        # would take the embed-token path and every other provider down with it); doing it without
        # a word is what makes the mistake expensive to find.
        if len(missing) < len(declared):
            logger.warning(
                "OIDC sign-in is not configured and will not be offered: %s missing (set them, or "
                "unset the rest to configure no OIDC provider at all).",
                ", ".join(missing),
            )
        return None
    name = oidc_name()
    return OidcSignInProvider(
        name=name,
        issuer=issuer,
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=f"{base_url().rstrip('/')}/api/auth/callback/{name}",
        display_name=oidc_display_name(),
        scopes=oidc_scopes(),
        sign_out_url=oidc_sign_out_url(),
        sign_out_return_param=oidc_sign_out_return_param(),  # type: ignore[arg-type]
        audience=oidc_audience(),
        clock_skew_s=oidc_clock_skew_s(),
        jwks_ttl_s=oidc_jwks_ttl_s(),
        jwks_min_refetch_s=oidc_jwks_min_refetch_s(),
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


def _registry_from_env(auth_config: AuthConfig | None, password_auth: bool | None) -> SignInRegistry:
    """The providers a deployment asked for, from an explicit config and/or the environment.

    Redirect providers first — the installed issuers (or the app's ``auth_config`` in their place),
    then a generic OIDC issuer — and the local password form last, which is the order a sign-in
    screen renders and the order these are usually wanted in: the password form is the fallback for
    whoever the IdP does not cover.

    ``auth_config``/``password_auth`` are arguments because an app may state them; the OIDC provider
    is environment-only here, since an app that wants to state one passes it in ``providers``.
    """
    local_password = password_auth if password_auth is not None else password_auth_enabled()
    providers: list[SignInProvider] = []
    if auth_config is not None:
        # The three tuning settings are the relying party's, not the issuer's, so the variables that
        # tune the generic OIDC provider tune this one too (ADR 0072).
        providers.append(
            OAuth2SignInProvider(
                auth_config,
                clock_skew_s=oidc_clock_skew_s(),
                jwks_ttl_s=oidc_jwks_ttl_s(),
                jwks_min_refetch_s=oidc_jwks_min_refetch_s(),
            )
        )
    else:
        providers.extend(installed_providers_from_env())
    oidc = oidc_provider_from_env()
    if oidc is not None:
        providers.append(oidc)
    if local_password:
        providers.append(PasswordSignInProvider())
    return SignInRegistry(tuple(providers))


def auth(
    providers: Sequence[SignInProvider] | None = None,
    *,
    auth_config: AuthConfig | None = None,
    password_auth: bool | None = None,
    user_model: type[User] = User,
    console_role: ConsoleRole | None = None,
    on_login: OnLogin | None = None,
    contribute_identity: bool = True,
    credential_status: CredentialStatus | None = None,
) -> Extension:
    """This package's :class:`~rb2.core.extension.Extension` — sign-in, however many ways.

    Two ways to say what this project serves, and they are mutually exclusive because mixing them
    would leave the resulting order and precedence to guesswork:

    - ``providers`` states the list outright, in the order a sign-in screen should offer them::

          app.use(auth([OAuth2SignInProvider(google), PasswordSignInProvider()]))

    - leaving it ``None`` builds the list from ``auth_config`` and ``password_auth``, either of
      which falls back to the environment (each installed issuer distribution's variables —
      ``GOOGLE_CLIENT_ID``, ``SLACK_CLIENT_ID``, ... — then ``OIDC_*`` and ``LOCAL_PASSWORD_AUTH``).
      This is what installing the package alone does.

    Provider instances passed in ``providers`` are the **caller's**, and some of them carry state —
    a :class:`~rb2.auth.registry.PasswordSignInProvider` owns its failed-login windows. Handing
    one extension to two apps therefore shares those windows between them. That is the caller's
    choice to make and usually the wrong one; the environment path builds a fresh set per app.

    ``user_model`` is the app's user type — :class:`~rb2.auth.types.User` or a subclass that adds the
    fields the app needs. It is what a provider's ``user_factory`` returns, what ``auth/sessions``
    rows are read back as, and what ``/api/auth/user`` reports beyond the base fields. Its extra fields
    need defaults: a session a provider without an app factory wrote (the password login) is
    restored as this model too.

    ``console_role`` and ``on_login`` are the application's part of the launcher's login hook, which
    this extension hosts at ``POST /api/launcher/auth/login`` (ADR 0144, ADR 0154): the role this
    person holds in the console (ADR 0151), and what to do with the provider tokens once the
    session exists. The hook builds the user with the declared provider's ``user_factory``; a
    provider the app did not declare is refused. Without a launcher the route refuses every call.

    ``credential_status`` answers ``GET /api/auth/credentials/{provider}/status`` for the signed-in
    person: whether the credential the application keeps for that provider still works (a refresh
    token for background runs, say), as a JSON object the browser reads, or ``None`` for a provider
    the application holds nothing for. Without it the route answers 404 for every provider.

    ``contribute_identity`` is for an application that resolves its own principals — behind the
    launcher, one that reads the assertion itself and builds its ``Principal`` from the session it
    gets back through ``session_store(app)``. The identity seam admits one contributor (ADR 0039),
    so ``False`` leaves it to the application's extension, and the browser sign-in routes
    (``/api/auth/login``, ``authorize``, ``callback``, ``logout``, ``user``, ...) are not mounted:
    nobody reads a session they would create. The account administration under
    ``/api/auth/admin/`` and the launcher's login hook stay; everything else here still applies.

    ``password_auth`` is a separate switch from ``auth_config`` because the two are independent — a
    deployment may want either, both, or neither — and because a local provider needs no
    configuration to work, so nothing about the environment could imply consent to it.

    This extension owns ``app.state.sign_in_providers`` outright, and publishes the sign-in
    description core serves from ``/api/config`` (``app.state.authentication``): core has no
    business knowing what an ``AuthConfig`` is or that a provider carries a ``name``.
    """
    if providers is not None and (auth_config is not None or password_auth is not None):
        raise ValueError("auth(): pass either an explicit `providers` list or `auth_config`/`password_auth`, not both")
    if not (isinstance(user_model, type) and issubclass(user_model, User)):
        raise TypeError(f"auth(): user_model must be rb2.auth.User or a subclass of it, got {user_model!r}")
    # A published field that does not exist would be a silent gap in `/api/auth/user`; said here, at
    # the declaration, so a misspelling is a call-site error rather than a missing key at runtime.
    unknown = sorted(set(user_model.public_fields) - set(user_model.model_fields))
    if unknown:
        raise TypeError(f"auth(): user_model {user_model.__name__} publishes fields it does not declare: {unknown}")
    # The one constraint on an app's extra fields, checked here rather than discovered on the first
    # request: a session row another provider wrote (the password login) holds a plain `User`, and
    # `session_store(app)` reads every row back as this model, so it has to accept that row.
    try:
        user_model.model_validate(User(user_id="probe", username="probe").model_dump(mode="json"))
    except ValidationError as exc:
        raise TypeError(
            f"auth(): user_model {user_model.__name__} cannot restore a session row written as a plain User; "
            f"its extra fields need defaults ({exc.error_count()} field(s) failed)"
        ) from exc
    # Built here rather than in the lifespan when it is explicit, so a duplicate name is a
    # construction error at the call site instead of a startup failure three frames deep.
    declared = SignInRegistry(tuple(providers)) if providers is not None else None

    @asynccontextmanager
    async def _lifespan(app: Any) -> AsyncIterator[None]:
        # The providers this project serves, built once and held for the app's lifetime — the one
        # place the rest of the package asks "which providers are there?". It replaces a pair of
        # sentinels (`auth_config is not None`, `password_throttles is not None`) that six call
        # sites were each re-deriving that answer from. The password provider owns its own
        # failed-login windows now, for the reason `PasswordSignInProvider` records.
        registry = declared if declared is not None else _registry_from_env(auth_config, password_auth)
        app.state.sign_in_providers = registry
        # The type every session read on a request path restores (`session_store(app)`), published
        # beside the registry for the same reason: one place answers "what is a user here?".
        app.state.auth_user_model = user_model

        # A *view* of the registry, not a second source of truth: the routes that still need a whole
        # OAuth2 configuration (the project's declared `roles`) read it, and it must name the same
        # client the OAuth2 provider in the registry actually uses.
        oauth = next((p for p in registry if isinstance(p, OAuth2SignInProvider)), None)
        app.state.auth_config = oauth.config if oauth is not None else None

        # What `/api/config` reports to a browser, published rather than left for core to derive:
        # core has no business knowing what an AuthConfig is or that an OAuth2 provider carries a
        # `name` (see rb2.serve.identity.sign_in_description).
        #
        # `providers` is the shape to read; `auth_types` and `oauth2_providers` are derived from the
        # same registry and kept for the clients that already parse them. Reporting one entry per
        # *available* flow is what lets the SPA render a Google button, a password form, or both,
        # without a second endpoint to ask — and it is why an unconfigured Google client does not
        # suppress the whole description, only its own entry.
        auth_types = [
            *(["oauth2"] if registry.redirect_providers() else []),
            *([PASSWORD_PROVIDER] if registry.credentials_providers() else []),
        ]
        launcher_providers = launcher_sign_in_providers()
        if launcher_providers is not None:
            # Behind the launcher the browser never reaches this extension's sign-in routes: the
            # launcher owns the session (ADR 0144) and names the providers it offers. What a client
            # is told reflects that authority; the registry's job here is the hook's factory lookup.
            # The launcher's developer entry (ADR 0167) is offered only to an application that
            # declares the provider it would land on — a non-debug build shows no button it refuses.
            offered = [
                provider
                for provider in launcher_providers
                if provider.get("kind") != "developer"
                or isinstance(registry.by_name(provider["name"]), DeveloperSignInProvider)
            ]
            app.state.authentication = launcher_sign_in_description(
                offered,
                roles=list(app.state.auth_config.roles if app.state.auth_config is not None else declared_roles()),
            )
        elif auth_types:
            app.state.authentication = {
                "enabled": True,
                "auth_types": auth_types,
                "providers": registry.descriptions(),
                "oauth2_providers": [p.name for p in registry.redirect_providers()],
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
            installed = sorted(entry.name for entry in entry_points(group=PROVIDERS_ENTRY_POINT))
            logger.warning(
                "No sign-in flow is configured: no installed issuer is configured (installed: %s), "
                f"OIDC_ISSUER is unset and {PASSWORD_AUTH_ENV} is off — cookie-based sign-in is "
                "unavailable; protected endpoints will 401 for any request without a valid embed "
                "bearer token.",
                ", ".join(installed) or "none",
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
        routers=[
            # The browser sign-in routes serve this package's own identity; an application that
            # resolves its own principals is never signed in through them, so it does not get them.
            # The account administration the launcher couriers to and the login hook stay.
            *([router] if contribute_identity else []),
            admin_router,
            launcher_login_router(console_role=console_role, on_login=on_login),
            credential_status_router(credential_status),
        ],
        lifespan=_lifespan,
        # Order is precedence and precedence is a security property, so it is stated here rather
        # than left to the alphabetical ordering extensions get everywhere else. Bearer first: a
        # host that minted a token for a specific user is more specific than whatever session the
        # browser happens to be carrying.
        identity=(
            lambda: IdentityContribution(
                providers=(EmbedTokenProvider(), SessionCookieProvider()),
                # AuthSessionStore satisfies rb2.serve.identity.UserDirectory structurally — same two
                # methods, already returning DirectoryUser. No adapter needed.
                directory=AuthSessionStore,
                # The request-free half (ADR 0174): who a linked subject is, for a channel with no
                # request from the person, and the recording of one for a caller who already proved
                # themselves the ordinary way.
                linked_identities=LinkedIdentityDirectory,
            )
        )
        if contribute_identity
        else None,
    )


def google_oauth(auth_config: AuthConfig | None = None, *, password_auth: bool | None = None) -> Extension:
    """Deprecated alias for :func:`auth`, kept one release for apps that already call it.

    The name stopped being true when this extension gained a second provider: it is the entry point
    for *sign-in*, including on a deployment that has no Google client at all. Prefer
    ``app.use(auth(...))``.
    """
    warnings.warn(
        "google_oauth() is deprecated — use auth(auth_config=..., password_auth=...) instead.",
        DeprecationWarning,
        stacklevel=2,
    )
    return auth(auth_config=auth_config, password_auth=password_auth)


def extension() -> Extension:
    """The zero-argument factory the ``rb2.extensions`` entry point names."""
    return auth()


__all__ = [
    "ADMIN_ROLE",
    "AUTH_SCHEMA",
    "PASSWORD_AUTH_ENV",
    "PASSWORD_PROVIDER",
    "PROVIDERS_ENTRY_POINT",
    "AuthConfig",
    "AuthSessionStore",
    "AuthenticationResponse",
    "Credential",
    "DEVELOPER_PROVIDER",
    "DeveloperRecord",
    "DeveloperSignInProvider",
    "CredentialsProvider",
    "DirectoryUser",
    "EmbedTokenProvider",
    "GroupResolver",
    "InvalidCredentialError",
    "LauncherSignInProvider",
    "LinkedIdentityDirectory",
    "LoginThrottles",
    "OAuth2AuthenticationBackend",
    "OAuth2Provider",
    "OAuth2SignInProvider",
    "OidcConfigurationError",
    "OidcDiscoveryError",
    "OidcSignInProvider",
    "PasswordAuthenticationBackend",
    "PasswordSignInProvider",
    "Principal",
    "RedirectProvider",
    "Session",
    "SessionCookieProvider",
    "SessionStore",
    "SignInProvider",
    "SignInRegistry",
    "SignInRefused",
    "SignInUnavailableError",
    "User",
    "auth",
    "claim_is_true",
    "developer_user",
    "extension",
    "google_oauth",
    "installed_providers_from_env",
    "isolated_tenant",
    "mint_embed_token",
    "new_session",
    "oidc_provider_from_env",
    "outcome_of",
    "password_auth_enabled",
    "router",
    "sweep_expired_rows",
    "verify_embed_token",
]
