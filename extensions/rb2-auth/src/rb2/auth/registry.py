"""The sign-in providers a project serves, in one place instead of six.

Google came first (ADR 0039), then the local password provider (ADR 0047), then console-created
users. Each arrived as one more branch on the same pair of app-state sentinels — ``auth_config is
not None`` and ``password_throttles is not None`` — until six call sites were deriving one fact:
*which providers can sign someone in here?* The routes, the ``/api/config`` description, the
``x-ragbits-directory-providers`` header and the console's create-user validation all asked it
separately, which is how they drift.

This module is that fact, held once. A provider becomes a value in a list rather than a branch in
six functions.

**Two protocols, not one.** A redirect flow and a credentials flow do not have the same shape and
pretending otherwise costs more than it saves: a single ``start_login()`` returning "an authorize
URL, or nothing" makes every caller branch on the ``None`` anyway, and the routes already branch —
a redirect flow is a ``GET`` ending in a ``302``, a credentials flow is a ``POST`` with a body.
:class:`SignInProvider` holds what every provider publishes; :class:`RedirectProvider` and
:class:`CredentialsProvider` each add only the operation their own flow needs.

**Failure is named, not flattened.** Both flows return a small union rather than a boolean and a
string, because the router has to map the failure to a status code a client can act on, and the
distinctions are load-bearing: ``exchange`` is a 400 and ``identity`` a 401 on the redirect side
(the split the Google callback has always made), and the credentials side keeps
``credentials``/``disabled``/``throttled`` apart for the reasons ADR 0047 sets out at length. A
provider that answers ``success=False`` and an error string would force the router to guess.

**Who owns the CSRF state.** The router, not the provider. State generation, persistence and
single-use consumption are the same for every redirect provider and they are a security property,
so they live in one place; a provider is handed the state to embed and never sees it again. A
provider that got to mint its own would be a provider that could get it wrong on its own.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field, replace
from typing import Any, Generic, Literal, Protocol, runtime_checkable

from fastapi import Request
from rb2.db import Database
from rb2.ext.http import FixedWindowLimit

from .backends import AuthConfig
from .config import sign_in_starts_per_hour
from .credentials import PASSWORD_PROVIDER
from .id_token import (
    DEFAULT_CLOCK_SKEW_S,
    DEFAULT_JWKS_MIN_REFETCH_S,
    DEFAULT_JWKS_TTL_S,
    IdTokenRejected,
    IdTokenRules,
    JwksCache,
    JwksUnavailable,
    verify_id_token,
)
from .password import LoginOutcome, PasswordAuthenticationBackend
from .session_store import AuthSessionStore
from .state import auth_state
from .throttle import LoginThrottles
from .types import AuthenticationResponse, TUser, User

logger = logging.getLogger(__name__)

#: How a provider signs someone in. ``redirect`` sends the browser to an issuer and takes it back;
#: ``credentials`` takes a secret this project itself can verify; ``launcher`` is reached only
#: through the launcher's login hook (the developer sign-in, ADR 0167), so this server offers no
#: route to start it. The SPA renders a button per ``redirect`` provider and a form when any
#: ``credentials`` provider is offered.
ProviderKind = Literal["redirect", "credentials", "launcher"]


@dataclass(frozen=True, slots=True)
class SignInCompleted:
    """A redirect flow that ended at a session. Symmetric with :class:`~rb2.auth.password.LoginAccepted`."""

    user: User
    session_id: str


@dataclass(frozen=True, slots=True)
class SignInFailed:
    """A redirect flow that did not.

    ``reason`` is what the router maps to a status: ``exchange`` means the issuer would not trade
    the code for a token (400 — the request was bad), ``identity`` means it did but the caller could
    not be resolved to a user (401 — the request was fine, the answer is no). Folding the two into
    one status is what the Google callback has always avoided, so the union preserves it.
    """

    reason: Literal["exchange", "identity", "refused"]
    message: str | None = None
    #: With ``reason="refused"``: the status the application chose (:class:`~rb2.auth.types.SignInRefused`).
    status_code: int | None = None


RedirectOutcome = SignInCompleted | SignInFailed


def outcome_of(response: AuthenticationResponse) -> RedirectOutcome:
    """A backend's answer as a redirect outcome, keeping a refusal's status."""
    if response.success and response.user is not None and response.session_id:
        return SignInCompleted(user=response.user, session_id=response.session_id)
    if response.status_code is not None:
        return SignInFailed("refused", response.error_message, status_code=response.status_code)
    return SignInFailed("identity", response.error_message or "Authentication failed")


class SignInProvider(Protocol):
    """What every provider publishes, whatever its flow.

    Read-only properties rather than attributes so an implementation is free to compute them — the
    OAuth2 adapter below reads its name off the configured :class:`~rb2.auth.providers.OAuth2Provider`
    rather than storing a second copy that could disagree with it.
    """

    @property
    def name(self) -> str:
        """The wire identifier: the ``{provider}`` in a route, the value stored on a session row."""
        ...

    @property
    def display_name(self) -> str:
        """What a sign-in screen calls it."""
        ...

    @property
    def kind(self) -> ProviderKind: ...


class RedirectProvider(SignInProvider, Protocol):
    """Signs a user in by sending their browser to an issuer and receiving it back with a code."""

    async def start(
        self, db: Database, *, state: str, code_challenge: str | None = None, nonce: str | None = None
    ) -> str:
        """The issuer URL to send the browser to, carrying ``state`` for the callback to check.

        ``code_challenge`` is the PKCE challenge (RFC 7636) the router minted with the state. A
        provider whose issuer cannot do PKCE simply does not put it in the URL, and then receives
        ``code_verifier=None`` at :meth:`complete` — the pair is all-or-nothing.

        ``nonce`` is minted with the state too and travels in the clear (OIDC Core §3.1.2.1); the
        issuer copies it into the ID token, and :meth:`complete` refuses a token carrying anything
        else (ADR 0072).

        Awaitable even though building a URL is string work, because for some providers it is not:
        an OIDC issuer's authorization endpoint is *discovered* (:class:`~rb2.auth.oidc.OidcSignInProvider`),
        and a seam that forced that fetch to happen synchronously would have it block the event loop
        or happen at boot, where an unreachable issuer becomes a server that will not start.

        Persisting ``state`` is the router's job and happens after this returns — so a provider
        cannot forget to do it.
        """
        ...

    async def complete(
        self, db: Database, *, code: str, code_verifier: str | None = None, nonce: str | None = None
    ) -> RedirectOutcome:
        """Redeem ``code`` and, on success, write the session it earns.

        The state has already been validated and consumed by the time this is called;
        ``code_verifier`` and ``nonce`` are whatever was stored beside it.
        """
        ...

    async def sign_out_url(self, *, return_to: str) -> str | None:
        """Where the browser must go to end this issuer's *own* session, or ``None`` if it keeps none.

        Deleting the local row is not a sign-out for an issuer holding a cookie: the next sign-in is
        answered from it with no prompt. The router returns this for the caller to navigate to
        rather than redirecting, because ``/logout`` is called with ``fetch``, where a 302 is
        followed invisibly and never reaches the page.

        **Never raises.** A logout that 502s because an issuer is down is a session the user cannot
        end; the local row goes either way, so an implementation that cannot answer returns ``None``.
        """
        ...


@runtime_checkable
class ClaimsSignInProvider(Protocol):
    """A redirect provider that can also finish a sign-in from claims somebody else verified.

    The launcher's login hook is that somebody (ADR 0144): it ran the redirect flow itself and hands
    the project the verified identity. The provider's part — its ``user_factory``, the tenant rule,
    the account resolution and the session write — is the same as after its own callback.
    """

    @property
    def name(self) -> str: ...

    async def sign_in_with_claims(self, db: Database, claims: dict[str, Any]) -> RedirectOutcome: ...


class CredentialsProvider(SignInProvider, Protocol):
    """Signs a user in against a secret this project can verify itself, with no third party."""

    async def authenticate(
        self, db: Database, *, username: str, password: str, address: str | None
    ) -> LoginOutcome: ...


class OAuth2SignInProvider(Generic[TUser]):
    """The OAuth2/OIDC redirect flow, over an :class:`~rb2.auth.backends.AuthConfig`.

    ``user_factory`` is the app's seat: handed one, the sign-in builds the app's own user model
    (``OAuth2SignInProvider[AcmeUser](config, user_factory=acme_user)``) instead of the issuer's
    default :class:`~rb2.auth.types.User`. The config's provider constant is left as it is; the
    factory rides on a copy (:meth:`~rb2.auth.providers.OAuth2Provider.with_user_factory`).

    A thin seat for the backend rather than a rewrite of it:
    :class:`~rb2.auth.backends.OAuth2AuthenticationBackend`
    still owns the exchange, the group lookup and the session write, and it is still built per
    request over the process-wide database (see :meth:`AuthConfig.backend`) because a view is cheap
    and there is no per-request resource to manage.

    The ID token is verified here for the same reason it is verified in
    :class:`~rb2.auth.oidc.OidcSignInProvider`, and to the same rules (ADR 0072). This is the seat
    for an issuer whose endpoints are known constants — Google, Slack (ADR 0165) — so nothing here
    has to be discovered: the issuer and key set are two more constants beside its endpoints.
    """

    def __init__(
        self,
        config: AuthConfig,
        *,
        user_factory: Callable[[dict[str, Any]], TUser | Awaitable[TUser]] | None = None,
        clock_skew_s: float = DEFAULT_CLOCK_SKEW_S,
        jwks_ttl_s: float = DEFAULT_JWKS_TTL_S,
        jwks_min_refetch_s: float = DEFAULT_JWKS_MIN_REFETCH_S,
    ) -> None:
        jwks_url = config.provider.jwks_url
        if not jwks_url:
            # The other shape `OAuth2Provider` admits — an issuer with no ID token — needs a sign-in
            # provider of its own that establishes identity some other way (ADR 0165); this one would
            # have nothing to verify.
            raise ValueError(f"provider {config.provider.name!r} mints no ID token; OAuth2SignInProvider needs one")
        if user_factory is not None:
            config = replace(config, provider=config.provider.with_user_factory(user_factory))
        self._config = config
        # Relying-party settings, not issuer facts — which is why they sit here beside the config
        # rather than on the provider constant, and why the same three environment variables that
        # tune the generic OIDC provider tune this one (ADR 0072).
        self._clock_skew_s = clock_skew_s
        # Built once, with the provider (its first fetch is the first sign-in's): the key set is a
        # fact about the issuer, and the cache's floor only means something if every sign-in shares it.
        self._jwks = JwksCache(jwks_url=jwks_url, ttl_s=jwks_ttl_s, min_refetch_s=jwks_min_refetch_s)

    @property
    def config(self) -> AuthConfig:
        """The configuration behind this provider, for the routes that still need the whole thing."""
        return self._config

    @property
    def name(self) -> str:
        return self._config.provider.name

    @property
    def display_name(self) -> str:
        return self._config.provider.display_name

    @property
    def kind(self) -> ProviderKind:
        return "redirect"

    async def start(
        self, db: Database, *, state: str, code_challenge: str | None = None, nonce: str | None = None
    ) -> str:
        # S256 and OIDC nonces are used whenever the router offers them; an issuer that does not
        # know PKCE ignores the challenge (RFC 6749 §3.1).
        return self._config.backend(db).authorize_url_for(state, code_challenge, nonce)

    async def sign_out_url(self, *, return_to: str) -> str | None:
        return self._config.sign_out_url(return_to)

    async def complete(
        self, db: Database, *, code: str, code_verifier: str | None = None, nonce: str | None = None
    ) -> RedirectOutcome:
        provider = self._config.provider
        backend = self._config.backend(db)
        id_token = await backend.exchange_code_for_id_token(code, code_verifier)
        if id_token is None:
            return SignInFailed("exchange", "Failed to exchange authorization code")
        try:
            claims = await verify_id_token(
                id_token,
                rules=IdTokenRules(
                    issuer=provider.issuers, audience=self._config.client_id, leeway_s=self._clock_skew_s
                ),
                keys=self._jwks,
                nonce=nonce or "",
            )
        except IdTokenRejected as exc:
            logger.warning("Refused a %s sign-in: %s", provider.name, exc)
            return SignInFailed("identity", "The issuer's identity assertion could not be verified")
        except JwksUnavailable as exc:
            raise SignInUnavailableError(f"Could not read the {provider.name} issuer's signing keys: {exc}") from exc
        return outcome_of(await backend.authenticate_with_claims(claims))

    async def sign_in_with_claims(self, db: Database, claims: dict[str, Any]) -> RedirectOutcome:
        """Finish a sign-in from claims the launcher verified (ADR 0144), through this issuer's factory."""
        return outcome_of(await self._config.backend(db).authenticate_with_claims(claims))

    async def prepare_link(self, db: Database, claims: dict[str, Any]) -> User:
        """Validate a new sign-in identity before linking it to an authenticated account."""
        return await self._config.backend(db).prepare_link(claims)


class PasswordSignInProvider:
    """The local username/password flow (ADR 0047).

    **Owns its throttle**, which is the point of putting it here. The failed-login windows have to
    outlive a request or a rate limit counts to one forever, so they used to sit on
    ``app.state.password_throttles`` — where their mere presence also doubled as the "password
    sign-in is on" flag. That worked while there could only be one credentials provider. Held on the
    provider instead, a second one gets its own windows instead of silently getting none.
    """

    def __init__(self, *, session_expiry_hours: int = 24) -> None:
        self._throttles = LoginThrottles()
        self._session_expiry_hours = session_expiry_hours

    @property
    def name(self) -> str:
        return PASSWORD_PROVIDER

    @property
    def display_name(self) -> str:
        return "Email address and password"

    @property
    def kind(self) -> ProviderKind:
        return "credentials"

    @property
    def throttles(self) -> LoginThrottles:
        """Exposed for tests that drive the window directly; nothing on a request path reads it."""
        return self._throttles

    async def authenticate(self, db: Database, *, username: str, password: str, address: str | None) -> LoginOutcome:
        backend = PasswordAuthenticationBackend(AuthSessionStore(db), self._throttles, self._session_expiry_hours)
        return await backend.authenticate(username, password, address=address)


class SignInUnavailableError(RuntimeError):
    """A provider that cannot start or finish a sign-in right now through no fault of the caller.

    Raised for an upstream this server depends on but does not control — an OIDC issuer that will
    not answer its discovery request, say. The router maps it to a 502, which is the honest answer:
    the request was fine, the gateway behind it was not, and retrying may well work. It exists on
    the seam rather than in one provider so the routes stay provider-neutral — a router that had to
    know about :class:`~rb2.auth.oidc.OidcDiscoveryError` by name would need a new branch for
    every provider that can be upstream of something.
    """


class DuplicateProviderError(ValueError):
    """Two providers claiming one name — a boot error, never a request-time one."""


@dataclass(frozen=True, slots=True)
class SignInRegistry:
    """The providers this project serves, in the order they were declared.

    Order is the order a sign-in screen offers them, so it is the app author's to choose and is
    preserved rather than sorted. Empty is a coherent state, not a failure: a server with no
    provider still verifies embed tokens and still serves its user directory — it just cannot start
    a sign-in, which is exactly what it then reports.
    """

    providers: tuple[SignInProvider, ...] = ()
    #: The hourly cap on starting a redirect sign-in, counted per source address (ADR 0058).
    #:
    #: It lives here rather than on a provider because the thing it protects is not a provider's:
    #: ``/authorize/{provider}`` mints the state and the PKCE verifier itself, deliberately, and
    #: each call writes a row that survives the request. One window across the registry, not one
    #: per provider, so listing a second issuer cannot double what an address may mint.
    #:
    #: ``compare=False`` keeps a counter out of the identity of a registry — two registries are the
    #: same registry when they offer the same providers, whatever either has counted.
    sign_in_starts: FixedWindowLimit = field(
        default_factory=lambda: FixedWindowLimit(sign_in_starts_per_hour), compare=False
    )

    def __post_init__(self) -> None:
        seen: set[str] = set()
        for provider in self.providers:
            if provider.name in seen:
                # Named rather than last-wins: two providers under one name means one of them is
                # unreachable, and finding that out from a login that silently goes to the wrong
                # issuer is worse than not booting.
                raise DuplicateProviderError(f"Duplicate sign-in provider name: {provider.name!r}")
            if provider.kind == "redirect" and provider.name == PASSWORD_PROVIDER:
                # `create_local_user` links identities under ("password", <address>); a redirect
                # issuer wearing that name could resolve those links with its own `sub` claims and
                # no verification (the linked-identity exemption, retired record 0069; current contract:
                # ADR 0237). Reserved at boot for the same reason a duplicate is: finding out from a sign-in
                # is worse.
                raise DuplicateProviderError(f"{PASSWORD_PROVIDER!r} is reserved for the local credentials provider")
            seen.add(provider.name)

    def __iter__(self) -> Iterator[SignInProvider]:
        return iter(self.providers)

    def __len__(self) -> int:
        return len(self.providers)

    def __bool__(self) -> bool:
        return bool(self.providers)

    def by_name(self, name: str) -> SignInProvider | None:
        return next((provider for provider in self.providers if provider.name == name), None)

    def redirect_providers(self) -> tuple[RedirectProvider, ...]:
        return tuple(p for p in self.providers if p.kind == "redirect")  # type: ignore[misc]

    def credentials_providers(self) -> tuple[CredentialsProvider, ...]:
        return tuple(p for p in self.providers if p.kind == "credentials")  # type: ignore[misc]

    def names(self) -> tuple[str, ...]:
        """Every provider a user may be created against — which is every one that could sign them
        in. Creating against anything else leaves an account nobody can reach."""
        return tuple(provider.name for provider in self.providers)

    def descriptions(self) -> list[dict[str, str]]:
        """What ``/api/config`` tells a browser, so it can render a button per redirect provider and
        a form for a credentials one without a second round trip. A ``launcher`` provider is left
        out: nothing here can start it."""
        return [
            {"name": p.name, "display_name": p.display_name, "kind": p.kind}
            for p in self.providers
            if p.kind != "launcher"
        ]


def registry_of(request: Request) -> SignInRegistry:
    """This app's providers, empty when the auth extension has no state.

    Empty rather than an error because the routes serve apps whose lifespan has not run (a schema
    probe, a test building the router alone), and "no providers" is the right answer there.
    """
    state = auth_state(request)
    return state.registry if state is not None else SignInRegistry()
