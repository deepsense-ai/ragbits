"""Config for the auth capability: env loading and the Google/embed-token settings.

``load_env``/``default_tenant`` are deliberately duplicated from ``rb2.history.config`` rather
than imported from it — this package must not depend on ``ragbits`` (that would create a cycle,
since ``ragbits`` depends on this package for auth). They read the exact same env vars with the
exact same precedence. Storage needs no config here at all: the caller hands the process-wide
:class:`rb2.db.Database` straight into ``AuthSessionStore``/``AuthConfig.backend``.
"""

from __future__ import annotations

import os
from urllib.parse import urlparse

from dotenv import load_dotenv

_ENV_LOADED = False


def load_env() -> None:
    """Load the repo-root ``.env`` once so ``GOOGLE_*`` etc. are visible via ``os.getenv``.
    Existing environment variables win (``override=False``)."""
    global _ENV_LOADED
    if _ENV_LOADED:
        return
    load_dotenv(override=False)
    _ENV_LOADED = True


def default_tenant() -> str:
    load_env()
    return os.getenv("RAGBITS_TENANT_ID", "demo-tenant")


def default_user() -> str:
    """The dev-principal's ``user_id`` under the ``RAGBITS_AUTH_DISABLED`` escape hatch — mirrors
    ``default_tenant()`` so local dev/tests can simulate two different users sharing a tenant."""
    load_env()
    return os.getenv("RAGBITS_USER_ID", "dev")


# --- auth-specific settings ------------------------------------------------------------------

_PLACEHOLDER = "CHANGE_ME"


def _configured(value: str | None) -> str | None:
    """Treat an unset env var and the literal ``.env.example`` placeholder the same way: as not
    configured. Without this, a fresh ``cp .env.example .env`` with no edits makes
    ``authentication.enabled`` report ``true`` and a real login attempt fails confusingly at
    Google instead of cleanly reporting "not configured."."""
    return value if value and value != _PLACEHOLDER else None


def auth_disabled() -> bool:
    """Explicit, loud dev escape hatch: ``get_principal`` falls back to a synthetic dev principal
    instead of 401ing when neither a bearer token nor a session cookie is present. Never the silent
    default — callers log a warning when this is on."""
    load_env()
    return os.getenv("RAGBITS_AUTH_DISABLED", "").lower() in ("1", "true", "yes")


def embed_signing_secret() -> str | None:
    """Shared secret guarding ``POST /api/auth/embed-token`` and verifying bearer embed tokens."""
    load_env()
    return _configured(os.getenv("EMBED_SIGNING_SECRET"))


def connection_encryption_key() -> bytes | None:
    """The ``Fernet`` key (``Fernet.generate_key()``-shaped) that encrypts connection grants'
    ``credential_data`` at rest (see ``connections/store.py``). ``None`` — unset, or the
    ``.env.example`` placeholder — means grants are stored in plaintext; ``ConnectionGrantStore``
    logs a loud warning once when that happens rather than refusing to run, so an existing dev setup
    that hasn't set this yet keeps working unchanged."""
    load_env()
    value = _configured(os.getenv("RAGBITS_CONNECTION_ENCRYPTION_KEY"))
    return value.encode("ascii") if value else None


def google_client_id() -> str | None:
    load_env()
    return _configured(os.getenv("GOOGLE_CLIENT_ID"))


def google_client_secret() -> str | None:
    load_env()
    return _configured(os.getenv("GOOGLE_CLIENT_SECRET"))


def base_url() -> str:
    """This server's externally-visible base URL, used to build the OAuth2 callback URL.

    Falls back to ``AGUI_HOST``/``AGUI_PORT`` with the same literal defaults
    ``rb2.core.config.serve_host()``/``serve_port()`` use — duplicated rather than imported,
    for the same no-dependency-on-``ragbits`` reason as ``load_env()`` above.
    """
    load_env()
    host = os.getenv("AGUI_HOST", "127.0.0.1")
    port = os.getenv("AGUI_PORT", "8100")
    return os.getenv("BASE_URL", f"http://{host}:{port}")


def cookie_path() -> str:
    """The path the session cookie is scoped to — ``base_url()``'s own path, else ``"/"``.

    A cookie with no path defaults to ``/``, which is right for a server that owns its origin and
    wrong for one served under a prefix. The launcher proxies every agent onto one origin
    (``…:8000/{agent}/``), so a ``session_id`` at ``/`` is one slot shared by all of them: signing
    into a second agent overwrites the first's cookie, and the first then reads a session id its own
    store never issued — you appear randomly signed out of an agent you never left.

    Read off ``base_url()`` so nothing new has to be configured: the launcher already tells each
    agent the URL it is served at. A standalone server's ``BASE_URL`` has no path and gets ``"/"``,
    exactly as before.
    """
    load_env()
    return urlparse(base_url()).path.rstrip("/") or "/"


def cookies_secure() -> bool:
    """Whether the session cookie should carry the ``Secure`` flag — derived from ``base_url()``'s
    scheme rather than hardcoded, since a browser silently never sends a ``Secure`` cookie back to a
    plain-HTTP origin (only literally ``localhost``/``127.0.0.1`` are a browser-side exception to
    that — a docker-compose service name, a LAN IP, or a pre-TLS-termination staging host are not)."""
    load_env()
    return base_url().startswith("https://")


# Hosts a browser treats as a Secure-cookie exception over plain HTTP; anything else on http:// is a
# real deployment that will ship a non-Secure session cookie (see base_url_is_insecure).
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}


def base_url_is_insecure() -> bool:
    """True when ``base_url()`` is a non-localhost ``http://`` origin — i.e. a real deployment that
    forgot to set ``BASE_URL`` (or set it to plain HTTP), so ``cookies_secure()`` is silently False
    and the session cookie ships without ``Secure``. localhost/127.0.0.1 (a browser's Secure-cookie
    exception) and any ``https://`` origin are fine."""
    load_env()
    parsed = urlparse(base_url())
    return parsed.scheme == "http" and (parsed.hostname or "") not in _LOCAL_HOSTS


def ggg_url() -> str | None:
    """Google Groups resolution service base URL (optional — group membership stays empty without it)."""
    load_env()
    return os.getenv("GGG_URL") or None


def ggg_token() -> str | None:
    load_env()
    return os.getenv("GGG_TOKEN") or None


def allowed_origins() -> list[str]:
    """CORS/redirect origin allowlist — duplicate of ``rb2.core.config.allowed_origins()``
    (same ``AGUI_ALLOWED_ORIGINS`` env var, same parsing), for the same no-dependency-on-``ragbits``
    reason as the other duplications above. Used by :func:`validate_return_to` to vet the OAuth2
    callback's redirect target."""
    load_env()
    raw = os.getenv("AGUI_ALLOWED_ORIGINS", "http://localhost:5173,http://localhost:5175")
    return [origin.strip() for origin in raw.split(",") if origin.strip()]


def _own_origin() -> str:
    """This server's own origin, from :func:`base_url` — scheme and host only, no path."""
    parsed = urlparse(base_url())
    return f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ""


def validate_return_to(return_to: str | None) -> str | None:
    """Vet a client-supplied post-login redirect target before it's stored alongside the OAuth2
    CSRF state. ``None`` in (no target requested) -> ``None`` out. A same-origin-relative path
    (``/...``, not a protocol-relative ``//...``) is always fine. An absolute URL is fine if its
    origin is this server's own, or is in :func:`allowed_origins`. Anything else -> ``None``
    (silently ignored, the callback falls back to ``/``) — this is the open-redirect guard: never
    trust a redirect target the caller supplied without checking it against an allowlist.

    **A server may always return to itself.** Sending a user back to a page on the very origin that
    just authenticated them cannot be an open redirect, so it needs no allowlist entry — and
    requiring one broke the case where the app serves its own UI. The default allowlist names the
    Vite dev origins (``:5173``/``:5175``), which is right when the frontend runs separately, but an
    app serving its own frontend — every agent behind the launcher, at ``…/{agent}/`` — had its
    ``return_to`` silently dropped and landed the user on ``/`` after a *successful* login. Under the
    launcher ``/`` is the dashboard, so a working sign-in looked like a failed one.

    Only this rule is relaxed, not :func:`allowed_origins` itself: that same list gates CORS, and
    widening it would loosen more than the redirect this needs to fix.
    """
    if not return_to:
        return None
    if return_to.startswith("/") and not return_to.startswith(("//", "/\\")):
        return return_to
    parsed = urlparse(return_to)
    if not parsed.scheme or not parsed.netloc:
        return None
    origin = f"{parsed.scheme}://{parsed.netloc}"
    own = _own_origin()
    return return_to if (own and origin == own) or origin in allowed_origins() else None


def default_auth_config():
    """Build an ``AuthConfig`` from the environment (``GOOGLE_CLIENT_ID`` / ``GOOGLE_CLIENT_SECRET``
    / ``BASE_URL``); ``None`` when Google OAuth2 isn't configured — auth-requiring endpoints then
    rely solely on ``RAGBITS_AUTH_DISABLED`` (or 401, once that's off). The one rule both the HTTP
    API (``rb2.serve``) and the web channel's ``authentication`` block resolve through, so they
    agree unless an application told only one of them."""
    from .backends import AuthConfig
    from .providers import GoogleOAuth2Provider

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
    )
