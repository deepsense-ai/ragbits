"""``MemoryPolicy``: who persists a conversation's agent memory, declared by the adapter.

The policy is read *before* the run and decides two things the app does to prepare a turn — whether
to materialize the memory journal into ``ctx.memory``, and whether to hand the adapter a session
store. Both were previously driven by a duck-typed ``needs_session_store`` attribute that only one
adapter declared, and neither branch had a test; a regression in either was silent.

Conformance is structural, so the default matters as much as the declaration: an adapter that says
nothing must keep the journalled behaviour it already had.
"""

from __future__ import annotations

import pytest
from ag_ui.core import RunFinishedEvent, RunStartedEvent
from fastapi.testclient import TestClient
from rb2.core.adapter import MemoryPolicy, memory_policy_of
from rb2.history.memory_journal import MemoryJournalStore
from rb2.serve.app import build_fastapi_app


class _RecordingAdapter:
    """Records what the app prepared on the context, then ends the run without producing memory."""

    def __init__(self, sdk: str) -> None:
        self.sdk = sdk
        self.seen: list[dict] = []

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        self.seen.append({"memory": ctx.memory, "session_store": ctx.session_store})
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)


class SelfManagedAdapter(_RecordingAdapter):
    memory_policy = MemoryPolicy.SELF_MANAGED


class JournalledAdapter(_RecordingAdapter):
    """Declares nothing — the structural default, and the shape 7 of the 8 shipped adapters have."""


@pytest.fixture
def policy_client(db_conn, tenant, monkeypatch):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    app = build_fastapi_app(
        adapters={"selfmanaged": SelfManagedAdapter("selfmanaged"), "journalled": JournalledAdapter("journalled")},
        db=db_conn,
    )
    with TestClient(app) as client:
        yield client


def _payload(thread_id: str, agent: str, run_id: str = "run-1") -> dict:
    return {
        "threadId": thread_id,
        "runId": run_id,
        "messages": [{"id": "u1", "role": "user", "content": "hello"}],
        "tools": [],
        "context": [],
        "state": None,
        "forwardedProps": {"agent": agent},
    }


def test_policy_resolves_for_every_shipped_adapter():
    """Seven of the eight shipped adapter classes are journalled; only the Claude SDK self-manages."""
    from rb2.adapters.claude.adapter import ClaudeAgentAdapter
    from rb2.adapters.langgraph import LangGraphFunctionAdapter
    from rb2.adapters.openai.adapter import OpenAIAgentAdapter, OpenAIFunctionAdapter
    from rb2.adapters.pydantic.adapter import PydanticAgentAdapter, PydanticFunctionAdapter
    from rb2.adapters.ragbits.adapter import RagbitsAgentAdapter, RagbitsFunctionAdapter
    from rb2.adapters.ragbits.chat_interface import RagbitsChatAdapter

    journalled = (
        LangGraphFunctionAdapter,
        PydanticAgentAdapter,
        PydanticFunctionAdapter,
        OpenAIAgentAdapter,
        OpenAIFunctionAdapter,
        RagbitsAgentAdapter,
        RagbitsFunctionAdapter,
        RagbitsChatAdapter,
    )
    assert [memory_policy_of(cls) for cls in journalled] == [MemoryPolicy.JOURNALLED] * len(journalled)
    assert memory_policy_of(ClaudeAgentAdapter) is MemoryPolicy.SELF_MANAGED


def test_policy_defaults_to_journalled_for_anything_that_does_not_declare_one():
    """The default carries bring-your-own adapters and every stub in this suite, which conform
    structurally and so cannot inherit a Protocol default. A non-``MemoryPolicy`` value degrades to
    the default rather than reaching the app's ``is`` comparisons as an unknown."""

    class Bare:
        sdk = "bare"

    class Garbage:
        sdk = "garbage"
        memory_policy = "self_managed"  # a string, not the enum

    assert memory_policy_of(Bare()) is MemoryPolicy.JOURNALLED
    assert memory_policy_of(Garbage()) is MemoryPolicy.JOURNALLED


def test_self_managed_adapter_gets_a_session_store_and_no_materialized_memory(policy_client):
    policy_client.post("/agui", json=_payload("conv-sm", "selfmanaged"))

    seen = policy_client.app.state.adapters["selfmanaged"].seen
    assert len(seen) == 1
    assert seen[0]["session_store"] is not None  # the SDK writes its own transcript through this
    assert seen[0]["memory"] is None


def test_journalled_adapter_gets_no_session_store(policy_client):
    policy_client.post("/agui", json=_payload("conv-j", "journalled"))

    seen = policy_client.app.state.adapters["journalled"].seen
    assert len(seen) == 1
    assert seen[0]["session_store"] is None


def test_self_managed_turns_never_touch_the_memory_journal(policy_client, monkeypatch):
    """The load-bearing half of the policy: materializing for a self-managed adapter was one empty
    SELECT per turn. Asserting on ``ctx.memory`` alone would pass even if the read still happened,
    so this counts the calls."""
    calls: list[str] = []
    real = MemoryJournalStore.amaterialize

    async def counting(self, tenant_id, conversation_id, *args, **kwargs):
        calls.append(conversation_id)
        return await real(self, tenant_id, conversation_id, *args, **kwargs)

    monkeypatch.setattr(MemoryJournalStore, "amaterialize", counting)

    # Turn one creates the conversation row; the load path only runs when a row already exists, so
    # the second turn of each conversation is the one that would materialize.
    for run, thread, agent in (("r1", "conv-sm2", "selfmanaged"), ("r2", "conv-sm2", "selfmanaged")):
        policy_client.post("/agui", json=_payload(thread, agent, run_id=run))
    assert calls == []

    for run, thread, agent in (("r1", "conv-j2", "journalled"), ("r2", "conv-j2", "journalled")):
        policy_client.post("/agui", json=_payload(thread, agent, run_id=run))
    assert calls == ["conv-j2"]


async def test_an_unharvested_turn_is_recorded_as_such_not_as_a_free_success(db_conn, tenant, monkeypatch):
    """A turn whose result handle never arrived must not commit as a successful, zero-cost turn.

    The reply reached the user and the model call cost real tokens, but nothing could be harvested.
    Left alone the row reads ``status="ok"`` with zeroed counters — indistinguishable from a genuine
    turn that happened to use no tokens. ``cost_usd`` is already honestly NULL (cost comes from
    ``llm_calls``, and this turn has none), so the status is the part that was lying.
    """
    from ag_ui.core import TextMessageContentEvent, TextMessageEndEvent, TextMessageStartEvent
    from rb2.core.adapter import NoMemory, NoMemoryReason
    from rb2.history.tables import TURNS

    class LosesItsHandle:
        """Answers the user, then ends the run without ever harvesting memory or usage."""

        sdk = "loses_handle"

        def stream(self, ctx):
            return self._gen(ctx)

        async def _gen(self, ctx):
            tid, rid = ctx.run_input.thread_id, ctx.run_input.run_id
            yield RunStartedEvent(thread_id=tid, run_id=rid)
            yield TextMessageStartEvent(message_id="m1", role="assistant")
            yield TextMessageContentEvent(message_id="m1", delta="answered anyway")
            yield TextMessageEndEvent(message_id="m1")
            ctx.memory_outcome = NoMemory(reason=NoMemoryReason.NOT_HARVESTED)
            yield RunFinishedEvent(thread_id=tid, run_id=rid)

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    app = build_fastapi_app(adapters={"lost": LosesItsHandle()}, db=db_conn)
    with TestClient(app) as client:
        client.post("/agui", json=_payload("conv-lost", "lost"))

    with db_conn.read() as view:
        rows = [row for _key, row in view.prefix(TURNS, tenant, "conv-lost")]
    assert len(rows) == 1
    assert rows[0]["status"] == "unharvested"  # not "ok"
    assert rows[0]["provider"] is None and rows[0]["model"] is None
