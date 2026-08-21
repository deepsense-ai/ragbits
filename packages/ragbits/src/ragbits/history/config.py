"""Configuration: env loading, tenant + model defaults.

Everything the PoC can be pointed at a different model with is centralised here, so the rest of
the code carries no environment knowledge. (Database location lives in ``history.db`` —
``RAGBITS_DB_PATH``/``RAGBITS_STATE_DIR``.)
"""

from __future__ import annotations

import os

from dotenv import load_dotenv

_ENV_LOADED = False


def load_env() -> None:
    """Load the repo-root ``.env`` once so API keys etc. are visible via ``os.getenv``.

    With no explicit path, ``load_dotenv`` searches upward from this file's directory, so this
    keeps working regardless of how deep the package lives inside the workspace.
    Existing environment variables win (``override=False``): shell-exported API keys are not clobbered.
    """
    global _ENV_LOADED
    if _ENV_LOADED:
        return
    load_dotenv(override=False)
    _ENV_LOADED = True


# tenant_id is carried in every row because the target system is multi-tenant.
# Real isolation / PII / retention / forking are out of scope for this PoC.
def default_tenant() -> str:
    load_env()
    return os.getenv("RAGBITS_TENANT_ID", "demo-tenant")


# --- Model defaults per SDK (env-overridable). Kept cheap; the demo may swap these. -----------------
def openai_agents_model() -> str:
    load_env()
    return os.getenv("OPENAI_AGENTS_MODEL", "gpt-4o-mini")


def claude_agent_model() -> str:
    load_env()
    # Claude Agent SDK accepts full model ids or short aliases (e.g. "haiku"); overridable via env.
    return os.getenv("CLAUDE_AGENT_MODEL", "claude-haiku-4-5")


def pydantic_ai_model() -> str:
    load_env()
    # Pydantic AI routes by "<provider>:<model>" prefix.
    return os.getenv("PYDANTIC_AI_MODEL", "openai:gpt-4o-mini")


# --- Replication to the launcher-hosted aggregate (@nb/adr/0035, @nb/adr/0036) --------------------
def aggregate_target() -> tuple[str, str] | None:
    """``(url, token)`` of the aggregate this instance replicates to, or ``None`` when the launcher
    set neither — then every turn stays local and nothing drains (``contract/agent-image/v1.md``)."""
    load_env()
    url, token = os.getenv("RAGBITS_AGGREGATE_URL", "").strip(), os.getenv("RAGBITS_AGGREGATE_TOKEN", "").strip()
    return (url.rstrip("/"), token) if url and token else None


def instance_id() -> str:
    """``RAGBITS_INSTANCE_ID`` — the identity the envelope names for the lease; ``"local"`` when no
    launcher set one (a bare ``python server.py`` with an aggregate URL pointed at it by hand)."""
    load_env()
    return os.getenv("RAGBITS_INSTANCE_ID", "").strip() or "local"


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def replication_drain_interval_s() -> float:
    """The sweep cadence — the retry path and the floor a turn waits if a nudge is missed
    (@nb/adr/0035: ``RAGBITS_REPLICATION_DRAIN_INTERVAL_S``, 5 s)."""
    load_env()
    return max(0.1, _float_env("RAGBITS_REPLICATION_DRAIN_INTERVAL_S", 5.0))


def conversation_lease_ttl_s() -> int:
    """How long one grant of the conversation lease lasts unless renewed
    (@nb/adr/0032: ``RAGBITS_CONVERSATION_LEASE_TTL_S``, 120 s, clamped to the launcher's 1–3600)."""
    load_env()
    return int(min(3600, max(1, _float_env("RAGBITS_CONVERSATION_LEASE_TTL_S", 120.0))))


def replication_shutdown_drain_s() -> float:
    """How long a planned shutdown waits for the outbox to empty before exiting
    (@nb/adr/0035: ``RAGBITS_REPLICATION_SHUTDOWN_DRAIN_S``, 20 s)."""
    load_env()
    return max(0.0, _float_env("RAGBITS_REPLICATION_SHUTDOWN_DRAIN_S", 20.0))


def eviction_idle_days() -> float | None:
    """The eviction knob of @nb/adr/0032 — ``RAGBITS_EVICTION_IDLE_DAYS``: evict a conversation's
    replay rows once it has been idle this long *and* its turns are acknowledged by the aggregate
    (fractional allowed, ``0`` = as soon as acknowledged). Unset — the default — never evicts:
    the instance keeps serving everything it wrote from its own disk. Meaningless without an
    aggregate; the sweep is not started then."""
    load_env()
    raw = os.getenv("RAGBITS_EVICTION_IDLE_DAYS", "").strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None


def eviction_sweep_interval_s() -> float:
    """How often the in-process eviction sweep runs (``RAGBITS_EVICTION_SWEEP_INTERVAL_S``, 300 s)."""
    load_env()
    return max(1.0, _float_env("RAGBITS_EVICTION_SWEEP_INTERVAL_S", 300.0))
