"""Config for the auth capability: the Google OAuth2, embed-token and role settings, and nothing else.

Everything general — ``load_env``, ``base_url``, ``cookie_path``, ``cookies_secure``,
``allowed_origins``, ``validate_return_to``, the tenancy defaults — used to be duplicated here,
by hand, because this package could not import ``ragbits`` without creating a cycle. Auth is a serve
extension now (ADR 0039) and the dependency points one way, so those live in
:mod:`rb2.config` and are re-exported below for the routes that read them.

What is left is genuinely auth's own: which Google client this server is, the secret that signs
embed tokens, and the project-local roles an operator may hand out.
"""

from __future__ import annotations

import logging
import os

from rb2.config import (
    allowed_origins,
    base_url,
    base_url_is_insecure,
    configured,
    cookie_path,
    cookies_secure,
    default_tenant,
    default_user,
    load_env,
    validate_return_to,
)
from rb2.core.config import hourly_cap
from rb2.core.identity import no_auth_enabled

from .id_token import DEFAULT_CLOCK_SKEW_S, DEFAULT_JWKS_MIN_REFETCH_S, DEFAULT_JWKS_TTL_S

logger = logging.getLogger(__name__)

__all__ = [
    "ADMIN_ROLE",
    "allowed_origins",
    "base_url",
    "base_url_is_insecure",
    "cookie_path",
    "cookies_secure",
    "configured",
    "declared_roles",
    "default_tenant",
    "default_user",
    "embed_signing_secret",
    "ggg_token",
    "ggg_url",
    "google_client_id",
    "google_client_secret",
    "load_env",
    "no_auth_enabled",
    "oidc_client_id",
    "oidc_client_secret",
    "oidc_display_name",
    "oidc_issuer",
    "oidc_name",
    "oidc_scopes",
    "oidc_sign_out_return_param",
    "oidc_sign_out_url",
    "password_auth_enabled",
    "sign_in_starts_per_hour",
    "validate_return_to",
]

#: Turns the local username/password provider on. Opt-in, and never inferred: unlike Google's, this
#: provider needs no configuration to *work*, so "is it configured?" cannot stand in for "is it
#: wanted?". A deployment that gains a local login it never asked for gains an attack surface it is
#: not watching, so the answer has to be something an operator wrote down.
PASSWORD_AUTH_ENV = "LOCAL_PASSWORD_AUTH"


#: The one role this package defines itself. It is always in the vocabulary, so a project that
#: declares nothing keeps exactly the behaviour it had before roles were declarable at all.
ADMIN_ROLE = "admin"


def declared_roles() -> tuple[str, ...]:
    """The project-local roles an operator may assign, from ``AUTH_ROLES`` (comma-separated).

    Roles reach a project's agents as ``UserContext.groups`` and confer no console privilege; what
    each one *means* is the project's own business. Declaring them is what lets the console offer a
    checkbox per role instead of a free-text field, and what lets the admin routes reject a
    misspelled role at the boundary rather than storing it.

    :data:`ADMIN_ROLE` is always included and always first. Blank entries are dropped, so
    ``AUTH_ROLES="reviewer,,analyst "`` is two roles.
    """
    load_env()
    declared = (os.getenv("AUTH_ROLES") or "").split(",")
    seen = {ADMIN_ROLE}
    roles = [ADMIN_ROLE]
    for role in declared:
        role = role.strip()
        if role and role not in seen:
            seen.add(role)
            roles.append(role)
    return tuple(roles)


#: Redirect sign-ins one source address may start per hour. Each one mints a state and a PKCE
#: verifier and writes a row that is swept hourly, from a route with no caller to name — so this is
#: the cap that keeps an unauthenticated stranger from growing a table. Unlike
#: ``throttle.ADDRESS_LIMIT`` it counts *every* start, successful ones included — and behind the
#: launcher's proxy every request shares one source address (see ``_client_address``), so there
#: this window is a ceiling on the whole deployment, not on one caller. Sized for that shape: high
#: enough that a building signing in through one origin never queues behind it, low enough that a
#: loop writing rows all hour stays something the sweep shrugs off.
DEFAULT_SIGN_IN_STARTS_PER_HOUR = 600


def sign_in_starts_per_hour() -> int:
    """Redirect sign-ins one address may start per hour (``RAGBITS_SIGN_IN_STARTS_PER_HOUR``,
    0 disables)."""
    return hourly_cap("RAGBITS_SIGN_IN_STARTS_PER_HOUR", DEFAULT_SIGN_IN_STARTS_PER_HOUR)


def embed_signing_secret() -> str | None:
    """Shared secret guarding ``POST /api/auth/embed-token`` and verifying bearer embed tokens."""
    load_env()
    return configured(os.getenv("EMBED_SIGNING_SECRET"))


def password_auth_enabled() -> bool:
    """Whether the operator asked for the local username/password provider (:data:`PASSWORD_AUTH_ENV`)."""
    load_env()
    return os.getenv(PASSWORD_AUTH_ENV, "").lower() in ("1", "true", "yes")


def google_client_id() -> str | None:
    load_env()
    return configured(os.getenv("GOOGLE_CLIENT_ID"))


def google_client_secret() -> str | None:
    load_env()
    return configured(os.getenv("GOOGLE_CLIENT_SECRET"))


#: The provider name a generic OIDC issuer takes when the operator does not choose one. It is the
#: ``{provider}`` path segment, so changing it changes the callback URL registered at the issuer —
#: which is why it is a named default rather than something derived from the issuer host.
DEFAULT_OIDC_NAME = "oidc"

#: The scopes an OIDC provider asks for when the operator names none. Every conformant issuer
#: serves all three, and they are exactly what the directory row needs: a subject, an address to
#: match a grant against, and a display name.
DEFAULT_OIDC_SCOPES = ("openid", "email", "profile")


def oidc_issuer() -> str | None:
    """The issuer URL of a generic OIDC provider (``OIDC_ISSUER``), or ``None`` for no such provider.

    The one setting that decides whether this deployment serves an OIDC provider at all — the
    endpoints come from the issuer's own discovery document, not from the environment, so there is
    nothing else to spell wrong.
    """
    load_env()
    return configured(os.getenv("OIDC_ISSUER"))


def oidc_client_id() -> str | None:
    load_env()
    return configured(os.getenv("OIDC_CLIENT_ID"))


def oidc_client_secret() -> str | None:
    load_env()
    return configured(os.getenv("OIDC_CLIENT_SECRET"))


def oidc_name() -> str:
    """``OIDC_NAME``, the wire name for this issuer (default :data:`DEFAULT_OIDC_NAME`).

    Worth setting when the sign-in button should say who the issuer is *in the URL* too, and
    required when a deployment ever wants a second one — the registry refuses two providers under
    one name.
    """
    load_env()
    return configured(os.getenv("OIDC_NAME")) or DEFAULT_OIDC_NAME


def oidc_display_name() -> str | None:
    """``OIDC_DISPLAY_NAME`` — what the sign-in button says. Defaults from the name."""
    load_env()
    return configured(os.getenv("OIDC_DISPLAY_NAME"))


def oidc_sign_out_url() -> str | None:
    """``OIDC_SIGN_OUT_URL`` — where to end the issuer's own session, for an issuer that publishes no
    ``end_session_endpoint`` for discovery to find, or to override the one it does publish.

    Usually unset, and usually should be: a conformant issuer publishes the endpoint and it is
    discovered with everything else.
    """
    load_env()
    return configured(os.getenv("OIDC_SIGN_OUT_URL"))


def oidc_sign_out_return_param() -> str:
    """``OIDC_SIGN_OUT_PARAM`` — what that endpoint calls the URL to come back to.

    ``post_logout_redirect_uri`` (the default) is RP-Initiated Logout 1.0 §2; ``logout_uri`` is the
    older spelling AWS Cognito also accepts. An unrecognised value falls back to the spec's with a
    warning rather than being passed through: the set of names an endpoint accepts is fixed, and a
    typo sent verbatim produces a sign-out that silently never comes back.
    """
    load_env()
    declared = configured(os.getenv("OIDC_SIGN_OUT_PARAM"))
    if declared is None:
        return "post_logout_redirect_uri"
    if declared not in ("post_logout_redirect_uri", "logout_uri"):
        logger.warning(
            "OIDC_SIGN_OUT_PARAM=%r is not a name any sign-out endpoint takes; using "
            "post_logout_redirect_uri. Valid: post_logout_redirect_uri, logout_uri.",
            declared,
        )
        return "post_logout_redirect_uri"
    return declared


def oidc_audience() -> str | None:
    """``OIDC_AUDIENCE`` — what this deployment's ID tokens name as their ``aud`` (ADR 0072).

    Usually unset, and usually should be: ``aud`` is the client id for the overwhelming majority of
    issuers, which is what an unset value resolves to. Worth setting when an issuer is configured to
    mint tokens for a named *resource* instead, in which case ``aud`` is that name and the client id
    appears only in ``azp``.
    """
    load_env()
    return configured(os.getenv("OIDC_AUDIENCE"))


def oidc_clock_skew_s() -> float:
    """``OIDC_CLOCK_SKEW_S`` — tolerance on an ID token's ``exp``/``nbf``/``iat``, in seconds.

    A minute by default, which is the conventional relying-party allowance. The variable exists for
    the host whose clock has genuinely drifted further: the symptom is a sign-in refused with an
    ``exp``/``iat`` message, and widening the default for everyone would be the wrong fix.
    """
    return _positive_seconds("OIDC_CLOCK_SKEW_S", DEFAULT_CLOCK_SKEW_S)


def oidc_jwks_ttl_s() -> float:
    """``OIDC_JWKS_TTL_S`` — how long the issuer's published keys are held before a refetch."""
    return _positive_seconds("OIDC_JWKS_TTL_S", DEFAULT_JWKS_TTL_S)


def oidc_jwks_min_refetch_s() -> float:
    """``OIDC_JWKS_MIN_REFETCH_S`` — the floor under outbound key-set requests.

    Lower it and an unknown ``kid`` — three attacker-chosen bytes in a token anyone can mint —
    becomes a proportionally sharper amplifier pointed at the issuer. Raise it and an *unplanned*
    key rotation takes that much longer to be picked up. The default trades a minute of refused
    sign-ins after an emergency rotation for a bounded request rate, which is the right way round.
    """
    return _positive_seconds("OIDC_JWKS_MIN_REFETCH_S", DEFAULT_JWKS_MIN_REFETCH_S)


def _positive_seconds(name: str, default: float) -> float:
    """A positive number of seconds from ``name``, or ``default`` with a warning.

    Unparseable and non-positive are both treated as unset rather than as an error: none of these
    three is worth refusing to boot over, and silently reading ``OIDC_CLOCK_SKEW_S="60s"`` as zero
    would turn a typo into every sign-in failing on clock skew.
    """
    load_env()
    declared = configured(os.getenv(name))
    if declared is None:
        return default
    try:
        seconds = float(declared)
    except ValueError:
        logger.warning("%s=%r is not a number; using the default of %.0fs", name, declared, default)
        return default
    if seconds <= 0:
        logger.warning("%s=%r is not positive; using the default of %.0fs", name, declared, default)
        return default
    return seconds


def oidc_scopes() -> tuple[str, ...]:
    """``OIDC_SCOPES`` (comma-separated), defaulting to the three every OIDC issuer serves.

    ``openid`` is always included and always first: without it the request is not an OIDC request
    at all, and an issuer that receives one without it is entitled to treat it as plain OAuth2.

    *Unset* is what selects the default — not "resolved to nothing more than ``openid``".
    ``OIDC_SCOPES=openid`` is an operator asking for the minimum, and answering it with
    ``openid,email,profile`` would request consent for data they deliberately did not ask for.
    """
    load_env()
    declared = os.getenv("OIDC_SCOPES")
    if declared is None or not declared.strip():
        return DEFAULT_OIDC_SCOPES
    scopes = ["openid"]
    scopes.extend(scope for scope in (s.strip() for s in declared.split(",")) if scope and scope not in scopes)
    return tuple(scopes)


def ggg_url() -> str | None:
    """Google Groups resolution service base URL (optional — group membership stays empty without it)."""
    load_env()
    return os.getenv("GGG_URL") or None


def ggg_token() -> str | None:
    load_env()
    return os.getenv("GGG_TOKEN") or None
