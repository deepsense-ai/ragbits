"""Production evaluations: saved selection rules, registered metrics and a durable run queue."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from rb2.ext import Console, ConsolePermission, Data, Erasure, Extension, Server, ServerContext

from .model import Conversation, Definition, Filters, Message, Metric, MetricSpec
from .router import router
from .service import EvaluationService
from .store import EXTENSION_ID, SCHEMA, erase_conversation, erase_tenant


def evaluations(*metrics: Metric, concurrency: int = 2, max_queued: int = 20, metric_timeout: float = 60) -> Extension:
    """Install built-in measurements and optional application-owned async metrics.

    Nothing evaluates automatically: an operator saves a definition and explicitly queues a run.
    The host database owns the queue; queued runs resume on restart and interrupted runs keep
    their partial scores with an error. Custom metrics must cooperate with asyncio cancellation.
    """
    # Validate registrations before boot; the host supplies its database during lifespan.
    EvaluationService(None, metrics, concurrency=concurrency, max_queued=max_queued, metric_timeout=metric_timeout)

    @asynccontextmanager
    async def lifespan(ctx: ServerContext) -> AsyncIterator[EvaluationService]:
        # The running service is the extension's state (ADR 0256); the routes reach it by id.
        service = EvaluationService(
            ctx.db, metrics, concurrency=concurrency, max_queued=max_queued, metric_timeout=metric_timeout
        )
        await service.start()
        try:
            yield service
        finally:
            await service.stop()

    return Extension(
        EXTENSION_ID,
        data=Data(schema=SCHEMA, erasure=Erasure(conversation=erase_conversation, tenant=erase_tenant)),
        server=Server(routers=[router()], lifespan=lifespan),
        console=Console(
            permissions=(
                ConsolePermission("admin:evaluations:read", "Read production evaluations"),
                ConsolePermission("admin:evaluations:manage", "Configure production evaluations"),
                ConsolePermission("admin:evaluations:run", "Run production evaluations"),
            )
        ),
    )


def extension() -> Extension:
    return evaluations()


__all__ = ["Conversation", "Definition", "Filters", "Message", "Metric", "MetricSpec", "evaluations"]
