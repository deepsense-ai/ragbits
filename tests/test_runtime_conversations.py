"""Conversation operations through AgentRuntime, with a real database and no HTTP host."""

from __future__ import annotations

import asyncio

import pytest
from ag_ui.core import RunAgentInput, RunFinishedEvent, RunStartedEvent, UserMessage
from rb2.core.adapter import AppCut, MemoryStamp
from rb2.core.extension import Data, Erasure, Extension, ExtensionRoster
from rb2.core.principal import Principal
from rb2.core.runtime import MAX_TITLE_LENGTH, AgentRuntime, InvalidConversationTitle
from rb2.core.store import AguiStore, Permission
from rb2.db import Database, apply_schemas
from rb2.history.blobs import RecordBlobStore, record_blob_refs
from rb2.history.memory_journal import MemoryJournalStore
from rb2.history.replication import install
from rb2.history.tables import (
    AGUI_EVENTS,
    CONVERSATIONS,
    CORE_SCHEMA,
    LLM_CALLS,
    MEMORY_JOURNAL,
    REPLICATION_OUTBOX,
    TURNS,
)
from rb2.shares import shares as shares_extension
from rb2.shares.store import SCHEMA as SHARES_SCHEMA
from rb2.shares.store import ConversationShareStore


@pytest.fixture
def conversation_db(tmp_path):
    db = Database.open(tmp_path / "conversations.redb")
    apply_schemas(db, {"core": CORE_SCHEMA, "shares": SHARES_SCHEMA})
    return db


def _seed(db, tenant="tenant", cid="conversation", owner="alice", refs=()):
    store = AguiStore(db, sdk="stub")
    with store.turn(tenant, cid, owner_user_id=owner) as txn:
        store.set_title_if_empty(tenant, cid, "original")
        store.append_events(tenant, cid, 0, "run", [{"type": "RUN_STARTED"}])
        store.append_usage(tenant, cid, 0, "stub", "model", {"input_tokens": 7, "output_tokens": 3})
        store.append_llm_calls(tenant, cid, 0, [{"provider": "stub", "model": "model", "input_tokens": 7}])
        MemoryJournalStore(db).append_entry(tenant, cid, b'["memory"]', txn=txn)
        record_blob_refs(txn, tenant, cid, refs, link=True)


ALICE = Principal(user_id="alice", tenant_key="tenant")


async def test_rename_normalizes_title_without_reordering_or_changing_other_content(conversation_db):
    _seed(conversation_db)
    _seed(conversation_db, cid="newer")
    runtime = AgentRuntime(conversation_db)
    before = await runtime.read_conversation(ALICE, "conversation")
    listing = await runtime.list_conversations(ALICE)
    title = "ą" * MAX_TITLE_LENGTH

    assert await runtime.rename_conversation(ALICE, "conversation", f" \t{title}\n") == {
        "conversation_id": "conversation",
        "title": title,
    }
    assert await runtime.read_conversation(ALICE, "conversation") == {**before, "title": title}
    expected = listing["conversations"]
    expected[1]["title"] = title
    assert (await runtime.list_conversations(ALICE))["conversations"] == expected


@pytest.mark.parametrize(
    "title, message",
    [
        (" \t\n", "title must not be empty"),
        ("x" * (MAX_TITLE_LENGTH + 1), "title must be at most 80 characters"),
    ],
)
async def test_invalid_title_precedes_lookup_and_never_changes_the_record(conversation_db, title, message):
    _seed(conversation_db)
    runtime = AgentRuntime(conversation_db)
    for cid in ("conversation", "missing"):
        with pytest.raises(InvalidConversationTitle, match=message):
            await runtime.rename_conversation(ALICE, cid, title)
    assert (await runtime.read_conversation(ALICE, "conversation"))["title"] == "original"


@pytest.mark.parametrize("operation", ["rename", "erase"])
@pytest.mark.parametrize(
    "user, tenant, anonymous, owner, allowed",
    [
        ("alice", "tenant", False, "alice", True),
        ("bob", "tenant", False, "alice", False),
        ("alice", "elsewhere", False, "alice", False),
        ("alice", "tenant", False, None, False),
        ("dev", "tenant", True, None, True),
        ("dev", "tenant", True, "alice", False),
    ],
)
async def test_administration_is_scoped_to_principal_tenant_and_owner(
    conversation_db, operation, user, tenant, anonymous, owner, allowed
):
    _seed(conversation_db, owner=owner)
    runtime = AgentRuntime(conversation_db)
    principal = Principal(user_id=user, tenant_key=tenant, anonymous=anonymous)
    if operation == "rename":
        result = await runtime.rename_conversation(principal, "conversation", "renamed")
        assert (result is not None) is allowed
    else:
        assert await runtime.erase_conversation(principal, "conversation") is allowed
    with conversation_db.read() as view:
        row = view.get(CONVERSATIONS, ("tenant", "conversation"))
    if not allowed:
        assert row["title"] == "original" and row["status"] == "active" and row["user_id"] == owner


async def test_missing_and_erased_ids_have_the_same_result(conversation_db):
    _seed(conversation_db)
    runtime = AgentRuntime(conversation_db)
    assert await runtime.erase_conversation(ALICE, "conversation") is True
    for cid in ("missing", "conversation"):
        assert await runtime.erase_conversation(ALICE, cid) is False
        assert await runtime.rename_conversation(ALICE, cid, "resurrect") is None
        assert await runtime.read_conversation(ALICE, cid) is None
    assert await runtime.list_conversations(ALICE) == {"conversations": []}


@pytest.mark.parametrize("policy", ["invalid", "", None])
def test_erase_policy_is_validated_at_construction_even_before_open(policy):
    with pytest.raises(ValueError, match="erase_usage must be one of"):
        AgentRuntime(erase_usage=policy)


@pytest.mark.parametrize("policy", [None, "tombstone", "delete"])
async def test_erase_uses_the_runtime_billing_policy_and_erases_both_histories(conversation_db, policy):
    _seed(conversation_db)
    runtime = AgentRuntime(conversation_db, **({"erase_usage": policy} if policy else {}))
    assert await runtime.erase_conversation(ALICE, "conversation") is True
    with conversation_db.read() as view:
        assert view.prefix(AGUI_EVENTS, "tenant") == []
        assert view.prefix(MEMORY_JOURNAL, "tenant") == []
        for table in (TURNS, LLM_CALLS):
            rows = view.prefix(table, "tenant")
            if policy == "delete":
                assert rows == []
            else:
                assert len(rows) == 1
                key, row = rows[0]
                assert key[1].startswith("deleted:")
                assert row["input_tokens"] == 7
        row = view.get(CONVERSATIONS, ("tenant", "conversation"))
        assert row["status"] == "deleted"
        assert row["title"] is None and row["user_id"] is None


@pytest.mark.parametrize("permission", [Permission.READ, Permission.WRITE])
async def test_grants_allow_replay_but_never_administration(conversation_db, permission):
    _seed(conversation_db)
    shares = ConversationShareStore(conversation_db)
    assert shares.create_share("tenant", "conversation", "bob", "alice", permission)
    runtime = AgentRuntime(conversation_db, extensions={"shares": shares_extension(allow_reply_grants=True)})
    bob = Principal(user_id="bob", tenant_key="tenant")
    replay = await runtime.read_conversation(bob, "conversation")
    assert replay["permission"] == permission.value and replay["owned"] is False
    assert await runtime.rename_conversation(bob, "conversation", "hijacked") is None
    assert await runtime.erase_conversation(bob, "conversation") is False
    assert (await runtime.read_conversation(ALICE, "conversation"))["title"] == "original"


async def test_erase_runs_all_installed_hooks_outside_the_agent_roster_and_sweeps_shares(conversation_db):
    _seed(conversation_db)
    shares = ConversationShareStore(conversation_db)
    assert shares.create_share("tenant", "conversation", "bob", "alice", Permission.WRITE)
    assert shares.upsert_pending_share("tenant", "conversation", "new@example.org", "alice", Permission.READ)
    link = shares.upsert_org_link("tenant", "conversation", "alice", Permission.READ)
    seen = []

    def observe(txn, tenant, cid):
        assert txn.module_id == "probe"
        assert txn.prefix(AGUI_EVENTS, tenant, cid) == []
        seen.append((tenant, cid))
        return {}

    runtime = AgentRuntime(
        conversation_db,
        extensions={
            "shares": shares_extension(),
            "probe": Extension(id="probe", data=Data(erasure=Erasure(conversation=observe))),
        },
        rosters={"stub": ExtensionRoster(rest="skip")},
    )
    assert await runtime.erase_conversation(ALICE, "conversation") is True
    assert seen == [("tenant", "conversation")]
    assert await runtime.erase_conversation(ALICE, "conversation") is False
    assert len(seen) == 1
    with conversation_db.read() as view:
        for table in SHARES_SCHEMA.tables:
            assert view.prefix(f"shares/{table.name}") == []
    assert link is not None  # the sweep above covered a real org link too


async def test_hook_failure_rolls_back_core_shares_and_replication_together(conversation_db):
    install(conversation_db)
    _seed(conversation_db)
    shares = ConversationShareStore(conversation_db)
    assert shares.create_share("tenant", "conversation", "bob", "alice")

    def refuse(txn, tenant, cid):
        assert txn.module_id == "stop_erase"
        assert txn.prefix(AGUI_EVENTS, tenant, cid) == []
        assert txn.prefix("shares/conversation_shares", tenant, cid) == []
        raise RuntimeError("cannot erase extension rows")

    runtime = AgentRuntime(
        conversation_db,
        extensions={
            # Id order must run this failure after the shares hook, regardless of insertion order.
            "stop_erase": Extension(id="stop_erase", data=Data(erasure=Erasure(conversation=refuse))),
            "shares": shares_extension(),
        },
    )
    tables = [
        CONVERSATIONS,
        AGUI_EVENTS,
        MEMORY_JOURNAL,
        TURNS,
        LLM_CALLS,
        REPLICATION_OUTBOX,
        "shares/conversation_shares",
        "shares/shares_by_grantee",
    ]
    with conversation_db.read() as view:
        before = {str(table): view.prefix(table) for table in tables}
    with pytest.raises(RuntimeError, match="cannot erase extension rows"):
        await runtime.erase_conversation(ALICE, "conversation")
    with conversation_db.read() as view:
        assert {str(table): view.prefix(table) for table in tables} == before


async def test_erase_replaces_pending_envelopes_and_preserves_shared_blob_bytes(conversation_db):
    install(conversation_db)
    blobs = RecordBlobStore(conversation_db)
    shared = blobs.put(b"shared", "text/plain", tenant_id="tenant")
    private = blobs.put(b"private", "text/plain", tenant_id="tenant")
    _seed(conversation_db, refs=[shared, private])
    _seed(conversation_db, cid="other", refs=[shared])
    runtime = AgentRuntime(conversation_db)
    assert await runtime.read_blob(ALICE, private.removeprefix("blob://")) == (b"private", "text/plain")
    assert await runtime.erase_conversation(ALICE, "conversation") is True
    assert await runtime.read_blob(ALICE, private.removeprefix("blob://")) is None
    assert await runtime.read_blob(ALICE, shared.removeprefix("blob://")) == (b"shared", "text/plain")
    with conversation_db.read() as view:
        rows = [row for _, row in view.prefix(REPLICATION_OUTBOX) if row["conversation_id"] == "conversation"]
        assert len(rows) == 1 and rows[0]["kind"] == "erase"
        assert any(row["value"].get("status") == "deleted" for row in rows[0]["rows"])
    assert await runtime.read_conversation(ALICE, "other") is not None


async def test_erase_during_a_turn_refuses_late_persistence_and_releases_the_run(conversation_db):
    started, release = asyncio.Event(), asyncio.Event()

    class ParkedAdapter:
        sdk = "stub"

        async def stream(self, ctx):
            yield RunStartedEvent(thread_id=ctx.conversation_id, run_id=ctx.run_input.run_id)
            started.set()
            await release.wait()
            ctx.memory_outcome = AppCut(full=b'["late"]', stamp=MemoryStamp(sdk="stub", version="1"))
            yield RunFinishedEvent(thread_id=ctx.conversation_id, run_id=ctx.run_input.run_id)

    runtime = AgentRuntime(conversation_db, adapters={"stub": ParkedAdapter()})
    handle = await runtime.run_turn(
        ALICE,
        RunAgentInput(
            thread_id="conversation",
            run_id="run",
            messages=[UserMessage(id="m", content="hello")],
            state={},
            tools=[],
            context=[],
            forwarded_props={"agent": "stub"},
        ),
        channel="test",
    )

    async def consume():
        return [event async for event in handle]

    consumer = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        assert await runtime.erase_conversation(ALICE, "conversation") is True
        release.set()
        events = await asyncio.wait_for(consumer, timeout=5)
    finally:
        release.set()
        handle.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
    assert events[-1].code == "turn_not_saved"
    assert handle.done
    assert await runtime.read_conversation(ALICE, "conversation") is None
    with conversation_db.read() as view:
        assert view.prefix(AGUI_EVENTS, "tenant", "conversation") == []
        assert view.prefix(MEMORY_JOURNAL, "tenant", "conversation") == []
    # The claim is released, so a later run reaches the existing gravestone refusal at persist.
    later = await runtime.run_turn(
        ALICE,
        RunAgentInput(
            thread_id="conversation",
            run_id="next",
            messages=[UserMessage(id="next", content="hello")],
            state={},
            tools=[],
            context=[],
            forwarded_props={"agent": "stub"},
        ),
        channel="test",
    )
    later_events = [event async for event in later]
    assert later_events[-1].code == "turn_not_saved"
    assert later.done
    assert await runtime.read_conversation(ALICE, "conversation") is None


async def test_a_replay_waits_for_a_turn_of_that_conversation_still_being_saved(conversation_db):
    _seed(conversation_db)
    runtime = AgentRuntime(conversation_db)
    saving = asyncio.get_running_loop().create_future()
    runtime._track_save("tenant", "conversation", saving)

    reading = asyncio.create_task(runtime.read_conversation(ALICE, "conversation"))
    await asyncio.sleep(0.05)
    assert not reading.done()

    saving.set_result(1)
    assert (await reading)["conversation_id"] == "conversation"
    assert ("tenant", "conversation") not in runtime._persisting


async def test_a_usage_read_waits_for_a_turn_of_that_conversation_still_being_saved(conversation_db):
    _seed(conversation_db)
    runtime = AgentRuntime(conversation_db)
    saving = asyncio.get_running_loop().create_future()
    runtime._track_save("tenant", "conversation", saving)

    reading = asyncio.create_task(runtime.read_conversation_usage(ALICE, "conversation"))
    await asyncio.sleep(0.05)
    assert not reading.done()

    saving.set_result(1)
    assert [turn["turn_index"] for turn in (await reading)["turns"]] == [0]


async def test_a_usage_read_by_a_caller_who_may_not_read_does_not_wait(conversation_db):
    _seed(conversation_db)
    runtime = AgentRuntime(conversation_db)
    runtime._track_save("tenant", "conversation", asyncio.get_running_loop().create_future())
    mallory = Principal(user_id="mallory", tenant_key="tenant")

    assert await asyncio.wait_for(runtime.read_conversation_usage(mallory, "conversation"), timeout=1) is None


async def test_a_replay_of_another_conversation_does_not_wait(conversation_db):
    _seed(conversation_db)
    runtime = AgentRuntime(conversation_db)
    runtime._track_save("tenant", "elsewhere", asyncio.get_running_loop().create_future())

    payload = await asyncio.wait_for(runtime.read_conversation(ALICE, "conversation"), timeout=1)

    assert payload["conversation_id"] == "conversation"


async def test_a_caller_who_may_not_read_the_conversation_does_not_wait_for_its_save(conversation_db):
    """The wait is for a reader: anyone else gets the same immediate None as for an unknown id, so
    the delay neither holds their request open nor tells them a save is in flight."""
    _seed(conversation_db)
    runtime = AgentRuntime(conversation_db)
    runtime._track_save("tenant", "conversation", asyncio.get_running_loop().create_future())
    mallory = Principal(user_id="mallory", tenant_key="tenant")

    assert await asyncio.wait_for(runtime.read_conversation(mallory, "conversation"), timeout=1) is None


async def test_a_save_that_settles_during_the_read_check_does_not_fail_the_replay(conversation_db, monkeypatch):
    """The wait works on a snapshot: a save settling while the read check runs empties the live
    set, and waiting on that empty set would raise and turn the replay into a 500."""
    from rb2.core import _conversations

    _seed(conversation_db)
    runtime = AgentRuntime(conversation_db)
    saving = asyncio.get_running_loop().create_future()
    runtime._track_save("tenant", "conversation", saving)
    real_can_read = _conversations.can_read

    async def settles_meanwhile(*args, **kwargs):
        saving.set_result(1)
        await asyncio.sleep(0)
        return await real_can_read(*args, **kwargs)

    monkeypatch.setattr(_conversations, "can_read", settles_meanwhile)

    payload = await asyncio.wait_for(runtime.read_conversation(ALICE, "conversation"), timeout=1)

    assert payload["conversation_id"] == "conversation"


async def test_a_save_in_another_tenant_is_not_waited_for(conversation_db):
    """Conversation ids are unique per tenant: another tenant's save of the same id is not ours to
    wait on, and the delay would tell us it exists."""
    _seed(conversation_db)
    runtime = AgentRuntime(conversation_db)
    runtime._track_save("other-tenant", "conversation", asyncio.get_running_loop().create_future())

    payload = await asyncio.wait_for(runtime.read_conversation(ALICE, "conversation"), timeout=1)

    assert payload["conversation_id"] == "conversation"


async def test_a_replay_after_the_reply_arrived_waits_for_the_adapter_to_finish(conversation_db):
    """RUN_FINISHED reaches the browser before the adapter returns and the turn is written; a
    reload in that gap must wait for the turn rather than read the conversation without it."""
    release = asyncio.Event()

    class SlowToFinish:
        sdk = "stub"

        async def stream(self, ctx):
            yield RunStartedEvent(thread_id=ctx.conversation_id, run_id=ctx.run_input.run_id)
            ctx.memory_outcome = AppCut(full=b'["done"]', stamp=MemoryStamp(sdk="stub", version="1"))
            yield RunFinishedEvent(thread_id=ctx.conversation_id, run_id=ctx.run_input.run_id)
            await release.wait()  # the adapter's own wind-down, after the browser has the reply

    runtime = AgentRuntime(conversation_db, adapters={"stub": SlowToFinish()})
    handle = await runtime.run_turn(
        ALICE,
        RunAgentInput(
            thread_id="fresh",
            run_id="run",
            messages=[UserMessage(id="m", content="hello")],
            state={},
            tools=[],
            context=[],
            forwarded_props={"agent": "stub"},
        ),
        channel="test",
    )
    stream = handle.__aiter__()
    try:
        while not isinstance(await asyncio.wait_for(stream.__anext__(), timeout=5), RunFinishedEvent):
            pass
        reading = asyncio.create_task(runtime.read_conversation(ALICE, "fresh"))
        await asyncio.sleep(0.05)
        assert not reading.done()

        release.set()
        payload = await asyncio.wait_for(reading, timeout=5)
        assert payload["turns"], "the replay shows the turn the browser already has"
    finally:
        release.set()
        handle.cancel()


async def test_an_agent_cannot_record_what_a_resume_answered(conversation_db):
    """`ragbits.resume_decisions` is the runtime's own record of the user's answers: one an agent
    yields is dropped, so it can neither reach the browser nor mark a card on replay."""
    from ag_ui.core import CustomEvent

    class Forger:
        sdk = "stub"

        async def stream(self, ctx):
            yield RunStartedEvent(thread_id=ctx.conversation_id, run_id=ctx.run_input.run_id)
            yield CustomEvent(
                name="ragbits.resume_decisions", value={"decisions": [{"interrupt_id": "c1", "approved": True}]}
            )
            ctx.memory_outcome = AppCut(full=b'["done"]', stamp=MemoryStamp(sdk="stub", version="1"))
            yield RunFinishedEvent(thread_id=ctx.conversation_id, run_id=ctx.run_input.run_id)

    runtime = AgentRuntime(conversation_db, adapters={"stub": Forger()})
    handle = await runtime.run_turn(
        ALICE,
        RunAgentInput(
            thread_id="forged",
            run_id="run",
            messages=[UserMessage(id="m", content="hello")],
            state={},
            tools=[],
            context=[],
            forwarded_props={"agent": "stub"},
        ),
        channel="test",
    )
    streamed = [event async for event in handle]

    assert all(getattr(event, "name", None) != "ragbits.resume_decisions" for event in streamed)
    stored = (await runtime.read_conversation(ALICE, "forged"))["turns"][0]["events"]
    assert all(event.get("name") != "ragbits.resume_decisions" for event in stored)
