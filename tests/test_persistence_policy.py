"""Redaction preparation precedes all durable turn content, without holding a writer."""

import asyncio
import json
import threading

import pytest
from ag_ui.core import RunAgentInput, RunFinishedEvent, RunStartedEvent, TextMessageContentEvent, UserMessage
from rb2.core.adapter import AppCut, MemoryStamp, TurnContext
from rb2.core.extension import Extension, Turn
from rb2.core.hooks import TurnHooks
from rb2.core.persistence import TurnRecord, apply_record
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

    def __init__(self, live=None):
        self.live = live

    async def stream(self, ctx):
        ctx.extras["probe"] = {"text": "private state"}
        if self.live is not None:
            ctx.extras["live"] = self.live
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
    def __init__(self, live=None):
        self.live = live

    def in_commit(self, ctx, txn, turn_index):
        if self.live is not None:
            assert ctx.extras["live"] is self.live
        txn.put("probe/state", (ctx.tenant_id,), ctx.extras["probe"])


async def begin(db, policy, *, live=None, **runtime_options):
    install(db)
    runtime = AgentRuntime(
        db,
        adapters={"stub": ReplyAdapter(live)},
        persistence_policy=policy,
        **runtime_options,
        extensions={"probe": Extension(id="probe", turn=Turn(hooks=StateHooks(live)))},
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


async def test_deferred_title_waits_for_the_transformed_record(db_conn):
    policy = RedactingPolicy(db_conn)
    _, consumer = await begin(db_conn, policy, defer_title=True)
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


async def test_scoped_policy_preserves_live_services_and_redacts_selected_state(db_conn):
    policy = RedactingPolicy(db_conn)
    policy.extension_state_keys = ("probe",)
    _, consumer = await begin(db_conn, policy, live=threading.Lock())
    policy.release.set()
    events = await asyncio.wait_for(consumer, 5)
    assert not any(getattr(event, "type", None) == "RUN_ERROR" for event in events)
    with db_conn.read() as view:
        assert view.get("probe/state", ("tenant",)) == {"text": "masked state"}
        assert "private" not in json.dumps(view.prefix(AGUI_EVENTS), default=str)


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


async def test_policy_defers_the_title_by_default(db_conn):
    """An omitted flag follows the policy: the raw first message never reaches the registry row."""
    policy = RedactingPolicy(db_conn)
    _, consumer = await begin(db_conn, policy)
    with db_conn.read() as view:
        assert not view.get(CONVERSATIONS, ("tenant", "conversation"))["title"]
    policy.release.set()
    await asyncio.wait_for(consumer, 5)
    with db_conn.read() as view:
        assert view.get(CONVERSATIONS, ("tenant", "conversation"))["title"] == "masked title"


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, False),
        ({"persistence_policy": object()}, True),
        ({"persistence_policy": object(), "defer_title": False}, False),
        ({"defer_title": True}, True),
        ({"defer_title": False}, False),
        ({"defer_title": None}, False),
        ({"persistence_policy": object(), "defer_title": None}, True),
    ],
)
def test_defer_title_default_follows_the_policy(options, expected):
    assert AgentRuntime(**options).defer_title is expected


async def test_explicit_false_keeps_the_early_title_under_a_policy(db_conn):
    """An explicit ``defer_title=False`` keeps the early title even with a policy configured."""
    policy = RedactingPolicy(db_conn)
    _, consumer = await begin(db_conn, policy, defer_title=False)
    with db_conn.read() as view:
        assert view.get(CONVERSATIONS, ("tenant", "conversation"))["title"] == "private input"
    policy.release.set()
    await asyncio.wait_for(consumer, 5)
    with db_conn.read() as view:
        # The early title stays: the policy's title is a late, idempotent no-op on a set title.
        assert view.get(CONVERSATIONS, ("tenant", "conversation"))["title"] == "private input"
        assert "private" not in json.dumps(view.prefix(AGUI_EVENTS), default=str)


async def test_deferred_title_without_a_policy_lands_in_the_final_transaction(db_conn):
    install(db_conn)
    runtime = AgentRuntime(db_conn, adapters={"stub": ReplyAdapter()}, defer_title=True)
    handle = await runtime.run_turn(
        Principal(user_id="alice", tenant_key="tenant"),
        RunAgentInput(
            thread_id="conversation",
            run_id="run",
            messages=[UserMessage(id="user", content="first words")],
            state={},
            tools=[],
            context=[],
            forwarded_props={},
        ),
        channel="test",
    )
    seen = []
    async for event in handle:
        seen.append(event)
        if isinstance(event, RunStartedEvent):
            with db_conn.read() as view:
                assert not view.get(CONVERSATIONS, ("tenant", "conversation"))["title"]
    with db_conn.read() as view:
        assert view.get(CONVERSATIONS, ("tenant", "conversation"))["title"] == "first words"


def test_apply_record_is_the_one_write_back():
    ctx = TurnContext(tenant_id="tenant", conversation_id="conversation", run_input=None)
    ctx.extras = {"probe": {"text": "private"}}
    ctx.llm_calls = [{"model": "private"}]
    ctx.user_text = "private input"
    events = [{"type": "TEXT_MESSAGE_CONTENT", "messageId": "reply", "delta": "private prose"}]
    usage = {"input_tokens": 1}
    record = TurnRecord(
        events=[{"type": "TEXT_MESSAGE_CONTENT", "messageId": "reply", "delta": "masked reply"}],
        memory=AppCut(full=b'"masked memory"', stamp=MemoryStamp(sdk="stub", version="1")),
        usage={"input_tokens": 2},
        llm_calls=[],
        title="masked title",
        user_text="masked input",
        extension_state={"probe": {"text": "masked"}},
    )
    assert apply_record(record, ctx, events, usage) == "masked title"
    assert events == record.events and usage == {"input_tokens": 2}
    assert ctx.memory_outcome is record.memory
    assert ctx.llm_calls == [] and ctx.extras == {"probe": {"text": "masked"}}
    assert (ctx.usage, ctx.user_text, ctx.assistant_text) == ({"input_tokens": 2}, "masked input", "masked reply")
