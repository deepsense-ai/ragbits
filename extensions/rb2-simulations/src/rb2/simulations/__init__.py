"""Operator-run agent simulations behind the launcher console — a serve extension.

A simulated user with a persona works through a scenario's tasks against an explicitly registered
target; a deterministic check decides when each task is done; runs, transcripts and per-turn
metrics are kept, in the server's embedded database, for the console's Simulations page::

    from rb2.simulations import ScriptedSimulatedUser, SimulationTarget, TargetReply, simulations

    async def respond(request):              # TargetRequest -> TargetReply | str
        return TargetReply(text=await my_test_agent(request.message, request.history))

    app.use(simulations(
        SimulationTarget(id="support-staging", title="Support agent (staging)", respond=respond),
        simulated_user=ScriptedSimulatedUser(),
    ))

See the package README for the full API.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime

from rb2.ext import Console, ConsolePermission, Data, Erasure, Extension, Server, ServerContext, inert

from .checks import expected_substring
from .model import (
    BODY_MAX,
    CONTRACT,
    EXPECTED_MAX,
    GOAL_MAX,
    MAX_TASKS,
    MAX_TURNS,
    NAME_MAX,
    PERSONA_MAX,
    TERMINAL_STATUSES,
    TEXT_MAX,
    TOOL_CALLS_MAX,
    Checker,
    Exchange,
    RunOutcome,
    RunRequest,
    RunStatus,
    Scenario,
    SimulatedUser,
    SimulationRun,
    SimulationTarget,
    SimulationTask,
    TargetCallback,
    TargetReply,
    TargetRequest,
    ToolCall,
    Turn,
    UserRequest,
    outcome_of,
)
from .router import SCOPE_READ, SCOPE_RUN, simulations_router
from .service import MAX_CONCURRENT_CEILING, MAX_RUNS_LIMIT, SimulationError, SimulationService
from .stores import (
    EXTENSION_ID,
    SCHEMA,
    DatabaseSimulationStore,
    MemorySimulationStore,
    SimulationStore,
    SqliteSimulationStore,
    StoreOwnershipError,
)
from .users import DEFAULT_INSTRUCTIONS, PydanticSimulatedUser, ScriptedSimulatedUser, build_user_prompt

#: Why simulation rows outlive a tenant erase (ADR 0257).
RETAINED = (
    "simulation runs are operator diagnostics against operator-registered targets; "
    "they carry no tenant, user or conversation of the served agents"
)


def simulations(
    *targets: SimulationTarget,
    store: SimulationStore | None = None,
    simulated_user: SimulatedUser | None = None,
    checker: Checker = expected_substring,
    max_concurrent: int = 2,
    max_queued: int = 8,
    callback_timeout: float = 60.0,
    run_timeout: float = 600.0,
    shutdown_grace: float = 5.0,
    clock: Callable[[], datetime] | None = None,
) -> Extension:
    """The simulations extension, configured — what a main file hands to ``RagbitsApp.use()``.

    Registrations are validated here, at build: no target, a duplicate or malformed id, a target
    with no simulated user, or out-of-range limits fail the app before it serves.

    ``store=None`` keeps runs in the server's embedded database (:class:`DatabaseSimulationStore`,
    bound to ``ctx.db`` in the lifespan), and the extension declares its tables. The
    :class:`SimulationService` is the extension's state while the app runs (ADR 0256).
    """
    if store is None:
        store = DatabaseSimulationStore()
    in_record = store if isinstance(store, DatabaseSimulationStore) else None
    # The store the lifespan points at the server's database: one built here, or handed in unbound.
    unbound = in_record if in_record is not None and in_record.db is None else None
    service = SimulationService(
        targets,
        simulated_user=simulated_user,
        store=store,
        checker=checker,
        max_concurrent=max_concurrent,
        max_queued=max_queued,
        callback_timeout=callback_timeout,
        run_timeout=run_timeout,
        shutdown_grace=shutdown_grace,
        clock=clock,
    )

    @asynccontextmanager
    async def _lifespan(ctx: ServerContext) -> AsyncIterator[SimulationService]:
        if unbound is not None:
            unbound.bind(ctx.db)
        await service.start()
        if ctx.app is not None:
            # Deprecated alias, kept one release for applications that read the service off
            # ``app.state``; read the extension's state instead (ADR 0256).
            ctx.app.state.simulations = service
        try:
            yield service
        finally:
            await service.stop()

    return Extension(
        EXTENSION_ID,
        data=Data(schema=SCHEMA, erasure=Erasure.retained(RETAINED)) if in_record is not None else None,
        server=Server(routers=[simulations_router(service)], lifespan=_lifespan),
        console=Console(
            permissions=(
                ConsolePermission("admin:simulations:read", "Read simulations"),
                ConsolePermission("admin:simulations:run", "Run simulations"),
            )
        ),
    )


def extension() -> Extension:
    """The entry point: installed, ``simulations`` is inert until the application configures it with
    ``simulations(...)`` (ADR 0104) — it serves nothing without that configuration."""
    return inert(EXTENSION_ID)


__all__ = [
    "extension",
    "BODY_MAX",
    "CONTRACT",
    "DEFAULT_INSTRUCTIONS",
    "RETAINED",
    "SCHEMA",
    "EXPECTED_MAX",
    "EXTENSION_ID",
    "GOAL_MAX",
    "MAX_CONCURRENT_CEILING",
    "MAX_RUNS_LIMIT",
    "MAX_TASKS",
    "MAX_TURNS",
    "NAME_MAX",
    "PERSONA_MAX",
    "SCOPE_READ",
    "SCOPE_RUN",
    "TERMINAL_STATUSES",
    "TEXT_MAX",
    "TOOL_CALLS_MAX",
    "Checker",
    "DatabaseSimulationStore",
    "Exchange",
    "MemorySimulationStore",
    "PydanticSimulatedUser",
    "RunOutcome",
    "RunRequest",
    "RunStatus",
    "Scenario",
    "ScriptedSimulatedUser",
    "SimulatedUser",
    "SimulationError",
    "SimulationRun",
    "SimulationService",
    "SimulationStore",
    "SimulationTarget",
    "SimulationTask",
    "SqliteSimulationStore",
    "StoreOwnershipError",
    "TargetCallback",
    "TargetReply",
    "TargetRequest",
    "ToolCall",
    "Turn",
    "UserRequest",
    "build_user_prompt",
    "expected_substring",
    "outcome_of",
    "simulations",
    "simulations_router",
]
