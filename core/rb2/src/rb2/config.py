"""Process-wide configuration every layer shares: env loading, tenancy defaults, and this
server's own origin.

Before the identity seam (ADR 0039) each of ``rb2.history.config``, ``rb2.serve.config``
and ``rb2.auth.config`` carried its own hand-maintained copy of ``load_env``/``default_tenant``/
``allowed_origins``/``base_url``, with comments explaining the duplication as cycle-avoidance:
``rb2.auth`` could not import ``ragbits``, because ``ragbits`` depended on ``rb2.auth``. Auth is a
serve extension now and the dependency points one way, so the copies collapse here.

Nothing in this module is auth-specific. It answers three questions that are properties of the
*deployment*, not of any one feature: what the environment says, which tenant an unscoped read
belongs to, and what URL a browser reaches this server at.
"""

from __future__ import annotations

import logging
import os
from ipaddress import ip_address
from urllib.parse import urlparse

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

_ENV_LOADED = False


def load_env() -> None:
    """Load the repo-root ``.env`` once so API keys etc. are visible via ``os.getenv``.

    With no explicit path, ``load_dotenv`` searches upward from this file's directory, so this
    keeps working regardless of how deep the package lives inside the workspace. Existing
    environment variables win (``override=False``): shell-exported API keys are not clobbered.
    """
    global _ENV_LOADED
    if _ENV_LOADED:
        return
    load_dotenv(override=False)
    _ENV_LOADED = True


# --- tenancy --------------------------------------------------------------------------------


# tenant_id is carried in every row because the target system is multi-tenant.
def default_tenant() -> str:
    """The tenant a request belongs to when no identity supplied one (``RAGBITS_TENANT_ID``)."""
    load_env()
    return os.getenv("RAGBITS_TENANT_ID", "demo-tenant")


def default_user() -> str:
    """The ``user_id`` of the no-auth dev principal (``RAGBITS_USER_ID``) — mirrors
    :func:`default_tenant` so local dev and tests can simulate two users sharing a tenant."""
    load_env()
    return os.getenv("RAGBITS_USER_ID", "dev")


# --- "is this actually configured?" -----------------------------------------------------------

_PLACEHOLDER = "CHANGE_ME"


def configured(value: str | None) -> str | None:
    """Treat an unset env var and the literal ``.env.example`` placeholder the same way: as not
    configured. Without this, a fresh ``cp .env.example .env`` with no edits makes a feature
    report itself enabled and fail confusingly at the first real call instead of cleanly
    reporting "not configured"."""
    return value if value and value != _PLACEHOLDER else None


# --- this server's origin ---------------------------------------------------------------------


def base_url() -> str:
    """This server's externally-visible base URL — what OAuth2 callbacks and cookie scoping build on.

    Falls back to ``AGUI_HOST``/``AGUI_PORT`` with the same defaults ``rb2.serve.config``'s
    ``serve_host()``/``serve_port()`` use.
    """
    load_env()
    host = os.getenv("AGUI_HOST", "127.0.0.1")
    port = os.getenv("AGUI_PORT", "8100")
    return os.getenv("BASE_URL", f"http://{host}:{port}")


def cookie_path() -> str:
    """The path a session cookie is scoped to — ``base_url()``'s own path, else ``"/"``.

    A cookie with no path defaults to ``/``, which is right for a server that owns its origin and
    wrong for one served under a prefix. The launcher proxies every agent onto one origin
    (``…:8000/{agent}/``), so a ``session_id`` at ``/`` is one slot shared by all of them: signing
    into a second agent overwrites the first's cookie, and the first then reads a session id its own
    store never issued — you appear randomly signed out of an agent you never left.

    Read off ``base_url()`` so nothing new has to be configured: the launcher already tells each
    agent the URL it is served at. A standalone server's ``BASE_URL`` has no path and gets ``"/"``.
    """
    load_env()
    return urlparse(base_url()).path.rstrip("/") or "/"


def cookies_secure() -> bool:
    """Whether a session cookie should carry the ``Secure`` flag — derived from ``base_url()``'s
    scheme rather than hardcoded, since a browser silently never sends a ``Secure`` cookie back to a
    plain-HTTP origin (only literally ``localhost``/``127.0.0.1`` are a browser-side exception to
    that — a docker-compose service name, a LAN IP, or a pre-TLS-termination staging host are not)."""
    load_env()
    return base_url().startswith("https://")


# Hosts a browser treats as a Secure-cookie exception over plain HTTP; anything else on http:// is a
# real deployment that will ship a non-Secure session cookie (see base_url_is_insecure).
#
# The literal names, plus every loopback address rather than `127.0.0.1` alone: a browser's rule is
# the whole of 127.0.0.0/8 and ::1 (W3C Secure Contexts, "potentially trustworthy origin"), and a
# dev server bound to 127.0.0.2 is no more reachable from elsewhere than .1 is. Mirrored in the
# launcher's `same_origin_allowlist_for` (launcher/ragbits/src/config.rs), which asks the same
# question about the URL it hands an agent.
_LOCAL_HOSTS = {"localhost"}


def _host_is_local(host: str) -> bool:
    """Whether ``host`` is a name or address only this machine can reach."""
    if host in _LOCAL_HOSTS:
        return True
    try:
        # An IPv6 host arrives from urlparse without its brackets; a hostname raises and is not local.
        return ip_address(host).is_loopback
    except ValueError:
        return False


def base_url_is_local() -> bool:
    """True when ``base_url()``'s host is one a browser treats as local (:func:`_host_is_local`),
    whatever the scheme — i.e. a laptop, not a deployment.

    The weaker of the two questions this module asks about ``BASE_URL``.
    :func:`base_url_is_insecure` asks whether a *cookie* is safe here, so it also passes an
    ``https://`` deployment; this asks whether anyone but the developer can reach the server at
    all, which is what a defaulted allowlist turns on (see ``rb2.serve.app``'s CORS guard).
    """
    load_env()
    return _host_is_local(urlparse(base_url()).hostname or "")


def base_url_is_insecure() -> bool:
    """True when ``base_url()`` is a non-localhost ``http://`` origin — i.e. a real deployment that
    forgot to set ``BASE_URL`` (or set it to plain HTTP), so ``cookies_secure()`` is silently False
    and a session cookie ships without ``Secure``. A loopback host (a browser's Secure-cookie
    exception, :func:`_host_is_local`) and any ``https://`` origin are fine.

    Also the condition under which the no-auth escape hatch refuses to start
    (:class:`rb2.core.identity.NoAuthProvider`): a server a browser can reach over plain HTTP from
    somewhere else is not a laptop.
    """
    load_env()
    return urlparse(base_url()).scheme == "http" and not base_url_is_local()


# --- CORS / redirect allowlist ------------------------------------------------------------------


def allowed_origins() -> list[str]:
    """CORS origins allowed to send credentials (cookies) to this server.

    Comma-separated; wildcard (``*``) is rejected by browsers together with ``allow_credentials=True``,
    so this must be an explicit list once auth is live — the default covers every dev server this
    repo ships (the chat app on :5173 and the embed demo on :5175), so the demos work against a
    real server out of the box. A rejected preflight is invisible to the page (the widget simply
    never gets an answer), which is why the default errs on inclusive.

    That inclusiveness is why the default is confined to a local ``BASE_URL``: on a deployment it
    is a boot error (:func:`cors_origins_defaulted`). Set the variable to an empty string to say
    "same-origin only" — an explicit answer, and an empty allowlist.
    """
    load_env()
    raw = os.getenv("AGUI_ALLOWED_ORIGINS", "http://localhost:5173,http://localhost:5175")
    return [origin.strip() for origin in raw.split(",") if origin.strip()]


def cors_origins_defaulted() -> bool:
    """Whether the CORS allowlist is the built-in localhost dev default (``AGUI_ALLOWED_ORIGINS``
    unset) rather than an operator's answer — including the empty one.

    A deployment that leaves it unset credential-allows the dev origins, so any process holding one
    of those ports on a signed-in user's machine can make credentialed cross-origin calls to it.
    ``rb2.serve.app`` refuses the boot on that combination when ``BASE_URL`` is not local
    (ADR 0052)."""
    load_env()
    return os.getenv("AGUI_ALLOWED_ORIGINS") is None


def _own_origin() -> str:
    """This server's own origin, from :func:`base_url` — scheme and host only, no path."""
    parsed = urlparse(base_url())
    return f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ""


def validate_return_to(return_to: str | None) -> str | None:
    """Vet a client-supplied post-login redirect target before it's stored alongside an OAuth2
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
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ""
    own = _own_origin()
    if origin and ((own and origin == own) or origin in allowed_origins()):
        return return_to
    # Dropped, and said so. Silence here is a successful login that lands on `/` — the operator
    # console, under the launcher — with nothing anywhere connecting the two, which is exactly how
    # this cost an afternoon: the launcher binds `127.0.0.1` and publishes `localhost`, both reach
    # the same server, and a browser on the other spelling offers an origin this server does not
    # know itself by.
    #
    # WARNING, though a rejected target is also the correct answer to a genuinely hostile one and
    # this sits on the login path. Two reasons it is not INFO: nothing configures application
    # loggers in a served agent (uvicorn sets up its own and leaves the root at WARNING), so INFO
    # here is a diagnostic that does not exist; and in a correctly configured deployment no client
    # ever offers a cross-origin target, so this is quiet until something is actually wrong.
    logger.warning(
        "Ignoring return_to %r: origin %r is neither this server's own (%r) nor in the allowlist %r "
        "— the sign-in callback will fall back to '/'",
        return_to,
        origin or "(unparseable)",
        own,
        allowed_origins(),
    )
    return None


# --- Credential screening (ADR 0057) ----------------------------------------------------------
#: An operator disables a screen by setting its variable to one of these; unset leaves it on.
#: Off-switches rather than opt-ins: a deployment that never heard of these variables is the one
#: that most needs them.
_OFF = frozenset({"0", "false", "no", "off"})
_ON = frozenset({"1", "true", "yes", "on"})

#: Variables already warned about, so a misconfiguration is reported once rather than per call.
_WARNED: set[str] = set()


def _enabled(name: str) -> bool:
    """A credential screen's on/off switch (ADR 0057), defaulting to on.

    An unrecognised value keeps the screen **on** — the fail-safe direction — but says so at
    WARNING rather than swallowing it. Silence here would be its own small version of the failure
    this feature exists to prevent: an operator who typed ``=disabled`` and meant it would get a
    screen that is quietly still running, with nothing anywhere to tell them. It is also the rule
    the neighbouring settings already follow (``rb2.core.config``'s ``_int_env``, "so an
    operator's typo doesn't silently configure something else entirely").
    """
    load_env()
    raw = os.getenv(name, "").strip().lower()
    if not raw or raw in _ON:
        return True
    if raw in _OFF:
        return False
    if name not in _WARNED:
        # Once per variable per process. `_enabled` is read on *every tool call*, so warning each
        # time would emit thousands of identical lines a turn — burying the fail-open ERROR that
        # this feature depends on someone actually noticing.
        _WARNED.add(name)
        logger.warning(
            "ignoring unrecognised %s=%r (expected one of %s) — the screen stays on",
            name,
            raw,
            ", ".join(sorted(_ON | _OFF)),
        )
    return True


def tool_result_screen_enabled() -> bool:
    """Whether a tool result is screened for credentials before it reaches the model
    (``RAGBITS_TOOL_RESULT_SCREEN=off`` to disable). See :mod:`rb2.core.redaction`."""
    return _enabled("RAGBITS_TOOL_RESULT_SCREEN")


def event_log_redaction_enabled() -> bool:
    """Whether credentials are redacted out of the persisted AG-UI event log
    (``RAGBITS_EVENT_LOG_REDACTION=off`` to disable). Never touches agent memory — ADR 0057."""
    return _enabled("RAGBITS_EVENT_LOG_REDACTION")
