"""Run admission and cancellation through the real database-backed runtime."""

import asyncio
import os
import subprocess
import sys

import pytest
from ag_ui.core import RunAgentInput, RunFinishedEvent, RunStartedEvent, UserMessage
from rb2.core.adapter import AppCut, MemoryStamp
from rb2.core.principal import Principal
from rb2.core.runtime import AgentRuntime, ConversationBusy
from rb2.db import Database, apply_schemas
from rb2.history.tables import CORE_SCHEMA


@pytest.fixture
def db(storage_db):
    return storage_db


def request(cid):
    return RunAgentInput(
        thread_id=cid,
        run_id="run",
        messages=[UserMessage(id="user", content="hello")],
        state={},
        tools=[],
        context=[],
        forwarded_props={"agent": "stub"},
    )


async def test_runtime_claim_lives_until_cancelled_producer_finishes(db):
    apply_schemas(db, {"core": CORE_SCHEMA})
    started = asyncio.Event()
    release = asyncio.Event()

    class Adapter:
        sdk = "stub"

        async def stream(self, ctx):
            yield RunStartedEvent(thread_id=ctx.conversation_id, run_id="run")
            started.set()
            await release.wait()
            ctx.memory_outcome = AppCut(full=b"[]", stamp=MemoryStamp(sdk="stub", version="1"))
            yield RunFinishedEvent(thread_id=ctx.conversation_id, run_id="run")

    other_db = (
        Database.open_postgres(os.environ["RAGBITS_TEST_POSTGRES_DSN"], schema=db.path.name)
        if db.path.parts[0] == "postgres"
        else db
    )
    first = AgentRuntime(db, adapters={"stub": Adapter()})
    second = AgentRuntime(other_db, adapters={"stub": Adapter()})
    principal = Principal(user_id="alice", tenant_key="tenant")
    handle = await first.run_turn(principal, request("same"), channel="test")

    async def consume(turn):
        return [event async for event in turn]

    consumer = asyncio.create_task(consume(handle))
    try:
        await asyncio.wait_for(started.wait(), 5)
        with pytest.raises(ConversationBusy):
            await second.run_turn(principal, request("same"), channel="test")
        # A different conversation is independent even while the first is parked.
        other = await second.run_turn(principal, request("different"), channel="test")
        other.cancel()
        await asyncio.gather(other._task, return_exceptions=True)
        assert await asyncio.wait_for(consume(other), 5) == []
        handle.cancel()
        await asyncio.wait_for(consumer, 5)
        release.set()
        resumed = await second.run_turn(principal, request("same"), channel="test")
        await asyncio.wait_for(consume(resumed), 5)
        assert resumed.done
    finally:
        release.set()
        handle.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        if other_db is not db:
            other_db.close()


def test_postgres_other_process_is_refused_until_claim_released(db):
    if db.path.parts[0] != "postgres":
        pytest.skip("redb uses exclusive process file ownership")
    worker = """
import os, sys
from rb2.db import Database
db = Database.open_postgres(os.environ['RAGBITS_TEST_POSTGRES_DSN'], schema=sys.argv[1])
claim = db.try_claim_conversation('tenant', 'conversation')
print('busy' if claim is None else 'acquired')
if claim is not None:
    claim.close()
db.close()
"""
    claim = db.try_claim_conversation("tenant", "conversation")
    assert claim is not None
    try:
        result = subprocess.run(
            [sys.executable, "-c", worker, db.path.name], capture_output=True, text=True, timeout=15
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "busy"
    finally:
        claim.close()
    result = subprocess.run([sys.executable, "-c", worker, db.path.name], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "acquired"


def test_sqlite_second_host_process_is_refused_while_the_owner_runs(db):
    """A local SQLite file has one trusted host owner: another host process cannot even open it,
    so there is nothing to race admission against across processes."""
    from rb2.db.sqlite import SqliteBackend

    if not isinstance(db._native, SqliteBackend):
        pytest.skip("SQLite single-owner file")
    worker = """
import sys
from rb2.db import Database, DatabaseLockedError
try:
    Database.open_sqlite(sys.argv[1])
except DatabaseLockedError:
    print('locked')
else:
    print('acquired')
"""
    claim = db.try_claim_conversation("tenant", "conversation")
    assert claim is not None
    try:
        result = subprocess.run(
            [sys.executable, "-c", worker, str(db.path)], capture_output=True, text=True, timeout=15
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "locked"
    finally:
        claim.close()


async def test_cancelled_admission_releases_late_claim(db, monkeypatch):
    import threading

    started, release, acquired = threading.Event(), threading.Event(), threading.Event()
    original = db.try_claim_conversation

    def delayed(*args):
        started.set()
        assert release.wait(5)
        claim = original(*args)
        acquired.set()
        return claim

    monkeypatch.setattr(db, "try_claim_conversation", delayed)
    task = asyncio.create_task(db.aclaim_conversation("tenant", "conversation"))
    assert await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    assert await asyncio.to_thread(acquired.wait, 5)
    # Wait for the worker result callback, then prove its connection did not strand a lock.
    for _ in range(100):
        await asyncio.sleep(0.01)
        claim = await asyncio.to_thread(original, "tenant", "conversation")
        if claim is not None:
            claim.close()
            break
    else:
        pytest.fail("cancelled admission stranded a claim")
