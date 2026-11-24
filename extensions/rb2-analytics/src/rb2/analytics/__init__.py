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
- :class:`.turns.SubagentRunFact` — one row per declared sub-agent run: how it ended and how long it
  took (ADR 0251).
- :class:`.turns.SpendFact` — one row per ``(turn, purpose)``: the turn's model calls split by what
  each was for (the agent's own answer, compaction, a title, ...).

Access is launcher-only and intentionally covers every tenant in one project database. See
:mod:`.access` and :mod:`.router`.

An application adds its own domains as **datasets** (:mod:`.datasets`): typed descriptors plus an
in-process provider, configured with ``app.use(analytics(datasets=[...]))`` and served through two
fixed launcher-only operations (:mod:`.dataset_router`).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from rb2.ext import Console, ConsolePermission, Extension, Server

from .access import launcher_supervised
from .conversations import ConversationFact, conversation_fact, label_column
from .datasets import (
    Column,
    Dataset,
    DatasetAccessDenied,
    DatasetContext,
    DatasetDefinitionError,
    DatasetQuery,
    DatasetResult,
    DefaultPanel,
    Filter,
    ImportedPanel,
    LayoutImport,
    Metric,
    TimeBucket,
    validate_datasets,
)
from .facts import CURRENT_ROLES, ROLES, Fact, facts_for_conversation, labels_with_roles
from .providers import DATASET_PROVIDER_GROUP, discover_dataset_providers, owners_of, provided_datasets
from .pulse import pulse_payload
from .readiness import InsightsLayout, readiness, validate_layout
from .scan import ScanResult, ScanStats, scan
from .turns import SpendFact, SubagentFact, SubagentRunFact, TurnFact, subagent_run_facts, turn_facts

logger = logging.getLogger("serve")

#: What the frontend renders the panel from. Capability data only — ``/api/config`` is public and
#: unauthenticated, so not a single number crosses it.
PANEL = {"title": "Analytics", "endpoint": "/api/analytics/facts"}

#: The console's project-card rollup: totals, a last-hour usage series, latest activity. Same
#: rule as :data:`PANEL` — the announcement names where the data lives, never the data.
PULSE = {"endpoint": "/api/analytics/pulse"}

#: Where an application's datasets are discovered. Announcing the route says datasets exist; what
#: they are — ids, columns, panels — is answered only to a launcher-signed call.
DATASETS = {"endpoint": "/api/analytics/datasets"}


def _config(*, native: bool = True, datasets: Sequence[Dataset] = ()) -> dict:
    """``features.analytics`` in ``/api/config``: enough for the UI to know the panel exists and
    where its data lives, and nothing else."""
    if not launcher_supervised() or not (native or datasets):
        return {}
    # `native` says which read the page should make; a datasets-only application points the
    # announcement at discovery, never at a facts route it does not serve.
    announced: dict = {
        "panel": {**PANEL, "endpoint": PANEL["endpoint"] if native else DATASETS["endpoint"], "native": native}
    }
    if native:
        announced["pulse"] = dict(PULSE)
    if datasets:
        announced["datasets"] = dict(DATASETS)
    return announced


def analytics(
    *,
    datasets: Sequence[Dataset] = (),
    native: bool = True,
    layout_import: LayoutImport | None = None,
    providers: bool = True,
    insights: InsightsLayout | None = None,
) -> Extension:
    """The analytics feature, configured: ``app.use(analytics(datasets=[...]))``.

    ``datasets`` are the application's own (:class:`Dataset`), validated here so a bad definition
    fails the build naming itself. ``native=False`` drops the conversation read model — facts and
    pulse — for an application whose analytics are only its datasets. The
    result replaces the installed default with the same ``analytics`` id; with neither native nor
    any dataset, the feature is on but exposes no data operation.

    ``layout_import`` lets an application that had its own dashboard offer that dashboard's saved
    panels to the console, mapped onto its datasets (:class:`ImportedPanel`). It reads, never
    writes, so the earlier store remains the backup.

    ``providers`` adds the datasets other installed extensions declare under
    ``rb2.analytics.datasets`` (:mod:`.providers`, ADR 0270) after the application's own; each is
    served only while its extension is enabled. ``providers=False`` serves the application's alone.

    ``insights`` is the shipped Insights layout (:class:`InsightsLayout`): which default panels a
    fresh dashboard opens with, in which order — native panels by id, dataset panels as
    ``"<dataset>/<panel>"``. Operators' personal and project layouts still win over it.
    """
    from .router import AgentScope, build_router

    checked = validate_datasets(datasets)
    if layout_import is not None and (not checked or not callable(layout_import)):
        raise DatasetDefinitionError("layout_import must be a callable, and needs at least one dataset to import onto")
    discovered = discover_dataset_providers() if providers else {}
    own = {dataset.id for dataset in checked}
    for owner, provided in list(discovered.items()):
        if clash := own & {dataset.id for dataset in provided}:
            logger.warning("analytics datasets provided by %s left out: %s already configured", owner, sorted(clash))
            del discovered[owner]
    owners = owners_of(discovered)
    checked = (*checked, *(dataset for provided in discovered.values() for dataset in provided))
    preset = validate_layout(insights, [d for d in checked if d.id in own])
    scope = AgentScope()
    return Extension(
        "analytics",
        server=Server(
            routers=[
                build_router(
                    scope,
                    native=native,
                    datasets=checked,
                    layout_import=layout_import,
                    owners=owners,
                    layout=preset,
                )
            ],
            config=lambda: _config(native=native, datasets=checked),
            configure=scope.adopt,
        ),
        console=Console(
            permissions=(
                ConsolePermission("admin:analytics:read", "Read analytics"),
                ConsolePermission("admin:analytics:query", "Ask the analytics agent"),
                ConsolePermission("admin:analytics:layouts:write", "Save dashboard layouts"),
            )
        ),
        # No `ui_dir`, deliberately. The dashboard is not a chat plugin: it is an operator surface —
        # the Analytics page of the launcher's console (`launcher/console`), reached beside the
        # project list rather than from inside a conversation. What this extension contributes is
        # the data — the `features.analytics` announcement below is how that page discovers which
        # agents can answer.
    )


def extension() -> Extension:
    """The installed default: the native read model, no application datasets."""
    return analytics()


__all__ = [
    "CURRENT_ROLES",
    "DATASETS",
    "DATASET_PROVIDER_GROUP",
    "Column",
    "Dataset",
    "DatasetAccessDenied",
    "DatasetContext",
    "DatasetDefinitionError",
    "DatasetQuery",
    "DatasetResult",
    "DefaultPanel",
    "Filter",
    "ImportedPanel",
    "InsightsLayout",
    "LayoutImport",
    "Metric",
    "TimeBucket",
    "analytics",
    "PANEL",
    "PULSE",
    "ROLES",
    "ConversationFact",
    "Fact",
    "ScanResult",
    "ScanStats",
    "SpendFact",
    "SubagentFact",
    "SubagentRunFact",
    "TurnFact",
    "conversation_fact",
    "extension",
    "facts_for_conversation",
    "label_column",
    "labels_with_roles",
    "provided_datasets",
    "readiness",
    "pulse_payload",
    "scan",
    "subagent_run_facts",
    "turn_facts",
]
