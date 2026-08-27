"""A generic OpenID Connect provider — the built-in the registry seam exists to make cheap.

Google's endpoints are three constants in :mod:`rb2.auth.providers` because Google's endpoints are
known. Any other issuer's are not, and asking an operator to copy three URLs out of someone's
documentation is asking them to get one wrong: OIDC issuers publish them at a well-known path
precisely so nobody has to. So this provider is configured by *issuer URL* and discovers the rest
(OpenID Connect Discovery 1.0 §4).

**Discovery is lazy, not a boot step.** Fetching at startup would make a reachable issuer a
condition of the process starting — an IdP with a bad minute would turn into a server that will not
boot, including for the embed-token path and every other provider it serves. Discovered once on the
first sign-in, cached for the process, and retried on the next attempt if it failed: a sign-in
cannot work while the issuer is down anyway, and nothing else has to care.

**What is checked, and why.** The document's own ``issuer`` must equal the configured one — that is
the check that stops a redirect to an issuer other than the one an operator named (OIDC Discovery
§4.3), and it is the whole basis for trusting the three URLs that come back with it. The endpoints
must be HTTPS, because a token or an access token travels over each of them.

**What is deliberately not done: the ID token is not validated.** This provider reads identity from
the userinfo endpoint over TLS using the access token it just obtained, exactly as the Google flow
does — it never parses ``id_token``, so it needs no JWKS fetch, no key rotation handling and no
signature verification. That is sound for the authorization-code flow used here (the token response
came from a direct, authenticated, TLS call to the discovered token endpoint, not through the
browser), and it is the smaller thing to get right. An issuer whose userinfo endpoint returns less
than its ID token does is the case this does not serve; that is a reason to add ID-token validation
later, behind this same seam, not a reason to hand-roll half of it now.

See ADR 0050.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx
from rb2.db import Database

from .backends import OAuth2AuthenticationBackend
from .config import DEFAULT_OIDC_SCOPES
from .providers import OAuth2Provider, SignOutReturnParam, TokenAuth, claim_is_true
from .registry import ProviderKind, RedirectOutcome, SignInCompleted, SignInFailed, SignInUnavailableError
from .session_store import PENDING_PREFIX, AuthSessionStore
from .types import User

logger = logging.getLogger(__name__)

#: The path every OIDC issuer serves its metadata from (OpenID Connect Discovery 1.0 §4).
DISCOVERY_PATH = "/.well-known/openid-configuration"

#: What a provider name may be. Lower-case, and **no underscore**: a directory id is
#: ``f"{provider}_{sub}"``, so a name containing ``_`` could spell another provider's id — a
#: provider called ``corp_sso`` with subject ``x`` and one called ``corp`` with subject ``sso_x``
#: would mint the same row. It is also the ``{provider}`` path segment and must survive the
#: launcher's ``[A-Za-z0-9_.-]`` relay filter.
_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9-]*$")

#: Hosts an ``http://`` issuer is tolerated on. Everywhere else it is refused: discovery is the
#: statement of which URLs this server will send a browser and a client secret to, and over plain
#: HTTP that statement is whatever the network says it is.
_INSECURE_OK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})

#: Imported rather than repeated, so the explicit-construction default and the environment
#: default cannot drift apart.
_DEFAULT_SCOPES = DEFAULT_OIDC_SCOPES

#: Names that are not a provider's to take, because ``f"{name}_"`` would spell an id prefix the
#: directory already means something by. ``pending_<32 hex>`` is an unclaimed grant (ADR 0048), so a
#: provider called ``pending`` whose issuer lets a signer influence ``sub`` could mint a row *on top
#: of* a grant — collecting its roles without the verified-address adoption that is the whole
#: check. Barred at construction for the same reason ``_`` is: an id space with two owners.
_RESERVED_NAMES = frozenset({PENDING_PREFIX.rstrip("_")})


class OidcConfigurationError(ValueError):
    """A provider configured in a way that could not work — raised at construction, never per request."""


class OidcDiscoveryError(SignInUnavailableError):
    """The issuer's metadata could not be fetched, or did not say what it must say.

    A :class:`~rb2.auth.registry.SignInUnavailableError`, so the router answers 502 without
    knowing this provider exists: the caller did nothing wrong and a later attempt may succeed.
    """


@dataclass(frozen=True, slots=True)
class OidcEndpoints:
    """What the issuer published: the three URLs a code flow needs, and the facts about *how* to
    use them that issuers disagree on."""

    authorize_url: str
    token_url: str
    user_info_url: str
    #: How the token endpoint wants this client authenticated, from
    #: ``token_endpoint_auth_methods_supported``. Basic when the issuer offers it — OIDC Discovery
    #: §3 makes it the meaning of an absent list, and OAuth 2.0 §2.3.1 the method a server MUST
    #: support, so it is the safe reading of both silence and "either".
    token_auth: TokenAuth = "basic"
    #: ``end_session_endpoint`` when the issuer publishes one, else ``None``. An issuer without it
    #: needs :envvar:`OIDC_SIGN_OUT_URL` or has no upstream sign-out at all.
    end_session_url: str | None = None
    #: ``code_challenge_methods_supported`` from the document. Empty means the issuer did not say —
    #: which is not the same as "cannot", so see :meth:`OidcSignInProvider.uses_pkce`.
    pkce_methods: tuple[str, ...] = ()


def _is_https(url: str) -> bool:
    return urlparse(url).scheme == "https"


def _insecure_allowed(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == "http" and (parsed.hostname or "") in _INSECURE_OK_HOSTS


def oidc_user_factory(name: str) -> Callable[[dict[str, Any]], User]:
    """A ``user_factory`` for standard OIDC claims, namespaced under provider ``name``.

    ``sub`` is the only claim OIDC guarantees, and it is the one the directory keys on — so its
    absence is an error rather than a fallback to email, which would key the row on something the
    user can change. ``email_verified`` is carried through under the ``verified_email`` name the
    rest of this package already reads (Google's userinfo spells it that way), so tenant derivation
    and the pending-grant adoption rule (ADR 0048) work here without a second spelling to check.
    """

    def factory(claims: dict[str, Any]) -> User:
        subject = claims.get("sub")
        if not subject:
            raise ValueError(f"{name} userinfo missing required claim 'sub': {sorted(claims)}")
        email = claims.get("email")
        return User(
            user_id=f"{name}_{subject}",
            username=str(email).split("@")[0] if email else str(subject),
            email=str(email) if email else None,
            full_name=str(claims["name"]) if claims.get("name") else None,
            groups=[],
            metadata={
                "provider": name,
                "picture": claims.get("picture"),
                # Absent means unverified: a claim the issuer did not make is not one to assume —
                # and `claim_is_true`, not `bool()`, because `bool("false")` is `True` and an
                # issuer that spells this claim as a string would otherwise adopt grants it must
                # not (see `claim_is_true`).
                "verified_email": claim_is_true(claims.get("email_verified")),
            },
        )

    return factory


def issuer_tenant_key(name: str) -> Callable[[User], str]:
    """Everyone who signs in through this issuer is one tenant, named after the provider.

    Google keys on ``hd`` because Google publishes an org claim. OIDC guarantees no such claim, so
    the choice is between a rule built on the address's domain and one built on the issuer itself.
    The issuer wins on both counts that matter.

    *Safety.* A verified-domain rule puts every ``@gmail.com`` signer into one shared ``gmail.com``
    tenant — and an issuer that lets anyone register then lets anyone into it, because verifying a
    public-domain address proves only that you hold that address. The domain is a thing the signer
    picks; the issuer is not.

    *Accuracy.* A deployment configures one issuer because it is *theirs* — a user pool, a Keycloak
    realm, an Entra tenant — and its membership is the organisation whatever domains its members'
    addresses happen to be in. A domain rule excludes the contractor and admits the stranger.

    An issuer that genuinely serves several organisations wants something else, and passes
    ``tenant_from``; that is a deliberate per-deployment answer rather than a default to fall into
    (ADR 0051).
    """

    def tenant_key(user: User) -> str:
        return name

    return tenant_key


class OidcSignInProvider:
    """An OpenID Connect issuer as a :class:`~rb2.auth.registry.RedirectProvider`.

    Delegates the code exchange, the userinfo call, the tenant key and the session write to
    :class:`~rb2.auth.backends.OAuth2AuthenticationBackend` — the same backend the Google flow
    uses, over an :class:`~rb2.auth.providers.OAuth2Provider` built from the discovered endpoints.
    A second implementation of "redeem a code, write a session" is a second place for those to
    diverge, and the only thing genuinely new here is *where the endpoints come from*.
    """

    def __init__(
        self,
        *,
        name: str,
        issuer: str,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        display_name: str | None = None,
        scopes: tuple[str, ...] = _DEFAULT_SCOPES,
        session_expiry_hours: int = 24,
        timeout_s: float = 10.0,
        tenant_from: Callable[[User], str] | None = None,
        sign_out_url: str | None = None,
        sign_out_return_param: SignOutReturnParam = "post_logout_redirect_uri",
    ) -> None:
        if not _NAME_PATTERN.match(name):
            raise OidcConfigurationError(
                f"Invalid OIDC provider name {name!r}: expected lower-case letters, digits and "
                "hyphens, starting with a letter, and no underscore (it namespaces directory ids)."
            )
        if name in _RESERVED_NAMES:
            raise OidcConfigurationError(
                f"Invalid OIDC provider name {name!r}: it is reserved — ids beginning {name}_ are "
                "pre-created directory grants, and a provider minting one would claim a grant "
                "without ever proving the address."
            )
        if not issuer:
            raise OidcConfigurationError(f"OIDC provider {name!r} needs an issuer URL")
        if not _is_https(issuer) and not _insecure_allowed(issuer):
            raise OidcConfigurationError(
                f"OIDC issuer for {name!r} must be https (got {issuer!r}); http is accepted only on "
                f"{', '.join(sorted(_INSECURE_OK_HOSTS))} for local development."
            )
        if not client_id or not client_secret:
            raise OidcConfigurationError(f"OIDC provider {name!r} needs a client id and secret")
        self._name = name
        self._display_name = display_name or name.replace("-", " ").title()
        self._issuer = issuer.rstrip("/")
        self._client_id = client_id
        self._client_secret = client_secret
        self._redirect_uri = redirect_uri
        self._scopes = tuple(scopes)
        self._session_expiry_hours = session_expiry_hours
        self._timeout_s = timeout_s
        # Defaulted here rather than in the signature because it needs `name`, valid only after the
        # checks above.
        self._tenant_from = tenant_from or issuer_tenant_key(name)
        if sign_out_url and not (_is_https(sign_out_url) or _insecure_allowed(sign_out_url)):
            raise OidcConfigurationError(
                f"Sign-out URL for {name!r} must be https (got {sign_out_url!r}); it is a URL a browser is sent to."
            )
        self._sign_out_url = sign_out_url.rstrip("/") if sign_out_url else None
        self._sign_out_param: SignOutReturnParam = sign_out_return_param
        self._endpoints: OidcEndpoints | None = None
        # One in-flight discovery per process: without it, a burst of sign-ins after a restart is a
        # burst of identical requests at the issuer, and every one of them a chance to be throttled.
        self._discovery_lock = asyncio.Lock()

    @property
    def name(self) -> str:
        return self._name

    @property
    def display_name(self) -> str:
        return self._display_name

    @property
    def kind(self) -> ProviderKind:
        return "redirect"

    @property
    def issuer(self) -> str:
        return self._issuer

    @property
    def redirect_uri(self) -> str:
        """Where the issuer sends the browser back — ``…/api/auth/callback/{name}``, the route that
        exists. Public so a deployment can print what to register at the issuer."""
        return self._redirect_uri

    @property
    def discovery_url(self) -> str:
        return f"{self._issuer}{DISCOVERY_PATH}"

    async def endpoints(self) -> OidcEndpoints:
        """The issuer's endpoints, fetched once and cached for the process.

        Re-checked under the lock after acquiring it, so the second of two racing sign-ins uses the
        first one's result instead of fetching again.
        """
        if self._endpoints is not None:
            return self._endpoints
        async with self._discovery_lock:
            if self._endpoints is None:
                self._endpoints = await self._discover()
            return self._endpoints

    async def _discover(self) -> OidcEndpoints:
        try:
            async with httpx.AsyncClient(timeout=self._timeout_s) as client:
                response = await client.get(self.discovery_url, headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            raise OidcDiscoveryError(f"Could not reach the {self._name} issuer: {exc}") from exc
        if response.status_code != httpx.codes.OK:
            raise OidcDiscoveryError(
                f"{self._name} discovery returned HTTP {response.status_code} for {self.discovery_url}"
            )
        try:
            document = response.json()
        except ValueError as exc:
            raise OidcDiscoveryError(f"{self._name} discovery did not return JSON") from exc
        if not isinstance(document, dict):
            raise OidcDiscoveryError(f"{self._name} discovery did not return a JSON object")

        # The document's own issuer must be the one we asked about. This is what makes the three
        # URLs below trustworthy: without it, anything that can answer at the well-known path can
        # nominate the endpoint a browser and a client secret are sent to.
        declared = document.get("issuer")
        if not declared or str(declared).rstrip("/") != self._issuer:
            raise OidcDiscoveryError(
                f"{self._name} discovery issuer mismatch: document says {declared!r}, configured {self._issuer!r}"
            )

        endpoints = {}
        for claim, field in (
            ("authorization_endpoint", "authorize_url"),
            ("token_endpoint", "token_url"),
            ("userinfo_endpoint", "user_info_url"),
        ):
            url = document.get(claim)
            if not url or not isinstance(url, str):
                raise OidcDiscoveryError(f"{self._name} discovery is missing {claim!r}")
            if not _is_https(url) and not _insecure_allowed(url):
                raise OidcDiscoveryError(f"{self._name} {claim} is not https: {url!r}")
            endpoints[field] = url
        methods = document.get("code_challenge_methods_supported")
        pkce = tuple(str(m) for m in methods) if isinstance(methods, list) else ()

        # Optional, and OIDC Discovery §3 makes `client_secret_basic` its default — so an issuer
        # that says nothing gets Basic, which is also the method OAuth 2.0 §2.3.1 makes mandatory
        # to support. Only an issuer that rules Basic out gets the secret in the form.
        auth_methods = document.get("token_endpoint_auth_methods_supported")
        offered = {m for m in auth_methods if isinstance(m, str)} if isinstance(auth_methods, list) else set()
        token_auth: TokenAuth = "body" if offered and "client_secret_basic" not in offered else "basic"

        # Optional, and its absence is not an error: an issuer with no `end_session_endpoint` has no
        # upstream sign-out to discover. Held to the same https check as the rest — a browser is
        # sent to this URL.
        declared_end_session = document.get("end_session_endpoint")
        end_session_url = None
        if isinstance(declared_end_session, str) and declared_end_session:
            if _is_https(declared_end_session) or _insecure_allowed(declared_end_session):
                end_session_url = declared_end_session
            else:
                logger.warning(
                    "%s end_session_endpoint is not https (%r) — upstream sign-out is disabled for it",
                    self._name,
                    declared_end_session,
                )

        logger.info(
            "Discovered OIDC endpoints for provider '%s' at %s (pkce: %s, token auth: %s, upstream sign-out: %s)",
            self._name,
            self._issuer,
            ", ".join(pkce) or "not advertised",
            token_auth,
            "yes" if (end_session_url or self._sign_out_url) else "no",
        )
        return OidcEndpoints(**endpoints, pkce_methods=pkce, token_auth=token_auth, end_session_url=end_session_url)

    def _oauth2_provider(self, endpoints: OidcEndpoints) -> OAuth2Provider:
        return OAuth2Provider(
            name=self._name,
            display_name=self._display_name,
            authorize_url=endpoints.authorize_url,
            token_url=endpoints.token_url,
            user_info_url=endpoints.user_info_url,
            scopes=list(self._scopes),
            user_factory=oidc_user_factory(self._name),
            # No `access_type`: that one is Google's, and a parameter an issuer does not know is a
            # parameter it is entitled to reject.
            authorize_params={"prompt": "select_account"},
            token_auth=endpoints.token_auth,
            tenant_from=self._tenant_from,
            # An explicitly configured URL wins over the discovered one: it is the escape hatch for
            # an issuer that publishes none, and an operator who set it meant it.
            end_session_url=self._sign_out_url or endpoints.end_session_url,
            end_session_return_param=self._sign_out_param,
        )

    async def _backend(self, db: Database) -> OAuth2AuthenticationBackend:
        return OAuth2AuthenticationBackend(
            session_store=AuthSessionStore(db),
            provider=self._oauth2_provider(await self.endpoints()),
            client_id=self._client_id,
            client_secret=self._client_secret,
            redirect_uri=self._redirect_uri,
            session_expiry_hours=self._session_expiry_hours,
        )

    @staticmethod
    def uses_pkce(endpoints: OidcEndpoints) -> bool:
        """Whether to send a PKCE challenge to this issuer.

        Yes when it advertises ``S256``. Also yes when it advertises nothing at all: an
        authorization server must ignore parameters it does not recognize (RFC 6749 §3.1), so the
        cost of offering PKCE to an issuer that has not published its support is nil, and the cost
        of withholding it from one that does support it is a weaker flow for no reason.

        No when it advertises methods that do not include ``S256`` — that is an issuer saying
        `plain` only, and `plain` puts the verifier in the URL, which is the attack PKCE exists to
        stop. Better no PKCE than the illusion of it.
        """
        return not endpoints.pkce_methods or "S256" in endpoints.pkce_methods

    async def start(self, db: Database, *, state: str, code_challenge: str | None = None) -> str:
        endpoints = await self.endpoints()
        challenge = code_challenge if self.uses_pkce(endpoints) else None
        return (await self._backend(db)).authorize_url_for(state, challenge)

    async def sign_out_url(self, *, return_to: str) -> str | None:
        """This issuer's sign-out URL, or ``None`` — including when discovery cannot answer.

        Swallowing :class:`OidcDiscoveryError` is deliberate, and this is the one place in this
        module that does it: every other caller wants the 502, but a logout must end the local
        session whatever the issuer is doing. An explicitly configured URL needs no discovery at
        all, so a deployment that cares can make sign-out independent of the issuer being up.
        """
        try:
            endpoints = await self.endpoints()
        except OidcDiscoveryError:
            if not self._sign_out_url:
                logger.warning(
                    "Could not reach the %s issuer to build a sign-out URL; ending the local session only",
                    self._name,
                )
                return None
            endpoints = OidcEndpoints("", "", "")
        return self._oauth2_provider(endpoints).sign_out_url(client_id=self._client_id, return_to=return_to)

    async def complete(self, db: Database, *, code: str, code_verifier: str | None = None) -> RedirectOutcome:
        backend = await self._backend(db)
        endpoints = await self.endpoints()
        # Presented only if the authorization request actually carried the challenge, or the issuer
        # is handed a verifier for a flow that had none.
        verifier = code_verifier if self.uses_pkce(endpoints) else None
        access_token = await backend.exchange_code_for_token(code, verifier)
        if not access_token:
            return SignInFailed("exchange", "Failed to exchange authorization code")
        response = await backend.authenticate_with_token(access_token)
        if not response.success or response.user is None or not response.session_id:
            return SignInFailed("identity", response.error_message or "Authentication failed")
        return SignInCompleted(user=response.user, session_id=response.session_id)
