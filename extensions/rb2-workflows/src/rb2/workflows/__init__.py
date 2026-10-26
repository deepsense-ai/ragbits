"""Configurable, operator-run workflows behind the launcher console — a serve extension.

The application registers its workflows and supplies the adapters; the feature serves the
catalogue, configuration, manual runs, run status, cancellation and history the console's
Workflows page reads, through the launcher's authenticated relay::

    from rb2.workflows import MemoryConfigStore, MemoryRunHistory, Workflow, workflows

    app.use(workflows(
        Workflow(id="digest", title="Daily digest", config=DigestConfig, params=DigestParams,
                 executor=run_digest),
        Workflow(id="reindex", title="Reindex", params=ReindexParams, executor=ReindexJobs()),
        configs=MyConfigStore(db), history=MyRunHistory(db),
    ))

See ``docs/how-to/console/expose_workflows.md``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from rb2.core.console_permissions import ConsolePermission
from rb2.core.extension import Extension

from .catalog import CONTRACT, TIMESERIES_RANGES, WorkflowCatalog, WorkflowError
from .model import (
    TERMINAL_STATUSES,
    BackgroundExecutor,
    CancellableExecutor,
    InlineExecutor,
    NoConfig,
    RunContext,
    RunResult,
    RunStatus,
    RunUpdate,
    StoredConfig,
    Workflow,
    WorkflowRun,
    fixed,
)
from .router import SCOPE_MANAGE, SCOPE_READ, SCOPE_RUN, workflows_router
from .stores import MemoryConfigStore, MemoryRunHistory, WorkflowConfigStore, WorkflowRunHistory

#: The durable extension id: the disable key (`app.disable("workflows")`, `RAGBITS_DISABLE_EXTENSIONS`).
EXTENSION_ID = "workflows"


def workflows(
    *registrations: Workflow[Any, Any],
    configs: WorkflowConfigStore,
    history: WorkflowRunHistory,
    clock: Callable[[], datetime] | None = None,
    source: Callable[[], Awaitable[Iterable[Workflow[Any, Any]]]] | None = None,
) -> Extension:
    """The workflows extension, configured — what a main file hands to ``RagbitsApp.use()``.

    Registrations are validated here, at build: a duplicate id, a malformed id, a schema that is
    not a pydantic model or an executor of neither shape fails the app before it serves.
    The built :class:`WorkflowCatalog` is reachable as ``app.state.workflows`` for the
    application's own triggers.
    """
    catalog = WorkflowCatalog(registrations, configs=configs, history=history, clock=clock, source=source)

    @asynccontextmanager
    async def _lifespan(fastapi_app: Any):
        fastapi_app.state.workflows = catalog
        yield

    return Extension(
        id=EXTENSION_ID,
        console_permissions=(
            ConsolePermission("admin:workflows:read", "Read workflows"),
            ConsolePermission("admin:workflows:manage", "Configure workflows"),
            ConsolePermission("admin:workflows:run", "Run workflows"),
        ),
        routers=[workflows_router(catalog)],
        lifespan=_lifespan,
    )


__all__ = [
    "CONTRACT",
    "EXTENSION_ID",
    "SCOPE_MANAGE",
    "SCOPE_READ",
    "SCOPE_RUN",
    "TERMINAL_STATUSES",
    "TIMESERIES_RANGES",
    "BackgroundExecutor",
    "CancellableExecutor",
    "InlineExecutor",
    "MemoryConfigStore",
    "MemoryRunHistory",
    "NoConfig",
    "RunContext",
    "RunResult",
    "RunStatus",
    "RunUpdate",
    "StoredConfig",
    "Workflow",
    "WorkflowCatalog",
    "WorkflowConfigStore",
    "WorkflowError",
    "WorkflowRun",
    "WorkflowRunHistory",
    "fixed",
    "workflows",
    "workflows_router",
]
