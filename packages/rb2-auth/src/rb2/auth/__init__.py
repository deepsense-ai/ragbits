"""Auth capability for ragbits apps: Google OAuth2/SSO for the full app, an HMAC embed-token
handoff for the embedded widget, both resolving to the same ``Principal`` via ``get_principal``.
Sessions/users/OAuth states live in the embedded rb2-db file under the ``auth`` module
namespace — pass :data:`AUTH_SCHEMA` to ``rb2.db.apply_schemas`` at boot. Adapted from the
``feature/google-sso`` exploration branch — see ``backends.py`` and ``session_store.py`` for
what changed and why.
"""

from __future__ import annotations

from .backends import AuthConfig, OAuth2AuthenticationBackend, derive_tenant_key
from .dependency import get_principal
from .embed_tokens import mint_embed_token, verify_embed_token
from .google_groups import GoogleGroupsResolver, fetch_google_groups
from .providers import GoogleOAuth2Provider
from .router import router
from .session_store import AuthSessionStore
from .tables import AUTH_SCHEMA
from .types import (  # noqa: F401 — Principal is re-exported for the dependency's callers
    AuthenticationResponse,
    DirectoryUser,
    Principal,
    Session,
    SessionStore,
    User,
)

__all__ = [
    "AUTH_SCHEMA",
    "AuthConfig",
    "AuthSessionStore",
    "AuthenticationResponse",
    "DirectoryUser",
    "GoogleGroupsResolver",
    "GoogleOAuth2Provider",
    "OAuth2AuthenticationBackend",
    "Principal",
    "Session",
    "SessionStore",
    "User",
    "derive_tenant_key",
    "fetch_google_groups",
    "get_principal",
    "mint_embed_token",
    "router",
    "verify_embed_token",
]
