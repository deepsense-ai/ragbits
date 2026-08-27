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
from rb2.core.identity import no_auth_enabled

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
    "password_auth_enabled",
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


def ggg_url() -> str | None:
    """Google Groups resolution service base URL (optional — group membership stays empty without it)."""
    load_env()
    return os.getenv("GGG_URL") or None


def ggg_token() -> str | None:
    load_env()
    return os.getenv("GGG_TOKEN") or None
