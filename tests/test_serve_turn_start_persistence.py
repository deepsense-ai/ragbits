"""The conversation row is written at turn start, and nothing else moved with it.

The point of this suite is the *boundary*: registering the row early must close the feedback
persist race without dragging any of the turn's other writes forward with it. Each test below pins
one thing that would break if it did — the journal's per-turn delta, the turn index, the refusal
paths that must leave no trace, and the erased-conversation gravestone.

Adapters here read the database from *inside* their own stream, through their own store instances
and fresh read snapshots, which is what makes "before the reply finished" an assertion rather than
a race against a sleep.
"""

from __future__ import annotations

import json

import pytest
import rb2
from ag_ui.core import (
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from fastapi.testclient import TestClient
from rb2.core.adapter import AdapterCut, AppCut, MemoryStamp
from rb2.core.store import AguiStore
from rb2.feedback import FeedbackStore
from rb2.feedback import extension as feedback_extension
from rb2.feedback.store import FEEDBACK
from rb2.history.tables import AGUI_EVENTS, CONVERSATIONS, MEMORY_JOURNAL, TURNS
from rb2.serve.app import build_fastapi_app

#: Stamp for this file's stub adapters — the app records it, nothing asserts on it.
_STUB_STAMP = MemoryStamp(sdk="stub", version="1")


class ProbingAdapter:
    """Streams a reply, and mid-stream inspects the conversation registry through its own store
    instances (fresh MVCC snapshots on the shared database).

    Its own store matters: the request's turn is mid-flight, and the whole question is whether
    the row is *committed* and visible to another caller — which is exactly the position the
    feedback route writes from.
    """

    sdk = "probe"

    def __init__(self, db) -> None:
        self.db = db
        self.row_mid_stream: dict | None = None
        self.rating_accepted_mid_stream: bool | None = None

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        yield TextMessageContentEvent(message_id="m1", delta="hello")

        store = AguiStore(self.db)
        self.row_mid_stream = store.get_conversation(ctx.tenant_id, ctx.conversation_id)
        # The predicate the /api/feedback 404 is decided by. A thumb pressed on this very reply
        # lands here, and used to find nothing to attach itself to.
        self.rating_accepted_mid_stream = FeedbackStore(self.db).upsert_feedback(
            ctx.tenant_id,
            ctx.conversation_id,
            "m1",
            user_id=ctx.principal.user_id if ctx.principal else None,
            rating="up",
            category=None,
            comment=None,
            apply_detail=False,
            allow_null_owner=True,
        )

        yield TextMessageEndEvent(message_id="m1")
        ctx.memory_outcome = AppCut(full=json.dumps([{"turn": 1}]).encode(), stamp=_STUB_STAMP)
        yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)


class DeltaAdapter:
    """The bring-your-own-agent shape: appends one item per turn and cuts its own delta."""

    sdk = "delta"

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        prior = json.loads(ctx.memory) if ctx.memory else []
        turn_items = [{"role": "assistant", "content": f"turn {len(prior)}"}]
        ctx.memory_outcome = AdapterCut(
            full=json.dumps([*prior, *turn_items]).encode(),
            entries=(json.dumps(turn_items).encode(),),
            stamp=MemoryStamp(sdk="delta_family", version=""),
        )
        yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)


@pytest.fixture
def probe(db_conn) -> ProbingAdapter:
    return ProbingAdapter(db_conn)


@pytest.fixture
def client(db_conn, tenant, monkeypatch, probe):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    app = (
        rb2.create_app()
        .set_uploads()
        .fastapi(
            adapters={"probe": probe, "delta": DeltaAdapter()},
            db=db_conn,
            extensions={"feedback": feedback_extension()},
        )
    )
    with TestClient(app) as test_client:
        yield test_client


def _payload(thread_id: str, text: str = "hi", agent: str = "probe", run_id: str = "run-1") -> dict:
    return {
        "threadId": thread_id,
        "runId": run_id,
        "messages": [{"id": "u1", "role": "user", "content": text}],
        "tools": [],
        "context": [],
        "state": None,
        "forwardedProps": {"agent": agent},
    }


def _journal_kinds(db_conn, tenant: str, conversation_id: str) -> list[str]:
    with db_conn.read() as view:
        return [row["kind"] for _, row in view.prefix(MEMORY_JOURNAL, tenant, conversation_id)]


def _conv_row(db_conn, tenant: str, conversation_id: str):
    with db_conn.read() as view:
        return view.get(CONVERSATIONS, (tenant, conversation_id))


def test_the_conversation_row_is_committed_before_the_reply_finishes(client, probe):
    """The whole point of the change: mid-stream, the conversation already exists — titled from the
    user's opening message, and pinned to the adapter's sdk."""
    assert client.post("/agui", json=_payload("conv-early", "what is the weather")).status_code == 200

    assert probe.row_mid_stream is not None
    assert probe.row_mid_stream["sdk"] == "probe"
    assert probe.row_mid_stream["title"] == "what is the weather"


def test_rating_the_reply_being_streamed_is_accepted(client, probe, db_conn, tenant):
    """The race feedback capture once worked around: the feedback write's conversation-exists predicate now
    passes while the reply is still streaming, so the client's retry has nothing left to rescue."""
    assert client.post("/agui", json=_payload("conv-rate")).status_code == 200

    assert probe.rating_accepted_mid_stream is True
    with db_conn.read() as view:
        rows = view.prefix(FEEDBACK, tenant, "conv-rate")
    assert [row["rating"] for _, row in rows] == ["up"]


def test_the_first_turn_still_writes_one_journal_entry_not_a_checkpoint(client, db_conn, tenant):
    """The regression this change is most able to cause, and least able to announce.

    ``_persist_journal_memory`` degrades to a full-state checkpoint whenever the journal head moved
    since the turn loaded. Touching the journal at turn start would move it every time — every turn
    silently becomes a full-state write, restoring the O(turns²) growth the journal replaced, with
    no failure to notice. Entries here, over several turns, are what says turn-start registration
    kept its hands off ``memory_journal``.
    """
    for n in range(3):
        assert client.post("/agui", json=_payload("conv-journal", agent="delta", run_id=f"run-{n}")).status_code == 200

    assert _journal_kinds(db_conn, tenant, "conv-journal") == ["entry", "entry", "entry"]


def test_one_exchange_stays_one_turn_index(client, db_conn, tenant):
    """Turn indices are allocated from MAX over ``agui_events`` and ``turns``. A row written at turn
    start would consume index 0 and leave the rest of the exchange at 1, rendering one turn as two.
    """
    assert client.post("/agui", json=_payload("conv-index")).status_code == 200

    with db_conn.read() as view:
        event_indices = sorted({row["turn_index"] for _, row in view.prefix(AGUI_EVENTS, tenant, "conv-index")})
        turn_indices = [key[2] for key, _ in view.prefix(TURNS, tenant, "conv-index")]
    assert event_indices == [0]
    assert turn_indices == [0]

    replay = client.get("/api/conversations/replay", params={"conversation_id": "conv-index"}).json()
    assert len(replay["turns"]) == 1


def test_an_unknown_agent_creates_no_conversation(client, db_conn, tenant):
    """Registration sits after every pre-run refusal, so a rejected request leaves no trace."""
    response = client.post("/agui", json=_payload("conv-unknown", agent="nope"))
    assert response.status_code == 200  # the refusal rides the stream as a RUN_ERROR
    assert "unknown_agent" in response.text

    assert _conv_row(db_conn, tenant, "conv-unknown") is None


def test_a_rejected_attachment_creates_no_conversation(client, db_conn, tenant):
    """Same boundary, the other pre-run refusal: an abusive upload must not mint a conversation."""
    payload = _payload("conv-reject")
    payload["messages"][-1]["content"] = [
        {"type": "text", "text": "hi"},
        {
            "type": "image",
            # An inline payload smuggled through a url source — rejected before the agent runs.
            "source": {"type": "url", "value": "data:image/png;base64,AAAA", "mimeType": "image/png"},
            "metadata": {"name": "sneaky.png"},
        },
    ]
    response = client.post("/agui", json=payload)
    assert response.status_code == 200
    assert "RUN_ERROR" in response.text

    assert _conv_row(db_conn, tenant, "conv-reject") is None


def test_a_turn_commits_its_outcome_in_the_turn_transaction(client, db_conn, tenant, monkeypatch):
    """The turn's status is part of the turn, so it rides the same write transaction.

    Two things this pins, both of which a separate ``set_status`` write cost. redb has ONE writer
    for the whole process, so an extra transaction is an extra fsync every other conversation waits
    behind — and the gap between the two commits was a window in which a crash left a finished
    conversation reading ``active`` forever. A continuation turn is the clean case to count: the
    turn-start registration is skipped, and ``DeltaAdapter`` opens no transactions of its own.
    """
    from rb2.db import Database

    assert client.post("/agui", json=_payload("conv-atomic", agent="delta")).status_code == 200

    opened: list[str | None] = []
    original = Database.write_sync
    monkeypatch.setattr(
        Database,
        "write_sync",
        lambda self, module_id=None, **kw: (opened.append(module_id), original(self, module_id, **kw))[1],
    )
    assert client.post("/agui", json=_payload("conv-atomic", agent="delta", run_id="run-2")).status_code == 200

    assert opened == ["core"], f"a continuation turn must cost exactly one write transaction, got {opened}"
    # "active" is what a turn that neither errored nor was cancelled reports; the paths where the
    # status actually changes (error, cancelled) are pinned in test_serve_api.py.
    assert _conv_row(db_conn, tenant, "conv-atomic")["status"] == "active"


def test_registration_cannot_resurrect_an_erased_conversation(client, db_conn, tenant):
    """An erased conversation reads as nonexistent, so a later turn on the same id takes the
    turn-start registration path — where ``store.turn()``'s gravestone guard must refuse it, exactly
    as the persist path already does. A row written without that guard would revive the deletion."""
    assert client.post("/agui", json=_payload("conv-gone")).status_code == 200
    assert client.delete("/api/conversations", params={"conversation_id": "conv-gone"}).status_code == 204

    # A new turn on the erased id: the stream still completes for the client, nothing is recorded.
    assert client.post("/agui", json=_payload("conv-gone", run_id="run-2")).status_code == 200

    assert _conv_row(db_conn, tenant, "conv-gone")["status"] == "deleted"
    assert client.get("/api/conversations/replay", params={"conversation_id": "conv-gone"}).status_code == 404
    assert client.get("/api/conversations").json()["conversations"] == []


def test_a_run_that_never_persists_still_leaves_a_recognisable_conversation(db_conn, tenant, monkeypatch, probe):
    """The crash the task is really about: with persistence lost, the exchange used to vanish whole.
    The registry row now survives it, titled from what the user asked, so an interrupted run is
    visible instead of invisible."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")

    import rb2.core.runtime as app_module

    def exploding_persist(*args, **kwargs):
        raise RuntimeError("process died before the turn could be recorded")

    monkeypatch.setattr(app_module, "_persist_turn", exploding_persist)
    app = build_fastapi_app(adapters={"probe": probe}, db=db_conn)
    with TestClient(app) as client:
        client.post("/agui", json=_payload("conv-crash", "book me a flight"))

    row = _conv_row(db_conn, tenant, "conv-crash")
    assert row is not None
    assert row["title"] == "book me a flight"
    with db_conn.read() as view:  # ...and nothing was half-written alongside it
        assert view.prefix(AGUI_EVENTS, tenant, "conv-crash") == []
        assert view.prefix(MEMORY_JOURNAL, tenant, "conv-crash") == []
