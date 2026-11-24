"""Production evaluations: saved selection rules, metrics and a durable run queue — and, for a
definition saved ``online``, scores of live conversations after each turn (ADR 0271).

Metrics come from two places: handed to the factory (``evaluations(Metric(...))``), or contributed
by an installed **metric provider** — a distribution that declares, under the
``rb2.evaluations.metrics`` entry-point group, a zero-argument callable returning a
:class:`Metric` or a sequence of them (an LLM judge packaged once and installed in many projects).
:func:`llm_judge` builds such a judge from a rubric, a numeric scale, a version and a server-side
model and credential.
"""

import importlib.metadata
import logging
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager

from rb2.ext import Console, ConsolePermission, Data, Erasure, Extension, Server, ServerContext, Turn

from .judge import Judge, JudgeRequest, llm_judge
from .model import Conversation, Definition, Filters, Message, Metric, MetricError, MetricSpec
from .online import OnlineHooks
from .router import router
from .service import EvaluationService
from .store import EXTENSION_ID, SCHEMA, erase_conversation, erase_tenant

logger = logging.getLogger("serve")

#: The entry-point group a metric provider is declared in (``rb2.<extension id>.<kind>``).
METRIC_PROVIDER_GROUP = "rb2.evaluations.metrics"


def discover_metrics() -> list[Metric]:
    """Every installed metric provider's metrics, in provider-name order. A provider that fails to
    load or answers something other than metrics is logged and left out."""
    found: list[Metric] = []
    for ep in sorted(importlib.metadata.entry_points(group=METRIC_PROVIDER_GROUP), key=lambda e: e.name):
        try:
            answer = ep.load()()
            metrics = [answer] if isinstance(answer, Metric) else list(answer)
            if not all(isinstance(metric, Metric) for metric in metrics):
                raise TypeError("a metric provider answers Metric instances")
        except Exception:  # noqa: BLE001 — one broken provider is left out, with its cause logged
            logger.exception("evaluation metric provider %s failed to load — left out", ep.name)
            continue
        found.extend(metrics)
    return found


def _merge(explicit: Iterable[Metric], discovered: Iterable[Metric]) -> tuple[Metric, ...]:
    """The application's metrics, then each discovered one whose id is still free."""
    metrics = list(explicit)
    taken = {metric.id for metric in metrics}
    for metric in discovered:
        if metric.id in taken:
            logger.warning("evaluation metric %r from a provider is shadowed by one already registered", metric.id)
            continue
        taken.add(metric.id)
        metrics.append(metric)
    return tuple(metrics)


def evaluations(
    *metrics: Metric,
    concurrency: int = 2,
    max_queued: int = 20,
    metric_timeout: float = 60,
    providers: bool = True,
) -> Extension:
    """Install built-in measurements, the application's async metrics and every installed metric
    provider's (``providers=False`` uses only the ones passed here).

    Nothing evaluates until an operator saves a definition: a queued run when they start one, and,
    for a definition saved ``online``, every conversation it matches after each of its turns. The
    host database owns the queue; queued runs resume on restart and interrupted runs keep their
    partial scores with an error. Custom metrics must cooperate with asyncio cancellation.
    """
    registered = _merge(metrics, discover_metrics() if providers else ())
    # Validate registrations before boot; the host supplies its database during lifespan.
    EvaluationService(None, registered, concurrency=concurrency, max_queued=max_queued, metric_timeout=metric_timeout)
    hooks = OnlineHooks()

    @asynccontextmanager
    async def lifespan(ctx: ServerContext) -> AsyncIterator[EvaluationService]:
        # The running service is the extension's state (ADR 0256); the routes reach it by id.
        service = EvaluationService(
            ctx.db, registered, concurrency=concurrency, max_queued=max_queued, metric_timeout=metric_timeout
        )
        await service.start()
        hooks.scorer = service.online
        try:
            yield service
        finally:
            hooks.scorer = None
            await service.stop()

    return Extension(
        EXTENSION_ID,
        turn=Turn(hooks=hooks),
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


__all__ = [
    "METRIC_PROVIDER_GROUP",
    "Conversation",
    "Definition",
    "Filters",
    "Judge",
    "JudgeRequest",
    "Message",
    "Metric",
    "MetricError",
    "MetricSpec",
    "discover_metrics",
    "evaluations",
    "llm_judge",
]
