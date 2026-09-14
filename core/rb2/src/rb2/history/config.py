"""Configuration: model defaults per SDK, plus the replication knobs.

Env loading and the tenancy defaults live in :mod:`rb2.config` — one home for the settings every
layer reads. They are re-exported here because ``load_env``/``default_tenant`` have been part of
this module's surface since before that split, and a good deal of code imports them from here.
"""

from __future__ import annotations

import os

from rb2.config import default_tenant as default_tenant
from rb2.config import load_env


# Compatibility names; model defaults belong to explicit demo composition.
def openai_agents_model() -> str:
    """Compatibility wrapper for ``rb2.demo.openai_agents_model``."""
    from rb2.demo import openai_agents_model as model_default

    return model_default()


def claude_agent_model() -> str:
    """Compatibility wrapper for ``rb2.demo.claude_agent_model``."""
    from rb2.demo import claude_agent_model as model_default

    return model_default()


def pydantic_ai_model() -> str:
    """Compatibility wrapper for ``rb2.demo.pydantic_ai_model``."""
    from rb2.demo import pydantic_ai_model as model_default

    return model_default()


# --- Replication to the launcher-hosted aggregate (ADR 0030, ADR 0031) --------------------
def aggregate_target() -> tuple[str, str] | None:
    """``(url, token)`` of the aggregate this instance replicates to, or ``None`` when the launcher
    set neither — then every turn stays local and nothing drains (``contract/agent-image/v1.md``)."""
    load_env()
    url, token = os.getenv("RAGBITS_AGGREGATE_URL", "").strip(), os.getenv("RAGBITS_AGGREGATE_TOKEN", "").strip()
    return (url.rstrip("/"), token) if url and token else None


def launcher_target() -> tuple[str, str] | None:
    """``(url, token)`` for reading this project's own configuration back from its launcher
    (``crate::project_config``), or ``None`` when the launcher set neither — a bare ``python
    server.py``, or a launcher older than the route.

    Separate from :func:`aggregate_target` on purpose: that pair is handed out only where an
    aggregate is configured, so reusing it would make a deployment's choice about replication decide
    whether an operator can configure anything.
    """
    load_env()
    url, token = os.getenv("RAGBITS_LAUNCHER_URL", "").strip(), os.getenv("RAGBITS_PROJECT_TOKEN", "").strip()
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
    (ADR 0030: ``RAGBITS_REPLICATION_DRAIN_INTERVAL_S``, 5 s)."""
    load_env()
    return max(0.1, _float_env("RAGBITS_REPLICATION_DRAIN_INTERVAL_S", 5.0))


def conversation_lease_ttl_s() -> int:
    """How long one grant of the conversation lease lasts unless renewed
    (ADR 0027: ``RAGBITS_CONVERSATION_LEASE_TTL_S``, 120 s, clamped to the launcher's 1–3600)."""
    load_env()
    return int(min(3600, max(1, _float_env("RAGBITS_CONVERSATION_LEASE_TTL_S", 120.0))))


def replication_shutdown_drain_s() -> float:
    """How long a planned shutdown waits for the outbox to empty before exiting
    (ADR 0030: ``RAGBITS_REPLICATION_SHUTDOWN_DRAIN_S``, 20 s)."""
    load_env()
    return max(0.0, _float_env("RAGBITS_REPLICATION_SHUTDOWN_DRAIN_S", 20.0))


def eviction_idle_days() -> float | None:
    """The eviction knob of ADR 0027 — ``RAGBITS_EVICTION_IDLE_DAYS``: evict a conversation's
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


def annotations_refresh_interval_s() -> float:
    """How often an instance re-reads its configured annotation dimensions
    (``RAGBITS_ANNOTATIONS_REFRESH_S``, 30 s). The read is conditional on the document's revision, so
    a quiet deployment pays one small request per interval per instance."""
    load_env()
    return max(1.0, _float_env("RAGBITS_ANNOTATIONS_REFRESH_S", 30.0))


def annotations_classify_timeout_s() -> float:
    """How long one configured dimension's classification may take before it is abandoned
    (``RAGBITS_ANNOTATIONS_CLASSIFY_TIMEOUT_S``, 20 s). Tolerant like every knob here: a value that is
    not a number is the default, never a boot failure — nothing about annotation may fail a turn,
    let alone the process."""
    load_env()
    return max(1.0, _float_env("RAGBITS_ANNOTATIONS_CLASSIFY_TIMEOUT_S", 20.0))
