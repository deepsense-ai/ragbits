"""Redaction preparation precedes all durable turn content, without holding a writer."""

import asyncio
import json

import pytest
from ag_ui.core import RunAgentInput, RunFinishedEvent, RunStartedEvent, TextMessageContentEvent, UserMessage
from rb2.core.adapter import AppCut, MemoryStamp
from rb2.core.extension import Extension
from rb2.core.hooks import TurnHooks
from rb2.core.persistence import TurnRecord
from rb2.core.principal import Principal
from rb2.core.runtime import AgentRuntime
from rb2.db import Schema, TableSpec, apply_schemas
from rb2.history.replication import install
from rb2.history.tables import AGUI_EVENTS, CONVERSATIONS, CORE_SCHEMA, MEMORY_JOURNAL, REPLICATION_OUTBOX


@pytest.fixture
def db_conn(storage_db):
    apply_schemas(storage_db, {"core": CORE_SCHEMA, "probe": Schema(1, [TableSpec("state", ("tenant",))])})
    return storage_db


class ReplyAdapter:
    sdk = "stub"

    async def stream(self, ctx):
        ctx.extras["probe"] = {"text": "private state"}
        yield RunStartedEvent(thread_id=ctx.conversation_id, run_id=ctx.run_input.run_id)
        yield TextMessageContentEvent(message_id="reply", delta="private prose")
        ctx.memory_outcome = AppCut(full=b'"private memory"', stamp=MemoryStamp(sdk="stub", version="1"))
        yield RunFinishedEvent(thread_id=ctx.conversation_id, run_id=ctx.run_input.run_id)


class RedactingPolicy:
    def __init__(self, db):
        self.db = db
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.fail = False

    async def prepare(self, record):
        # This write would deadlock if the runtime held its writer during preparation.
        await self.db.awrite(lambda tx: tx.put("probe/preparation", ("id",), {}), replicate=False)
        self.started.set()
        await self.release.wait()
        if self.fail:
            raise ValueError("policy rejected content")
        for event in record.events:
            if event.get("delta"):
                event["delta"] = "masked reply"
            if event.get("name") == "ragbits.user_message":
                event["value"]["content"] = "masked input"
        record.extension_state["probe"] = {"text": "masked state"}
        return TurnRecord(
            events=record.events,
            memory=AppCut(full=b'"masked memory"', stamp=MemoryStamp(sdk="stub", version="1")),
            usage=record.usage,
            llm_calls=[],
            title="masked title",
            user_text="masked input",
            extension_state=record.extension_state,
        )


class StateHooks(TurnHooks):
    def in_commit(self, ctx, txn, turn_index):
        txn.put("probe/state", (ctx.tenant_id,), ctx.extras["probe"])


async def begin(db, policy):
    install(db)
    runtime = AgentRuntime(
        db,
        adapters={"stub": ReplyAdapter()},
        persistence_policy=policy,
        extensions={"probe": Extension(id="probe", hooks=StateHooks())},
    )
    handle = await runtime.run_turn(
        Principal(user_id="alice", tenant_key="tenant"),
        RunAgentInput(
            thread_id="conversation",
            run_id="run",
            messages=[UserMessage(id="user", content="private input")],
            state={},
            tools=[],
            context=[],
            forwarded_props={},
        ),
        channel="test",
    )

    async def consume():
        return [event async for event in handle]

    consumer = asyncio.create_task(consume())
    await asyncio.wait_for(policy.started.wait(), 5)
    return handle, consumer


async def test_policy_defers_title_and_transforms_before_outbox(db_conn):
    policy = RedactingPolicy(db_conn)
    _, consumer = await begin(db_conn, policy)
    with db_conn.read() as view:
        assert not view.get(CONVERSATIONS, ("tenant", "conversation"))["title"]
        assert not view.prefix(AGUI_EVENTS)
        assert "private" not in json.dumps(view.prefix(REPLICATION_OUTBOX), default=str)
    policy.release.set()
    streamed = await asyncio.wait_for(consumer, 5)
    assert any(getattr(event, "delta", None) == "private prose" for event in streamed)
    with db_conn.read() as view:
        assert view.get(CONVERSATIONS, ("tenant", "conversation"))["title"] == "masked title"
        assert view.get("probe/state", ("tenant",)) == {"text": "masked state"}
        for table in (AGUI_EVENTS, MEMORY_JOURNAL, REPLICATION_OUTBOX):
            rows = view.prefix(table)
            assert rows
            assert "private" not in json.dumps(rows, default=str)


async def test_policy_failure_refuses_turn_without_plaintext_fallback(db_conn):
    policy = RedactingPolicy(db_conn)
    policy.fail = True
    _, consumer = await begin(db_conn, policy)
    policy.release.set()
    events = await asyncio.wait_for(consumer, 5)
    assert any(getattr(event, "code", None) == "turn_not_saved" for event in events)
    with db_conn.read() as view:
        assert not view.prefix(AGUI_EVENTS)
        assert not view.prefix(MEMORY_JOURNAL)
        assert "private" not in json.dumps(view.prefix(REPLICATION_OUTBOX), default=str)


async def test_cancel_during_preparation_waits_for_safe_commit(db_conn):
    policy = RedactingPolicy(db_conn)
    handle, consumer = await begin(db_conn, policy)
    handle.cancel()
    await asyncio.sleep(0)
    assert not handle.done
    policy.release.set()
    await asyncio.wait_for(consumer, 5)
    with db_conn.read() as view:
        assert view.prefix(AGUI_EVENTS)
        assert "private" not in json.dumps(view.prefix(REPLICATION_OUTBOX), default=str)
