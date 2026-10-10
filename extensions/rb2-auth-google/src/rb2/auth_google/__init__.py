"""Google sign-in for ``rb2-auth`` (ADR 0157).

Installing this distribution offers Google wherever ``GOOGLE_CLIENT_ID``/``GOOGLE_CLIENT_SECRET``
are set and the app states no provider list of its own; ``GGG_URL``/``GGG_TOKEN`` add group
membership from the Google Groups service. An app that states its list uses the pieces directly::

    OAuth2SignInProvider(
        AuthConfig(provider=GoogleOAuth2Provider, client_id=..., client_secret=..., redirect_uri=...),
        user_factory=acme_user,
    )
"""

from __future__ import annotations

from rb2.auth import AuthConfig, OAuth2SignInProvider
from rb2.auth.config import (
    base_url,
    declared_roles,
    oidc_clock_skew_s,
    oidc_jwks_min_refetch_s,
    oidc_jwks_ttl_s,
)

from .config import ggg_token, ggg_url, google_client_id, google_client_secret
from .groups import GoogleGroupsResolver, fetch_google_groups, google_groups
from .provider import GoogleOAuth2Provider, derive_tenant_key, google_id_token_factory


def auth_config_from_env() -> AuthConfig | None:
    """An :class:`~rb2.auth.AuthConfig` for Google from the environment, or ``None`` when no
    Google client is configured."""
    client_id, client_secret = google_client_id(), google_client_secret()
    if not client_id or not client_secret:
        return None
    groups_url = ggg_url()
    return AuthConfig(
        provider=GoogleOAuth2Provider,
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=f"{base_url().rstrip('/')}/api/auth/callback/google",
        groups_for=google_groups(groups_url, ggg_token()) if groups_url else None,
        roles=declared_roles(),
    )


def provider_from_env() -> OAuth2SignInProvider | None:
    """The ``rb2.auth.providers`` entry point: Google, when the environment configures it.

    The three tuning settings are the relying party's, not the issuer's, so the variables that tune
    the generic OIDC provider tune Google too (ADR 0072). ``OIDC_AUDIENCE`` is not among them:
    Google's ``aud`` is always the client id.
    """
    config = auth_config_from_env()
    if config is None:
        return None
    return OAuth2SignInProvider(
        config,
        clock_skew_s=oidc_clock_skew_s(),
        jwks_ttl_s=oidc_jwks_ttl_s(),
        jwks_min_refetch_s=oidc_jwks_min_refetch_s(),
    )


__all__ = [
    "GoogleGroupsResolver",
    "GoogleOAuth2Provider",
    "auth_config_from_env",
    "derive_tenant_key",
    "fetch_google_groups",
    "ggg_token",
    "ggg_url",
    "google_client_id",
    "google_client_secret",
    "google_groups",
    "google_id_token_factory",
    "provider_from_env",
]
