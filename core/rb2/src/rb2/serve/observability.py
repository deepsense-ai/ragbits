"""The host's operational surface: metrics, readiness, and a baseline to compare against (T20).

Three routes under ``/api/host``, mounted beside the console reads when this process is the record
authority (``[storage] authority = host``):

``GET /api/host/metrics``
    the Prometheus text exposition of :mod:`rb2.host.observability`. Every label value on it
    comes from a closed set declared with its metric, so the scrape carries no conversation id, no
    principal, no tenant and no secret — which is the whole reason the bound exists.

``GET /api/host/readyz``
    whether to send this host a turn, and if not, **whose problem it is**: ``store_unavailable``,
    ``provider_unavailable`` or ``capacity_exhausted``, never one flat "unhealthy". A capacity
    refusal leaves the host *live*: restarting a host that is doing exactly what its budgets say
    would drop live turns and fix nothing.

``GET /api/host/metrics/snapshot``
    the same numbers as JSON, for the pre-cutover baseline and the post-cutover comparison T29
    reads (:func:`rb2.host.observability.compare_snapshots`).

**Who may call.** Readiness is open, because a probe has no credential to present and the answer
is three component names and three statuses — nothing an unauthenticated caller can learn a user
from. Metrics and the snapshot are launcher-only under the ``host-analytics`` scope: counts are
not content, and the operator permission behind that scope is the one an operator already holds to
see a project's numbers. A deployment that scrapes with a Prometheus server rather than through
the launcher sets :data:`OPEN_METRICS_ENV` and takes on the job of not exposing the port publicly;
that is an explicit choice, logged at boot, and never the default.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from fastapi import APIRouter, Depends, Request, Response

from rb2.host.observability import host_health, host_metrics
from rb2.serve.console_reads import PREFIX, SCOPE_ANALYTICS
from rb2.serve.launcher import launcher_only

logger = logging.getLogger("serve.observability")

#: Set to ``1``/``true`` to serve ``/api/host/metrics`` without a launcher token — for a
#: deployment whose collector scrapes the pod directly. Readiness is open either way.
OPEN_METRICS_ENV = "RAGBITS_METRICS_OPEN"

#: The content type a Prometheus collector expects.
TEXT_FORMAT = "text/plain; version=0.0.4; charset=utf-8"


def metrics_are_open(env: Any = None) -> bool:
    value = (env or os.environ).get(OPEN_METRICS_ENV, "").strip().lower()
    return value in ("1", "true", "yes", "on")


def observability_router() -> APIRouter:
    """Metrics, readiness and the baseline snapshot, as a router the host mounts."""
    router = APIRouter(prefix=PREFIX)
    open_metrics = metrics_are_open()
    if open_metrics:
        logger.warning(
            "%s is set: the host's metrics endpoint answers without a launcher token. The series "
            "carry no identifiers, but the port must not be publicly reachable.",
            OPEN_METRICS_ENV,
        )
    guard = [] if open_metrics else [Depends(launcher_only(SCOPE_ANALYTICS))]

    @router.get("/metrics", dependencies=guard)
    async def metrics() -> Response:
        """The text exposition. Cheap: every number is already in memory."""
        return Response(content=host_metrics().render_prometheus(), media_type=TEXT_FORMAT)

    @router.get("/metrics/snapshot", dependencies=guard)
    async def metrics_snapshot() -> dict:
        """The same numbers as JSON — the baseline form, which keeps the host's mode and backend
        beside them so a comparison cannot silently put two different deployments side by side."""
        return host_metrics().snapshot()

    @router.get("/readyz")
    async def readyz(request: Request, response: Response) -> dict:
        """Readiness, with the failing component named.

        ``503`` when not ready, so an orchestrator sheds load without being taught a body format;
        the body is what an operator reads to know which of the three it is.
        """
        health = host_health()
        db = getattr(request.app.state, "db", None)
        if db is not None and not health.has_store_probe:
            # The cheapest honest evidence that the store is reachable: open a read view and drop
            # it. Installed here rather than at boot because the lifespan opens the database after
            # the routes are built, and a probe that named a database that had not been opened yet
            # would report a failure the host does not have.
            health.set_store_probe(lambda: _touch(db))
        answer = health.readiness()
        if not answer["ready"]:
            response.status_code = 503
        return answer

    @router.get("/livez")
    async def livez() -> dict:
        """Liveness, which a capacity-exhausted or provider-less host still passes."""
        return host_health().liveness()

    return router


def _touch(db: Any) -> None:
    """One read view, opened and closed. Nothing is read: the question is whether the store
    answers at all, and scanning a table to find out would make the probe the most expensive
    request the host serves."""
    with db.read():
        pass
