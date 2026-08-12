"""Project analytics as one launcher-only read model over the embedded history.

Installing this distribution is what turns the feature on. The ``rb2.extensions`` entry point
contributes two routes — ``/api/analytics/facts`` (every fact row, for the dashboard's pivot
panels) and ``/api/analytics/pulse`` (a small rollup for the console's project cards) — and the
``features.analytics`` announcement the launcher console discovers. **No tables, no turn hooks,
no write-time work** — every number is derived from records core already writes, so the feature costs
nothing until someone opens the panel.

The response keeps each natural grain separate:

- :mod:`.conversations` — one row per conversation, with tokens, spend, latency and each dimension's
  primary label as a column. Every measure additive; this is what the panel opens on.
- :mod:`.turns` — one row per turn, joining reported usage, billable calls, messages and duration.
- :mod:`.facts` — one row per ``(conversation, dimension, label, role)``, for multi-label questions,
  the sticky ``seen`` history and the drift between them. No money on it: a conversation with three
  dimensions has three-plus rows here, so a summed cost would charge it three times.
- :class:`.turns.SubagentFact` — one row per sub-agent active in a turn, without duplicating that
  turn's usage.

Access is launcher-only and intentionally covers every tenant in one project database. See
:mod:`.access` and :mod:`.router`.
"""

from __future__ import annotations

from rb2.serve.extensions import Extension

from .access import launcher_supervised
from .conversations import ConversationFact, conversation_fact, label_column
from .facts import CURRENT_ROLES, ROLES, Fact, facts_for_conversation, labels_with_roles
from .pulse import pulse_payload
from .scan import ScanResult, ScanStats, scan
from .turns import SubagentFact, TurnFact, turn_facts

#: What the frontend renders the panel from. Capability data only — ``/api/config`` is public and
#: unauthenticated, so not a single number crosses it.
PANEL = {"title": "Analytics", "endpoint": "/api/analytics/facts"}

#: The console's project-card rollup: totals, a last-hour usage series, latest activity. Same
#: rule as :data:`PANEL` — the announcement names where the data lives, never the data.
PULSE = {"endpoint": "/api/analytics/pulse"}


def _config() -> dict:
    """``features.analytics`` in ``/api/config``: enough for the UI to know the panel exists and
    where its data lives, and nothing else."""
    return {"panel": dict(PANEL), "pulse": dict(PULSE)} if launcher_supervised() else {}


def extension() -> Extension:
    from .router import AgentScope, build_router

    scope = AgentScope()
    return Extension(
        id="analytics",
        routers=[build_router(scope)],
        config=_config,
        configure=scope.adopt,
        # No `ui_dir`, deliberately. The dashboard is not a chat plugin: it is an operator surface —
        # the Analytics page of the launcher's console (`frontend/apps/admin`), reached beside the
        # project list rather than from inside a conversation. What this extension contributes is
        # the data — the `features.analytics` announcement below is how that page discovers which
        # agents can answer.
    )


__all__ = [
    "CURRENT_ROLES",
    "PANEL",
    "PULSE",
    "ROLES",
    "ConversationFact",
    "Fact",
    "ScanResult",
    "ScanStats",
    "SubagentFact",
    "TurnFact",
    "conversation_fact",
    "extension",
    "facts_for_conversation",
    "label_column",
    "labels_with_roles",
    "pulse_payload",
    "scan",
    "turn_facts",
]
