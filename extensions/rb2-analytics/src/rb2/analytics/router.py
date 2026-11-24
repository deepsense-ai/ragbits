"""The launcher-only project analytics routes.

It intentionally ignores end-user identity and reads every tenant in this project's record. That
scope is safe only behind :data:`~rb2.analytics.access.require_launcher_read`, which admits nothing
the launcher did not sign for this instance.

**Who reads these.** Not the operator console: under
`ADR 0127 <../../../docs/adr/0127-the-host-owns-persistence-and-a-conversation-session-scopes-the-runtime.md>`_
the console's facts and pulse are answered by the project's *host* over ``/api/host/analytics/*``
(:mod:`rb2.host.console_reads`), which reads the record where it is written, covers every runtime
of the project, and answers while nothing is serving traffic. What stays here is the project's own
analytics surface — the same calculation, in the project's own process — and the
``features.analytics`` announcement the console still discovers a project's analytics by. The history
browser that lived beside them is gone: the launcher relay that was its only caller went with the
aggregate, and ``/api/host/inspect/tables`` answers it now.

**One scan, one response.** Conversations, turns, calls, events and annotations are read from one
snapshot. Costs, tokens, messages and duration are calculated once at turn grain, then folded to
conversation and project totals.

**No time window parameter, on purpose.** A window is where a rollup API quietly goes wrong: filter
conversations by their start date and turns by their activity date, and the two numbers in one
payload answer different questions — so a coverage rate built on them is nonsense. A pivot UI already
filters on a real timestamp column, correctly, client-side. Handing it every row and letting it do
that removes the whole class of mistake instead of documenting it.

**The summary is computed over the full scan, not over the rows returned.** That is the reason it is
here at all rather than derived in the browser: ``limit`` can truncate the table, and a coverage rate
computed from truncated rows would silently describe a sample as if it were the population. If the
deadline or client cancellation stops the scan itself, ``summary.complete`` is false and no population
denominator is emitted.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from rb2.ext.http import database, launcher_only

from .access import require_launcher_read
from .conversations import label_column
from .dataset_router import dataset_router
from .datasets import Dataset, LayoutImport
from .pulse import pulse_payload
from .query import QueryRequest, generate_query
from .readiness import InsightsLayout
from .scan import ScanResult, scan

logger = logging.getLogger("serve")

#: Fact rows returned when the caller names no limit.
DEFAULT_LIMIT = 10_000

#: The most any one request may ask for across all six returned tables.
MAX_LIMIT = 100_000

#: Wall-clock bound on the scan. redb has no ``statement_timeout``, and the constitution requires a
#: batch or aggregation job to have a deterministic teardown path, so the job carries its own.
DEADLINE_SECONDS = 10.0


@dataclass
class AgentScope:
    agents: list[str] = field(default_factory=list)

    def adopt(self, app: Any) -> None:
        self.agents = sorted(app.agents())


def _payload(result: ScanResult, agents: list[str], limit: int) -> dict[str, Any]:
    """The response body. Every table comes from one project snapshot."""
    label_columns = [label_column(dimension) for dimension in result.dimensions]
    return {
        # What the rows cover, so the panel states its scope instead of implying one. `truncated`
        # matters most: a capped table that does not say so reads as the whole population.
        "scope": {
            "all_tenants": True,
            "agents": agents,
            "limit": limit,
            "deadline_seconds": DEADLINE_SECONDS,
        },
        "stats": result.stats.as_dict(),
        # Computed over every conversation the scan saw, not over the rows below — see the module
        # docstring.
        "summary": result.summary,
        "totals": result.totals,
        # The dimension column set, so the panel can offer them as pivot fields without inferring
        # the schema from whichever row happened to arrive first.
        "dimensions": list(result.dimensions),
        "label_columns": label_columns,
        # One row per conversation: every measure additive, each dimension's primary label a column.
        "conversations": [fact.as_row(dimensions=result.dimensions) for fact in result.conversations],
        # One row per turn: reported and billed usage, messages, cost and duration share one grain.
        "turns": [fact.as_row() for fact in result.turns],
        # One row per (conversation, dimension, label, role): multi-label, sticky history and drift.
        # Carries no money — see :mod:`.conversations` for why that would triple-count.
        "annotations": [fact.as_row() for fact in result.annotations],
        # One row per sub-agent active in a turn: that it worked, not how often or how it ended.
        "subagents": [fact.as_row() for fact in result.subagents],
        # One row per declared sub-agent run: its outcome and duration (ADR 0251).
        "subagent_runs": [fact.as_row() for fact in result.subagent_runs],
        # One row per (conversation, turn, purpose): model spend split by what each call was for.
        "spend": [fact.as_row() for fact in result.spend],
    }


async def _run_scan(request: Request, scope: AgentScope, limit: int) -> ScanResult:
    """One scan, cancellation-aware, off the event loop.

    Blocking work goes to a worker thread: the scan is CPU-bound msgpack decoding over every row
    the project has, and running it on the event loop would stall every other request on this
    process for its whole duration.
    """
    cancelled = threading.Event()

    async def watch_disconnect() -> None:
        while not cancelled.is_set():
            if await request.is_disconnected():
                cancelled.set()
                return
            await asyncio.sleep(0.1)

    db = database(request)
    watcher = asyncio.create_task(watch_disconnect())
    try:
        result = await asyncio.to_thread(
            scan,
            db,
            agents=scope.agents,
            deadline_seconds=DEADLINE_SECONDS,
            limit=limit,
            cancelled=cancelled.is_set,
        )
    except asyncio.CancelledError:
        cancelled.set()
        raise
    except Exception as exc:  # noqa: BLE001 — surfaced as 503 below, with the cause logged
        logger.exception("project analytics scan failed")
        raise HTTPException(status_code=503, detail="analytics scan failed") from exc
    finally:
        cancelled.set()
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher

    if result.stats.truncated:
        logger.info(
            "project analytics scan truncated: returned %d fact rows, scanned %d of %s conversations",
            result.stats.returned_rows,
            result.stats.scanned_conversations,
            result.stats.total_conversations if result.stats.total_conversations is not None else "unknown",
        )
    return result


def build_router(
    scope: AgentScope,
    *,
    native: bool = True,
    datasets: Sequence[Dataset] = (),
    layout_import: LayoutImport | None = None,
    owners: dict[str, str] | None = None,
    layout: InsightsLayout | None = None,
) -> APIRouter:
    """The analytics routes this configuration enables — and only those.

    ``native`` is the conversation read model (facts and pulse); ``datasets`` the application's own
    (:mod:`.dataset_router`). The query generator serves whichever tables the page has loaded, so it
    exists whenever either does.
    """
    router = APIRouter()
    router.include_router(dataset_router(datasets, layout_import, owners=owners, native=native, layout=layout))

    @router.post("/api/analytics/query", dependencies=[Depends(launcher_only("analytics-query"))])
    async def api_analytics_query(body: QueryRequest) -> dict:
        return await generate_query(body)

    if not native:
        return router

    @router.get("/api/analytics/facts", dependencies=[Depends(require_launcher_read)])
    async def api_analytics_facts(
        request: Request,
        limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    ) -> dict[str, Any]:
        """Every analytics grain for the launcher-supervised project."""
        result = await _run_scan(request, scope, limit)
        return _payload(result, scope.agents, limit)

    @router.get("/api/analytics/pulse", dependencies=[Depends(require_launcher_read)])
    async def api_analytics_pulse(request: Request) -> dict[str, Any]:
        """The console card's rollup: project totals, last-hour usage series, latest activity.

        Same scan as the facts route — one read model, two grains of the answer — folded to a
        payload small enough to poll. See :mod:`.pulse` for the window semantics.
        """
        result = await _run_scan(request, scope, DEFAULT_LIMIT)
        return pulse_payload(result, now=datetime.now(timezone.utc))

    return router
