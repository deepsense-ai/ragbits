"""A/B experiments: split a base agent's new conversations across variant agents for a segment of
users, remember each user's variant, and report the results to Analytics (ADR 0269).

Installed is on. Nothing changes for anyone until an operator saves an experiment and starts it from
the console's **Experiments** page. Assignment rides the core's agent-assignment seam (ADR 0268):
asked once per new conversation, it pins the conversation to the enrolled user's variant agent and
records the exposure; it can be switched off with a feature flag like any extension.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from rb2.ext import Console, ConsolePermission, Data, Erasure, Extension, Policy, Server, ServerContext

from .assign import ExperimentAssignment, draw, enrolment
from .model import Experiment, ExperimentInput, Segment, Variant
from .router import router
from .service import ExperimentError, ExperimentService
from .store import EXTENSION_ID, SCHEMA, erase_conversation, erase_tenant


def experiments() -> Extension:
    """The experiments feature: ``app.use(experiments())`` — or just install it."""

    @asynccontextmanager
    async def lifespan(ctx: ServerContext) -> AsyncIterator[ExperimentService]:
        yield ExperimentService(ctx.db, ctx.runtime)

    return Extension(
        EXTENSION_ID,
        data=Data(schema=SCHEMA, erasure=Erasure(conversation=erase_conversation, tenant=erase_tenant)),
        server=Server(routers=[router()], lifespan=lifespan),
        console=Console(
            permissions=(
                ConsolePermission("admin:experiments:read", "Read experiments"),
                ConsolePermission("admin:experiments:manage", "Configure experiments"),
            )
        ),
        policy=Policy(agent_assignment=ExperimentAssignment),
    )


def extension() -> Extension:
    return experiments()


__all__ = [
    "Experiment",
    "ExperimentAssignment",
    "ExperimentError",
    "ExperimentInput",
    "ExperimentService",
    "Segment",
    "Variant",
    "draw",
    "enrolment",
    "experiments",
]
