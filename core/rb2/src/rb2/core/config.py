"""Serve-layer configuration: request limits, agent/frontend defaults, and the uvicorn bind.

The CORS allowlist (``allowed_origins``/``cors_origins_defaulted``), the ``BASE_URL`` predicates
the serve layer reads with it, and env loading come from :mod:`rb2.config` and are re-exported
here, where the serve layer has always read them from.
"""

from __future__ import annotations

import logging
import math
import os
from pathlib import Path

from rb2.config import allowed_origins as allowed_origins
from rb2.config import base_url_is_local as base_url_is_local
from rb2.config import cors_origins_defaulted as cors_origins_defaulted
from rb2.config import load_env

logger = logging.getLogger("serve")

# Hard cap on a POST /agui request body. Sized for the attachment budget it must admit:
# MAX_TOTAL_ATTACHMENT_BYTES (25 MB) rides the body as base64 (~4/3×) plus JSON framing.
DEFAULT_MAX_REQUEST_BYTES = 40 * 1024 * 1024

# How long a share addressed to an email with no account yet waits to be claimed. Bounded because an
# address that never signs in — a typo, or someone outside the Workspace — would otherwise leave a row
# and a "waiting for first sign-in" entry in the owner's panel forever. Longer than the 7 days the
# email-bound invite *links* this replaces used: a pending share is not a credential in flight, it is
# an intention waiting on someone else's first login.
DEFAULT_PENDING_SHARE_TTL_DAYS = 30

# Hourly caps (ADR 0058). Every one is sized to sit far above what a person at a keyboard does and
# far below what a loop does, so the guard is invisible until something is wrong. 0 disables.
#
# Turns: the expensive one — each is a provider call the tenant pays for. Two an hour is a real
# conversation; a hundred and twenty is nobody typing.
DEFAULT_TURNS_PER_HOUR = 120
# Inviting people and minting a conversation's link: deliberate, occasional acts. Each invite to an
# address with no account yet parks a row that lives for RAGBITS_PENDING_SHARE_TTL_DAYS.
DEFAULT_SHARE_ACTIONS_PER_HOUR = 60
# Resolving a share link is ordinary reading — every open of a shared URL is one — so its ceiling is
# an order of magnitude higher and exists only to bound the per-request lookup.
DEFAULT_SHARE_LOOKUPS_PER_HOUR = 600


def _int_env(name: str, default: int, *, minimum: int) -> int:
    """An integer env override, or ``default`` — with a WARNING when the value is malformed or below
    ``minimum``, so an operator's typo doesn't silently configure something else entirely."""
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
        if value < minimum:
            raise ValueError
        return value
    except ValueError:
        logger.warning("ignoring malformed %s=%r (need an integer >= %d); using %d", name, raw, minimum, default)
        return default


def hourly_cap(name: str, default: int) -> int:
    """How many times one caller may do something per hour, from the environment (``0`` disables).

    The one spelling every cap in the app reads (ADR 0058), so an operator turning a guard off has
    the same answer everywhere and a malformed value is loud rather than silently the default.
    ``minimum=0`` is the whole difference from a plain :func:`_int_env` call: a negative cap is a
    typo, but zero is a deliberate "no cap here".
    """
    load_env()
    return _int_env(name, default, minimum=0)


def max_request_bytes() -> int:
    """The largest POST /agui body the server will read (``RAGBITS_MAX_REQUEST_BYTES``)."""
    load_env()
    return _int_env("RAGBITS_MAX_REQUEST_BYTES", DEFAULT_MAX_REQUEST_BYTES, minimum=1)


def pending_share_ttl_days() -> int:
    """Days a pending share waits for its address to sign in (``RAGBITS_PENDING_SHARE_TTL_DAYS``)."""
    load_env()
    return _int_env("RAGBITS_PENDING_SHARE_TTL_DAYS", DEFAULT_PENDING_SHARE_TTL_DAYS, minimum=1)


def turns_per_hour() -> int:
    """Turns one user may start per hour on ``POST /agui`` (``RAGBITS_TURNS_PER_HOUR``, 0 disables).

    The route that spends provider tokens, so this is the cap that bounds a bill rather than a
    table. It counts *requests*, not tokens: spend-based accounting over the turn record's
    ``llm_calls`` rows is the more accurate shape and is deliberately deferred (ADR 0058).
    """
    return hourly_cap("RAGBITS_TURNS_PER_HOUR", DEFAULT_TURNS_PER_HOUR)


def share_actions_per_hour() -> int:
    """Invites and share-link mints one user may make per hour
    (``RAGBITS_SHARE_ACTIONS_PER_HOUR``, 0 disables)."""
    return hourly_cap("RAGBITS_SHARE_ACTIONS_PER_HOUR", DEFAULT_SHARE_ACTIONS_PER_HOUR)


def share_lookups_per_hour() -> int:
    """Share-link resolutions one user may make per hour (``RAGBITS_SHARE_LOOKUPS_PER_HOUR``,
    0 disables). Higher than the mint cap: opening shared links is ordinary reading."""
    return hourly_cap("RAGBITS_SHARE_LOOKUPS_PER_HOUR", DEFAULT_SHARE_LOOKUPS_PER_HOUR)


def default_agent() -> str:
    """Which agent adapter handles a run when the request doesn't pick one (``forwardedProps.agent``).

    ``AGUI_AGENT`` wins; otherwise the first ``init_agent`` registration; otherwise the demo default.
    """
    load_env()
    configured = os.getenv("AGUI_AGENT")
    if configured:
        return configured
    from .registration import registered_agents

    registered = registered_agents()
    if registered:
        return next(iter(registered))
    return "pydantic_ai"


def default_frontend_dir() -> Path | None:
    """A built chat UI handed down by the environment (``RAGBITS_FRONTEND_DIST``, set by the
    launcher when it starts an agent). Used only when the app never called ``set_frontend``.
    A path with no ``index.html`` is ignored with a WARNING rather than failing boot — the
    variable is injected, not written by the app author, so a stale build must not take the
    API surface down with it."""
    load_env()
    raw = os.getenv("RAGBITS_FRONTEND_DIST")
    if not raw:
        return None
    dist = Path(raw)
    if not (dist / "index.html").is_file():
        logger.warning("ignoring RAGBITS_FRONTEND_DIST=%r — no index.html there (unbuilt frontend?)", raw)
        return None
    return dist


def serve_host() -> str:
    load_env()
    return os.getenv("AGUI_HOST", "127.0.0.1")


def serve_port() -> int:
    load_env()
    return int(os.getenv("AGUI_PORT", "8100"))


def serve_uds() -> str | None:
    """Unix socket path to bind instead of a TCP port (``AGUI_UDS``, set by the launcher for
    agents registered with the unix-socket transport). ``None`` means bind host/port."""
    load_env()
    return os.getenv("AGUI_UDS") or None


#: The environment's answer to how long this instance has between SIGTERM and being killed
#: (contract/agent-image/v1.md, "The process"). Set by whoever runs the image — a Kubernetes
#: provider's grace period, the local provider's own, a developer's shell — because only they know.
SHUTDOWN_BUDGET_ENV = "RAGBITS_SHUTDOWN_BUDGET_S"


def shutdown_budget_s() -> int | None:
    """How long this instance has from SIGTERM to exit, or ``None`` when nothing said.

    ``None`` on purpose rather than a default: the contract asks the *environment* for this number,
    and one invented here would be a deadline the image promised nobody in an environment that never
    mentioned one. A malformed or non-positive value reads as absent, loudly, so a typo cannot
    silently become a deadline.
    """
    load_env()
    raw = os.getenv(SHUTDOWN_BUDGET_ENV)
    if raw is None or not raw.strip():
        return None
    try:
        budget = int(float(raw))
    except ValueError:
        logger.warning("%s=%r is not a number of seconds; leaving the shutdown unbounded", SHUTDOWN_BUDGET_ENV, raw)
        return None
    if budget <= 0:
        logger.warning("%s=%r is not a positive budget; leaving the shutdown unbounded", SHUTDOWN_BUDGET_ENV, raw)
        return None
    return budget


def serve_shutdown_kwargs() -> dict[str, int]:
    """The uvicorn shutdown arguments for this environment: ``{}`` unless the environment stated a
    budget (:func:`shutdown_budget_s`).

    A cap on uvicorn's *connection* drain, which is only one phase of shutting down — the lifespan's
    own shutdown runs after it and uvicorn does not bound that at all. Honouring the budget end to
    end is the app lifespan's job (``rb2.serve.app``); this is the phase uvicorn owns.
    """
    budget = shutdown_budget_s()
    return {} if budget is None else {"timeout_graceful_shutdown": budget}


#: How often the web channel writes an SSE comment (``: keep-alive``) into a turn's stream while
#: no real event was written. Idle hops — a load balancer, an ingress, a CDN — close a silent
#: response and the launcher reads that as a disconnect, which cancels the run (ADR 0013); a
#: periodic comment turns their idle-timeout contract from "every hop outlasts a whole model call"
#: into "every hop outlasts one heartbeat". ``0`` turns it off.
SSE_HEARTBEAT_ENV = "RAGBITS_SSE_HEARTBEAT_S"

DEFAULT_SSE_HEARTBEAT_S = 20.0


def sse_heartbeat_s() -> float:
    """Seconds of stream silence before a keep-alive comment, ``0.0`` for none.

    On by default: a local run never notices the extra bytes, while a deployment always needs
    them — so the safe reading of a malformed value is the default, not off. A negative value
    reads as the off switch: whoever wrote it was trying to disable, not to mistype 20.
    """
    load_env()
    raw = os.getenv(SSE_HEARTBEAT_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_SSE_HEARTBEAT_S
    try:
        interval = float(raw)
    except ValueError:
        logger.warning(
            "%s=%r is not a number of seconds; keeping the %gs default", SSE_HEARTBEAT_ENV, raw, DEFAULT_SSE_HEARTBEAT_S
        )
        return DEFAULT_SSE_HEARTBEAT_S
    if not math.isfinite(interval):
        logger.warning(
            "%s=%r is not a finite number of seconds; keeping the %gs default",
            SSE_HEARTBEAT_ENV,
            raw,
            DEFAULT_SSE_HEARTBEAT_S,
        )
        return DEFAULT_SSE_HEARTBEAT_S
    return max(0.0, interval)


def serve_bind_kwargs(host: str | None = None, port: int | None = None, uds: str | None = None) -> dict[str, str | int]:
    """The uvicorn bind arguments for this environment: ``{"uds": ...}`` when a unix socket is
    requested (explicitly or via ``AGUI_UDS``), else ``{"host": ..., "port": ...}``. Explicit
    arguments win over the environment; an explicit socket wins over host/port."""
    if uds or (host is None and port is None and serve_uds()):
        return {"uds": uds or serve_uds()}  # type: ignore[dict-item]
    return {"host": host or serve_host(), "port": port or serve_port()}
