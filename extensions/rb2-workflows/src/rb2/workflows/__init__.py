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

from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from rb2.ext import Console, ConsolePermission, Extension, Server, ServerContext, inert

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
    The built :class:`WorkflowCatalog` is the extension's state (ADR 0256): the application's
    own triggers reach it with ``ExtensionState("workflows")`` in a route or
    ``runtime.extension_state("workflows")``.
    """
    catalog = WorkflowCatalog(registrations, configs=configs, history=history, clock=clock, source=source)

    @asynccontextmanager
    async def _lifespan(ctx: ServerContext) -> AsyncIterator[WorkflowCatalog]:
        # Deprecated alias, kept for one release: application code that still reads
        # `app.state.workflows` should move to `ExtensionState("workflows")` /
        # `runtime.extension_state("workflows")` — the state this lifespan yields (ADR 0256).
        if ctx.app is not None:
            ctx.app.state.workflows = catalog
        try:
            yield catalog
        finally:
            if ctx.app is not None and getattr(ctx.app.state, "workflows", None) is catalog:
                del ctx.app.state.workflows

    return Extension(
        EXTENSION_ID,
        server=Server(routers=[workflows_router(catalog)], lifespan=_lifespan),
        console=Console(
            permissions=(
                ConsolePermission("admin:workflows:read", "Read workflows"),
                ConsolePermission("admin:workflows:manage", "Configure workflows"),
                ConsolePermission("admin:workflows:run", "Run workflows"),
            )
        ),
    )


def extension() -> Extension:
    """The entry point: installed, ``workflows`` is inert until the application configures it with
    ``workflows(...)`` (ADR 0104) — it serves nothing without that configuration."""
    return inert(EXTENSION_ID)


__all__ = [
    "extension",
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
