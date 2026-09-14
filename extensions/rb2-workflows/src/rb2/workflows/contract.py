"""A contract check an application runs against its own storage adapters.

The in-memory adapters satisfy the protocols trivially; an adapter over a shared database is where
the terminal-state rule can silently break (a read-then-write instead of one conditional
statement). Call :func:`verify_run_history` from the application's test suite with two adapter
objects over the **same** store — two instances' view of it — or the same object twice::

    async def test_run_history_contract(database):
        await verify_run_history(SqlRunHistory(database), SqlRunHistory(database))
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from .model import WorkflowRun
from .stores import WorkflowRunHistory


async def verify_run_history(first: WorkflowRunHistory, second: WorkflowRunHistory | None = None) -> None:
    """Raise ``AssertionError`` when the adapter lets a stale write replace a terminal run."""
    other = second or first
    started = datetime.now(timezone.utc)
    queued = WorkflowRun(
        id=uuid.uuid4().hex, workflow_id="contract-check", status="queued", handle="h", started_at=started
    )
    await first.add(queued)

    running = await other.advance(queued.model_copy(update={"status": "running", "summary": "1/2"}))
    assert running.status == "running", "a non-terminal run must accept an update"

    cancelled = await first.advance(running.model_copy(update={"status": "cancelled", "finished_at": started}))
    assert cancelled.status == "cancelled", "a non-terminal run must accept its terminal update"

    # The stale caller: read `running` before the cancel, writes after it — from the other instance.
    stale = await other.advance(running.model_copy(update={"summary": "2/2"}))
    assert stale.status == "cancelled", "a stale non-terminal write replaced a terminal run"
    late = await other.advance(running.model_copy(update={"status": "success", "summary": "done"}))
    assert (late.status, late.summary) == ("cancelled", cancelled.summary), "a second terminal write replaced the first"

    stored = await first.get("contract-check", queued.id)
    assert stored is not None and stored.status == "cancelled", "get() does not return the terminal run"
    assert [run.id for run in await other.recent("contract-check", 5)][:1] == [queued.id]
    assert queued.id in {run.id for run in await other.started_since(started)}
