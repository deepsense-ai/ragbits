"""The eviction sweep: keeps an instance slim once the aggregate holds the record (@nb/adr/0032).

With an aggregate configured, every turn replicates and the instance's own file is a cache of
what it wrote. How much of that cache to keep is **the knob** @nb/adr/0032 names — instance disk
against dependence on the aggregate:

- ``RAGBITS_EVICTION_IDLE_DAYS`` unset (the default) — **never evict**. Today's behaviour: the
  instance serves every conversation it ever wrote from its own disk and the aggregate is never
  on its read path; the file grows.
- ``RAGBITS_EVICTION_IDLE_DAYS=N`` — evict the replay rows of a conversation idle for ``N`` days
  (fractional allowed; ``0`` evicts as soon as acknowledged). The lower the number, the slimmer
  the instance and the more often a sidebar click reads from the aggregate.

Whatever the number, a conversation goes only **after acknowledgement**: the sweep is
:func:`~.retention.evict_conversation` per idle conversation, which skips one whose envelopes are
still in the outbox, and only the replay class goes (see :mod:`.retention` for why memory and the
conversation row stay). The sweep runs in-process every ``RAGBITS_EVICTION_SWEEP_INTERVAL_S``
(300 s), first right at start — a pod that restarts more often than the interval would otherwise
never evict — as a cancellable task beside the drain (@nb/constitution: nothing runs that cannot
be stopped). It is the one background deletion the framework runs on its own, and it exists only
because the operator set the knob; without an aggregate nothing evicts, whatever the env says.
"""

from __future__ import annotations

import asyncio
import logging

from rb2.db import Database

from .retention import _candidates, evict_conversation

logger = logging.getLogger(__name__)


def evict(db: Database, *, idle_days: float, tenant_id: str | None = None, dry_run: bool = False) -> dict[str, int]:
    """One sweep: every conversation idle past ``idle_days`` through :func:`evict_conversation`.
    Returns a report — candidates, rows removed per table, and how many were skipped because a
    turn revived them or their envelopes have not been acknowledged yet."""
    report = {
        "candidates": 0,
        "evicted": 0,
        "agui_events": 0,
        "messages": 0,
        "conversation_blobs": 0,
        "skipped_active": 0,
        "skipped_unacknowledged": 0,
    }
    due = _candidates(db, idle_days, tenant_id)
    report["candidates"] = len(due)
    if dry_run:
        return report
    for tenant, conversation_id in due:
        counts = evict_conversation(db, tenant, conversation_id, idle_days=idle_days)
        for key, n in counts.items():
            report[key] += n
        if not counts["skipped_active"] and not counts["skipped_unacknowledged"]:
            report["evicted"] += 1
    return report


class EvictionSweep:
    """The background task: :meth:`start` inside the app lifespan, :meth:`stop` on shutdown."""

    def __init__(self, db: Database, *, idle_days: float, interval_s: float) -> None:
        self.db = db
        self.idle_days = idle_days
        self.interval_s = interval_s
        self._task: asyncio.Task | None = None

    def start(self) -> asyncio.Task:
        self._task = asyncio.get_running_loop().create_task(self.run(), name="eviction-sweep")
        return self._task

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    async def run(self) -> None:
        while True:
            try:
                report = await asyncio.to_thread(evict, self.db, idle_days=self.idle_days)
            except Exception:
                logger.exception("eviction sweep failed")
            else:
                if report["evicted"] or report["skipped_unacknowledged"]:
                    logger.info(
                        "eviction: %d conversation(s) evicted (%d events, %d messages, %d blob links), "
                        "%d waiting for acknowledgement",
                        report["evicted"],
                        report["agui_events"],
                        report["messages"],
                        report["conversation_blobs"],
                        report["skipped_unacknowledged"],
                    )
            await asyncio.sleep(self.interval_s)
