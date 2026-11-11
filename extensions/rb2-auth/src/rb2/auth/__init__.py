"""Application identity and login hooks under the launcher's browser authentication authority.

The launcher signs every authenticated browser request. This extension resolves its assertion,
checks an application session when a login hook created one, and supplies the user directory.
Applications declare hook factories and callbacks with :func:`auth`; browser login, redirect,
callback, logout and password changes are served by the launcher (ADR 0195).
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
from rb2.ext import Console, ConsolePermission, Data, Erasure, Extension, Policy, Server, ServerContext
from rb2.ext.identity import IdentityContribution

from .authorization_server import OAuthAccessTokenProvider, authorization_server_router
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
from .entra import entra_id_provider, entra_user_factory
from .groups import GroupRoleMapping
from .identity import EmbedTokenProvider, LauncherSessionProvider, LinkedIdentityDirectory, SessionCookieProvider
from .launcher_login import (  # noqa: F401 — LauncherLogin and VerifiedLogin are re-exported for apps
    AccountId,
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
from .router import admin_router
from .service_account_keys import ServiceAccountKeyProvider
from .session_store import (  # noqa: F401 — re-exported for apps
    AuthSessionStore,
    erase_tenant,
    session_store,
    user_model_of,
)
from .state import EXTENSION_ID, AuthState, auth_state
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


#: The entry-point group a provider distribution registers under: each value is a zero-argument
#: callable returning the :class:`~rb2.auth.registry.SignInProvider` its environment configures, or
#: ``None`` when that issuer is not configured here (ADR 0165). Named ``rb2.<extension id>.<kind>``,
#: like every provider group (ADR 0260).
PROVIDERS_ENTRY_POINT = "rb2.auth.providers"

#: The group's spelling before ADR 0260, still read for one release: an issuer found only here is
#: loaded with a deprecation warning naming :data:`PROVIDERS_ENTRY_POINT`; the same name in both is
#: the new group's.
LEGACY_PROVIDERS_ENTRY_POINT = "rb2.auth.providers"

#: How often the sweep below runs. Sessions and OAuth2 states are only ever filtered at read time,
#: so without it those tables grow without bound.
_CLEANUP_INTERVAL_S = 3600


def installed_providers_from_env() -> list[SignInProvider]:
    """The providers every installed issuer distribution configures from the environment.

    Ordered by entry-point name, so the sign-in screen is the same on every boot; an app that wants
    another order states the list itself. An issuer that is installed but not configured answers
    ``None`` and is left out — installing ``rb2-auth-github`` alone offers nobody GitHub.
    """
    found = {entry.name: entry for entry in entry_points(group=PROVIDERS_ENTRY_POINT)}
    for entry in entry_points(group=LEGACY_PROVIDERS_ENTRY_POINT):
        if entry.name in found:
            continue
        logger.warning(
            "sign-in provider %r is registered under the deprecated %r entry-point group, which is read "
            "for one more release — declare it under %r instead (ADR 0260).",
            entry.name,
            LEGACY_PROVIDERS_ENTRY_POINT,
            PROVIDERS_ENTRY_POINT,
        )
        found[entry.name] = entry
    providers: list[SignInProvider] = []
    for name in sorted(found):
        provider = found[name].load()()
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
    account_id: AccountId | None = None,
    contribute_identity: bool = True,
    credential_status: CredentialStatus | None = None,
    authorization_server: bool = False,
) -> Extension:
    """Configure the application's half of launcher-owned authentication.

    ``providers`` declares the factories that admit launcher-verified identities, in order.
    An explicit list is mutually exclusive with ``auth_config`` / ``password_auth``. With no
    list, installed issuer configuration supplies the hook registry. Neither path mounts a
    browser sign-in route: the launcher is always the browser authentication authority.

    With no providers or callbacks supplied, ``auth()`` accepts the launcher's signed user
    assertion directly. It exposes the current console role, permissions and denies on the
    application's Principal; no application session is required.

    ``console_role`` and ``on_login`` declare the application's login hook. The launcher discovers
    it automatically. A returned console role provisions the account once, while the launcher has
    recorded no decision for it, and is not read again after: the console is what changes it (ADR
    0222). None is no opinion yet, an empty string is a decision for no role. ``on_login`` receives
    the application session and provider tokens; a refusal takes back the session. An application
    with a hook requires its application session on later requests.

    ``account_id`` names the id this application's own principals carry for a user, where that is
    not the auth store's; the launcher links its account to it, which is what makes the console's
    view of one person one row.

    ``user_model`` restores the application's User subclass from hook sessions. Extra fields need
    defaults. ``credential_status`` reports the state of a credential retained by the application.
    ``contribute_identity=False`` leaves principal resolution to the application's own identity
    extension while retaining the signed hook and launcher-only user directory.

    ``authorization_server`` serves the project as an OAuth 2.1 authorization server (ADR 0267): the
    metadata, dynamic registration, consent page and token endpoint an MCP client uses to act as a
    signed-in person on one endpoint of this project. Off unless asked for. Service account keys
    (ADR 0266) are recognised either way.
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
    # A group mapping that grants a role the project does not declare is a typo nobody would see: the
    # role would be held, listed nowhere and compared by nothing (ADR 0237). Said at the call site.
    vocabulary = auth_config.roles if auth_config is not None else declared_roles()
    for provider in providers or ():
        mapping = getattr(provider, "group_roles", None)
        if isinstance(mapping, GroupRoleMapping):
            try:
                mapping.check_vocabulary(vocabulary)
            except ValueError as exc:
                raise ValueError(f"auth(): provider {provider.name!r}: {exc}") from exc

    def _identity() -> IdentityContribution:
        return IdentityContribution(
            # The bearers this package issues come first, each answering only for its own prefix: a
            # key (ADR 0266) or an access token (ADR 0267) presented with a browser's assertion beside
            # it is the more specific credential.
            providers=(ServiceAccountKeyProvider(), OAuthAccessTokenProvider(), LauncherSessionProvider()),
            # AuthSessionStore satisfies rb2.serve.identity.UserDirectory structurally — same two
            # methods, already returning DirectoryUser. No adapter needed.
            directory=AuthSessionStore,
            # The request-free half (ADR 0186): who a linked subject is, for a channel with no
            # request from the person, and the recording of one for a caller who already proved
            # themselves the ordinary way.
            linked_identities=LinkedIdentityDirectory,
        )

    login_hook = providers is not None or console_role is not None or on_login is not None or auth_config is not None
    admit_launcher_identity = providers is None and auth_config is None

    @asynccontextmanager
    async def _lifespan(ctx: ServerContext) -> AsyncIterator[AuthState]:
        # The providers this project serves, built once and held for the app's lifetime — the one
        # place the rest of the package asks "which providers are there?". It replaces a pair of
        # sentinels (`auth_config is not None`, `password_throttles is not None`) that six call
        # sites were each re-deriving that answer from. The password provider owns its own
        # failed-login windows now, for the reason `PasswordSignInProvider` records.
        registry = declared if declared is not None else _registry_from_env(auth_config, password_auth)
        # A *view* of the registry, not a second source of truth: the routes that still need a whole
        # OAuth2 configuration (the project's declared `roles`) read it, and it must name the same
        # client the OAuth2 provider in the registry actually uses.
        oauth = next((p for p in registry if isinstance(p, OAuth2SignInProvider)), None)
        # The extension's state (ADR 0256): the registry, the type every session read on a request
        # path restores (`session_store(request)`) — one place answers "what is a user here?" — and
        # whether a login hook is required.
        state = AuthState(
            registry=registry,
            user_model=user_model,
            requires_hook=login_hook,
            config=oauth.config if oauth is not None else None,
        )

        # What `/api/config` reports to a browser, published rather than left for core to derive:
        # core has no business knowing what an AuthConfig is or that an OAuth2 provider carries a
        # `name` (see rb2.serve.identity.sign_in_description).
        #
        # `providers` is the shape to read; `auth_types` and `oauth2_providers` are derived from the
        # same registry and kept for the clients that already parse them. Reporting one entry per
        # *available* flow is what lets the SPA render a Google button, a password form, or both,
        # without a second endpoint to ask — and it is why an unconfigured Google client does not
        # suppress the whole description, only its own entry.
        offered = [
            provider
            for provider in launcher_sign_in_providers()
            if (
                provider.get("kind") != "developer"
                or isinstance(registry.by_name(provider["name"]), DeveloperSignInProvider)
            )
            and (
                provider.get("kind") != "credentials"
                or not login_hook
                or admit_launcher_identity
                or isinstance(registry.by_name(provider["name"]), PasswordSignInProvider)
            )
        ]
        # Core reads this slot itself (`rb2.core.identity.sign_in_description`, for `/api/config`).
        ctx.app.state.authentication = launcher_sign_in_description(
            offered,
            roles=list(state.config.roles if state.config is not None else declared_roles()),
        )
        task = asyncio.create_task(_cleanup_loop(ctx.db))
        try:
            yield state
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    return Extension(
        EXTENSION_ID,
        data=Data(schema=AUTH_SCHEMA, erasure=Erasure(tenant=erase_tenant)),
        server=Server(
            routers=(
                # Browser authentication belongs to the launcher; only its private hook and directory stay.
                admin_router,
                launcher_login_router(
                    console_role=console_role,
                    on_login=on_login,
                    admit_launcher_identity=admit_launcher_identity,
                    account_id=account_id,
                ),
                credential_status_router(credential_status),
                *((authorization_server_router(),) if authorization_server else ()),
            ),
            lifespan=_lifespan,
            config=lambda: {"login_hook": login_hook, "authorization_server": authorization_server},
        ),
        console=Console(
            permissions=(
                ConsolePermission("admin:auth:users:read", "Read project users"),
                ConsolePermission("admin:auth:users:manage", "Manage project users"),
            )
        ),
        # The launcher's assertion is the sole browser credential (ADR 0195).
        policy=Policy(identity=_identity) if contribute_identity else None,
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
    "AuthState",
    "AuthenticationResponse",
    "Credential",
    "DEVELOPER_PROVIDER",
    "DeveloperRecord",
    "DeveloperSignInProvider",
    "CredentialsProvider",
    "DirectoryUser",
    "EmbedTokenProvider",
    "GroupResolver",
    "GroupRoleMapping",
    "InvalidCredentialError",
    "LEGACY_PROVIDERS_ENTRY_POINT",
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
    "LauncherSessionProvider",
    "OAuthAccessTokenProvider",
    "ServiceAccountKeyProvider",
    "SessionCookieProvider",
    "SessionStore",
    "SignInProvider",
    "SignInRegistry",
    "SignInRefused",
    "SignInUnavailableError",
    "User",
    "auth",
    "auth_state",
    "claim_is_true",
    "developer_user",
    "entra_id_provider",
    "entra_user_factory",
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
