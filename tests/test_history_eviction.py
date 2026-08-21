"""Eviction sweep tests (@nb/adr/0032): the report of one ``evict`` pass and the ``EvictionSweep``
background task around it.

Runs on the shared embedded-database ``db_conn`` fixture, synthetic rows only. Conversations are
aged the way test_history_retention does — by backdating ``updated_at`` on the registry row — and
"not yet acknowledged" is modelled by parking an envelope naming the conversation in the
replication outbox. The sweep loop is driven by patching ``asyncio.sleep`` so it turns a bounded
number of times.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from datetime import timedelta

import pytest
from rb2.history import eviction
from rb2.history.eviction import EvictionSweep, evict
from rb2.history.tables import (
    AGUI_EVENTS,
    CONVERSATIONS,
    CONVERSATIONS_BY_UPDATED,
    CORE,
    REPLICATION_OUTBOX,
    now_utc,
    to_us,
)
from rb2.serve.store import AguiStore


def _seed_conversation(db_conn, tenant: str, cid: str) -> None:
    """One served turn's worth of replay rows."""
    store = AguiStore(db_conn, sdk="pydantic_ai")
    with store.turn(tenant, cid):
        store.append_events(tenant, cid, 0, "r-0", [{"type": "RUN_STARTED"}, {"type": "RUN_FINISHED"}])


def _age(db_conn, tenant: str, cid: str, days: float) -> None:
    """Backdate last activity, keeping the by-updated index consistent with the row."""
    with db_conn.write_sync(CORE.module_id) as txn:
        row = txn.get(CONVERSATIONS, (tenant, cid))
        txn.delete(CONVERSATIONS_BY_UPDATED, (tenant, to_us(row["updated_at"]), cid))
        row["updated_at"] = now_utc() - timedelta(days=days)
        txn.put(CONVERSATIONS_BY_UPDATED, (tenant, to_us(row["updated_at"]), cid), {})
        txn.put(CONVERSATIONS, (tenant, cid), row)


def _park_in_outbox(db_conn, tenant: str, cid: str) -> int:
    """An envelope of this conversation still waiting for the aggregate's acknowledgement."""
    with db_conn.write_sync(CORE.module_id, replicate=False) as txn:
        last = txn.last(REPLICATION_OUTBOX)
        row_id = max((last[0][0] + 1) if last is not None else 0, to_us(now_utc()))
        txn.put(
            REPLICATION_OUTBOX,
            (row_id,),
            {"turn_id": f"t-{cid}", "kind": "turn", "tenant": tenant, "conversation_id": cid, "rows": []},
        )
    return row_id


def _events(db_conn, tenant: str, cid: str) -> int:
    with db_conn.read() as view:
        return len(view.prefix(AGUI_EVENTS, tenant, cid))


# --- evict -----------------------------------------------------------------------------------


def test_evict_reports_every_outcome(db_conn, tenant):
    _seed_conversation(db_conn, tenant, "idle")
    _seed_conversation(db_conn, tenant, "waiting")
    _seed_conversation(db_conn, tenant, "fresh")
    _age(db_conn, tenant, "idle", days=10)
    _age(db_conn, tenant, "waiting", days=10)
    _park_in_outbox(db_conn, tenant, "waiting")

    report = evict(db_conn, idle_days=7, tenant_id=tenant)

    assert report["candidates"] == 2  # 'fresh' is inside the idle window
    assert report["evicted"] == 1
    assert report["agui_events"] == 2  # only 'idle' gave up its replay rows
    assert report["skipped_unacknowledged"] == 1
    assert report["skipped_active"] == 0
    assert _events(db_conn, tenant, "idle") == 0
    assert _events(db_conn, tenant, "waiting") == 2  # waits for the aggregate
    assert _events(db_conn, tenant, "fresh") == 2


def test_evict_dry_run_counts_candidates_and_touches_nothing(db_conn, tenant):
    _seed_conversation(db_conn, tenant, "idle")
    _age(db_conn, tenant, "idle", days=10)

    report = evict(db_conn, idle_days=7, tenant_id=tenant, dry_run=True)

    assert report["candidates"] == 1
    assert report["evicted"] == 0 and report["agui_events"] == 0
    assert _events(db_conn, tenant, "idle") == 2


def test_evict_counts_a_conversation_revived_between_scan_and_write(db_conn, tenant, monkeypatch):
    """A turn that lands after the candidate scan but before the eviction transaction makes the
    conversation ``skipped_active`` — not evicted, and the rows stay."""
    _seed_conversation(db_conn, tenant, "revived")
    _age(db_conn, tenant, "revived", days=10)

    real_candidates = eviction._candidates

    def scan_then_revive(db, idle_days, tenant_id):
        due = real_candidates(db, idle_days, tenant_id)
        _age(db_conn, tenant, "revived", days=0)  # a turn brings it back inside the window
        return due

    monkeypatch.setattr(eviction, "_candidates", scan_then_revive)
    report = evict(db_conn, idle_days=7, tenant_id=tenant)

    assert report["candidates"] == 1
    assert report["skipped_active"] == 1
    assert report["evicted"] == 0
    assert _events(db_conn, tenant, "revived") == 2


def test_evict_is_tenant_scoped(db_conn, tenant, tenant2):
    _seed_conversation(db_conn, tenant, "idle")
    _seed_conversation(db_conn, tenant2, "idle")
    _age(db_conn, tenant, "idle", days=10)
    _age(db_conn, tenant2, "idle", days=10)

    report = evict(db_conn, idle_days=7, tenant_id=tenant)

    assert report["evicted"] == 1
    assert _events(db_conn, tenant, "idle") == 0
    assert _events(db_conn, tenant2, "idle") == 2  # untouched


# --- EvictionSweep ---------------------------------------------------------------------------


class _StopLoop(BaseException):
    """Raised from the patched sleep to end ``run`` after a bounded number of turns; a
    ``BaseException`` so the loop's ``except Exception`` cannot swallow it."""


@pytest.fixture
def bounded_sleep(monkeypatch):
    """Patch ``asyncio.sleep`` inside the eviction module: record each interval and stop the
    loop after ``turns`` sweeps."""
    slept: list[float] = []
    real_sleep = asyncio.sleep  # the patch lands on the asyncio module itself; keep the original

    def install(turns: int) -> list[float]:
        async def fake_sleep(seconds: float) -> None:
            slept.append(seconds)
            if len(slept) >= turns:
                raise _StopLoop
            await real_sleep(0)

        monkeypatch.setattr(eviction.asyncio, "sleep", fake_sleep)
        return slept

    return install


def test_sweep_init_holds_the_knobs(db_conn):
    sweep = EvictionSweep(db_conn, idle_days=1.5, interval_s=300)
    assert sweep.db is db_conn
    assert sweep.idle_days == 1.5
    assert sweep.interval_s == 300
    assert sweep._task is None


async def test_sweep_start_returns_named_task_and_stop_cancels_it(db_conn, monkeypatch):
    monkeypatch.setattr(eviction, "evict", lambda *a, **k: pytest.fail("sweep must not run before start"))
    sweep = EvictionSweep(db_conn, idle_days=1, interval_s=3600)

    # the sweep is in the task, not the constructor: nothing runs until start
    await asyncio.sleep(0)

    monkeypatch.setattr(eviction, "evict", lambda db, *, idle_days: {"evicted": 0, "skipped_unacknowledged": 0})
    task = sweep.start()
    assert isinstance(task, asyncio.Task)
    assert task.get_name() == "eviction-sweep"
    assert sweep._task is task
    await asyncio.sleep(0.01)  # let it do the first sweep and park on the interval
    assert not task.done()

    await sweep.stop()  # cancels and swallows the CancelledError
    assert task.cancelled()
    assert sweep._task is None

    await sweep.stop()  # idempotent: nothing to cancel the second time


async def test_sweep_runs_immediately_then_waits_the_interval(db_conn, monkeypatch, bounded_sleep):
    """A pod that restarts more often than the interval would otherwise never evict: the first
    sweep happens right at start, *before* the first sleep."""
    calls: list[dict] = []

    def fake_evict(db, *, idle_days):
        calls.append({"db": db, "idle_days": idle_days, "slept_before": len(slept)})
        return {"evicted": 0, "agui_events": 0, "messages": 0, "conversation_blobs": 0, "skipped_unacknowledged": 0}

    monkeypatch.setattr(eviction, "evict", fake_evict)
    slept = bounded_sleep(turns=3)
    sweep = EvictionSweep(db_conn, idle_days=2, interval_s=42)

    with pytest.raises(_StopLoop):
        await sweep.run()

    assert [c["slept_before"] for c in calls] == [0, 1, 2]  # sweep first, then sleep, repeat
    assert all(c["db"] is db_conn and c["idle_days"] == 2 for c in calls)
    assert slept == [42, 42, 42]


async def test_sweep_survives_a_failing_pass(db_conn, monkeypatch, bounded_sleep, caplog):
    attempts = 0

    def flaky_evict(db, *, idle_days):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("database locked")
        return {"evicted": 0, "agui_events": 0, "messages": 0, "conversation_blobs": 0, "skipped_unacknowledged": 0}

    monkeypatch.setattr(eviction, "evict", flaky_evict)
    bounded_sleep(turns=2)
    sweep = EvictionSweep(db_conn, idle_days=1, interval_s=1)

    with caplog.at_level(logging.ERROR, logger="rb2.history.eviction"), pytest.raises(_StopLoop):
        await sweep.run()

    assert attempts == 2  # the loop turned again after the failure
    [record] = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert record.getMessage() == "eviction sweep failed"
    assert record.exc_info is not None and isinstance(record.exc_info[1], RuntimeError)


@pytest.mark.parametrize(
    ("report", "logged"),
    [
        ({"evicted": 0, "skipped_unacknowledged": 0}, False),
        ({"evicted": 2, "skipped_unacknowledged": 0}, True),
        ({"evicted": 0, "skipped_unacknowledged": 1}, True),
    ],
    ids=["quiet-pass", "evicted", "waiting-for-ack"],
)
async def test_sweep_logs_only_when_something_happened(
    db_conn, monkeypatch, bounded_sleep, caplog, report: dict, logged: bool
):
    full = {"agui_events": 4, "messages": 3, "conversation_blobs": 1, **report}
    monkeypatch.setattr(eviction, "evict", lambda db, *, idle_days: full)
    bounded_sleep(turns=1)
    sweep = EvictionSweep(db_conn, idle_days=1, interval_s=1)

    with caplog.at_level(logging.INFO, logger="rb2.history.eviction"), pytest.raises(_StopLoop):
        await sweep.run()

    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    if not logged:
        assert infos == []
    else:
        [message] = infos
        assert message == (
            f"eviction: {report['evicted']} conversation(s) evicted (4 events, 3 messages, 1 blob links), "
            f"{report['skipped_unacknowledged']} waiting for acknowledgement"
        )


async def test_sweep_end_to_end_evicts_idle_rows(db_conn, tenant, bounded_sleep, monkeypatch):
    """The real ``evict`` under the real loop body: one pass, idle rows gone, fresh rows kept.
    The sweep itself is instance-wide; here it is pinned to this test's tenant because the shared
    session database carries other tests' rows (some hand-built without ``updated_at``)."""
    _seed_conversation(db_conn, tenant, "idle")
    _seed_conversation(db_conn, tenant, "fresh")
    _age(db_conn, tenant, "idle", days=3)
    monkeypatch.setattr(eviction, "evict", functools.partial(evict, tenant_id=tenant))
    bounded_sleep(turns=1)

    with pytest.raises(_StopLoop):
        await EvictionSweep(db_conn, idle_days=1, interval_s=1).run()

    assert _events(db_conn, tenant, "idle") == 0
    assert _events(db_conn, tenant, "fresh") == 2
