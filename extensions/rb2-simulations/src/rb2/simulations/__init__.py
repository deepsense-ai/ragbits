"""Operator-run agent simulations behind the launcher console — a serve extension.

A simulated user with a persona works through a scenario's tasks against an explicitly registered
target; a deterministic check decides when each task is done; runs, transcripts and per-turn
metrics are kept for the console's Simulations page::

    from rb2.simulations import (
        ScriptedSimulatedUser, SimulationTarget, SqliteSimulationStore, TargetReply, simulations,
    )

    async def respond(request):              # TargetRequest -> TargetReply | str
        return TargetReply(text=await my_test_agent(request.message, request.history))

    app.use(simulations(
        SimulationTarget(id="support-staging", title="Support agent (staging)", respond=respond),
        simulated_user=ScriptedSimulatedUser(),
        store=SqliteSimulationStore(".ragbits/simulations.sqlite3"),
    ))

See the package README for the full API.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from rb2.core.console_permissions import ConsolePermission
from rb2.core.extension import Extension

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
)
from .router import SCOPE_READ, SCOPE_RUN, simulations_router
from .service import MAX_CONCURRENT_CEILING, MAX_RUNS_LIMIT, SimulationError, SimulationService
from .stores import MemorySimulationStore, SimulationStore, SqliteSimulationStore, StoreOwnershipError
from .users import DEFAULT_INSTRUCTIONS, PydanticSimulatedUser, ScriptedSimulatedUser, build_user_prompt

#: The durable extension id: the disable key (`app.disable("simulations")`, `RAGBITS_DISABLE_EXTENSIONS`).
EXTENSION_ID = "simulations"


def simulations(
    *targets: SimulationTarget,
    store: SimulationStore,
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
    with no simulated user, or out-of-range limits fail the app before it serves. The service is
    reachable as ``app.state.simulations`` while the app runs.
    """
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
    async def _lifespan(fastapi_app: Any):
        await service.start()
        fastapi_app.state.simulations = service
        try:
            yield
        finally:
            await service.stop()

    return Extension(
        id=EXTENSION_ID,
        console_permissions=(
            ConsolePermission("admin:simulations:read", "Read simulations"),
            ConsolePermission("admin:simulations:run", "Run simulations"),
        ),
        routers=[simulations_router(service)],
        lifespan=_lifespan,
    )


__all__ = [
    "BODY_MAX",
    "CONTRACT",
    "DEFAULT_INSTRUCTIONS",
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
    "Exchange",
    "MemorySimulationStore",
    "PydanticSimulatedUser",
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
    "simulations",
    "simulations_router",
]
