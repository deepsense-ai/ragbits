"""A native Stop that reaches a process other than the one running the turn (ADR 0203).

Slack delivers ``agent_session_stopped`` to whichever instance its request reaches. The channel's
registry of active turns (``sessions.py``) is in memory, so on a record store several processes share
— a PostgreSQL schema — the Stop can land where nothing of the thread runs. :class:`StopRelay` carries
it across through the store the processes already share, addressed to a *run*, never to a thread:

- every process running a turn **registers** it (``slack/active_runs``) under a fresh run token for
  as long as it runs, and **unregisters** it — by that token — when it ends;
- the process that received a Stop and found nothing running **addresses** it to the runs registered
  in the thread at that moment (``slack/stop_requests``, keyed by run token), in one transaction — so
  a turn that registers afterwards is never addressed by it, and a Stop for a thread nothing runs in
  is addressed to nobody;
- each running process **watches** only its own run's requests — queued under the run, one row per
  request, so a later Stop never overwrites one still waiting — claims them (deleting them in the read
  that acts on them) and hands each, oldest first, to its own registry, which holds the stopper to the stop policy (only
  the requester, by default) and cancels the bound ``TurnHandle`` exactly as for a Stop delivered
  locally. A refused Stop is claimed too; a later, allowed one is addressed afresh.

Unregistering deletes the run's registration and any request still addressed to it, by the run's own
token, so a late cleanup never touches a successor's. A registration a crashed process left is
addressed in vain and swept with the retry guard.

On a store one process owns (redb, SQLite) nothing is registered, addressed or watched: the local
registry is the whole truth there.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable

from .events import SlackUser, ThreadKey
from .store import ThreadStore

logger = logging.getLogger("serve")

#: How often a running turn looks for a Stop addressed to it from another process.
WATCH_INTERVAL_S = 1.0

#: What a watcher hands a claimed Stop to: the stopper and the stream ids Slack named.
Deliver = Callable[[SlackUser, tuple[str, ...]], "Awaitable[object] | object"]


class StopRelay:
    """Registers runs, addresses Stops to them, and watches one's own (see the module docstring)."""

    def __init__(self, store: ThreadStore, *, interval_s: float = WATCH_INTERVAL_S) -> None:
        self.store = store
        self.interval_s = interval_s

    @property
    def enabled(self) -> bool:
        """Whether a Stop can reach a process other than the one running its turn at all."""
        return bool(getattr(self.store.db, "shared_across_processes", False))

    async def register(self, thread: ThreadKey, requester: SlackUser) -> str | None:
        """Register a turn about to run in ``thread``; its run token, or ``None`` where nothing is
        relayed."""
        if not self.enabled:
            return None
        return await self.store.register_run(
            thread.team_id, thread.channel_id, thread.thread_ts, requester=(requester.team_id, requester.user_id)
        )

    async def unregister(self, thread: ThreadKey, run: str | None) -> None:
        if run is not None:
            await self.store.unregister_run(thread.team_id, thread.channel_id, thread.thread_ts, run)

    async def publish(self, thread: ThreadKey, by: SlackUser, *, streaming_ts: tuple[str, ...] = ()) -> int:
        """Address a Stop nothing here could act on to the runs registered in ``thread`` right now;
        how many it reached — ``0`` where nothing runs anywhere, or nothing is relayed."""
        if not self.enabled:
            return 0
        reached = await self.store.address_stop(
            thread.team_id,
            thread.channel_id,
            thread.thread_ts,
            by=(by.team_id, by.user_id),
            streaming_ts=streaming_ts,
        )
        if reached:
            logger.info("Slack: stop for %s relayed to %d run(s)", thread.channel_id, reached)
        return reached

    async def watch(self, thread: ThreadKey, run: str | None, deliver: Deliver) -> None:
        """While the caller's run is registered (cancel this to stop watching), hand every Stop
        addressed to ``run`` to ``deliver``. Returns at once where nothing is relayed."""
        if run is None:
            return
        while True:
            await asyncio.sleep(self.interval_s)
            try:
                rows = await self.store.take_stops(thread.team_id, thread.channel_id, thread.thread_ts, run)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("Slack: reading relayed stops for %s failed", thread.channel_id, exc_info=True)
                continue
            # Every request, oldest first: a refused one is answered and the next is still heard.
            for row in rows:
                outcome = deliver(SlackUser(row["by_team"], row["by_user"]), tuple(row.get("streaming_ts") or ()))
                if inspect.isawaitable(outcome):
                    await outcome


__all__ = ["WATCH_INTERVAL_S", "StopRelay"]
