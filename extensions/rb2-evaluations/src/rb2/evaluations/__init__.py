"""Production evaluations: saved selection rules, registered metrics and a durable run queue."""

from contextlib import asynccontextmanager

from rb2.core.console_permissions import ConsolePermission
from rb2.core.extension import Extension

from .model import Conversation, Definition, Filters, Message, Metric, MetricSpec
from .router import router
from .service import EvaluationService
from .store import SCHEMA, erase_conversation, erase_tenant


def evaluations(*metrics: Metric, concurrency: int = 2, max_queued: int = 20, metric_timeout: float = 60) -> Extension:
    """Install built-in measurements and optional application-owned async metrics.

    Nothing evaluates automatically: an operator saves a definition and explicitly queues a run.
    The host database owns the queue; queued runs resume on restart and interrupted runs keep
    their partial scores with an error. Custom metrics must cooperate with asyncio cancellation.
    """
    # Validate registrations before boot; the host supplies its database during lifespan.
    EvaluationService(None, metrics, concurrency=concurrency, max_queued=max_queued, metric_timeout=metric_timeout)

    @asynccontextmanager
    async def lifespan(app):
        service = EvaluationService(
            app.state.db, metrics, concurrency=concurrency, max_queued=max_queued, metric_timeout=metric_timeout
        )
        app.state.evaluations = service
        await service.start()
        try:
            yield
        finally:
            await service.stop()
            del app.state.evaluations

    return Extension(
        id="evaluations",
        schema=SCHEMA,
        lifespan=lifespan,
        routers=[router()],
        on_erase=erase_conversation,
        on_tenant_erase=erase_tenant,
        console_permissions=(
            ConsolePermission("admin:evaluations:read", "Read production evaluations"),
            ConsolePermission("admin:evaluations:manage", "Configure production evaluations"),
            ConsolePermission("admin:evaluations:run", "Run production evaluations"),
        ),
    )


def extension() -> Extension:
    return evaluations()


__all__ = ["Conversation", "Definition", "Filters", "Message", "Metric", "MetricSpec", "evaluations"]
