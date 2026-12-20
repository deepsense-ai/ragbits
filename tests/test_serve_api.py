"""End-to-end API tests: POST /agui streams SSE *and* records; history endpoints replay.

Runs on the shared embedded ``db_conn`` fixture. The agent is a stub adapter — canned AG-UI events
plus TurnContext outputs — so the whole pipeline (stream → event log → usage → journal memory →
replay) is exercised without any SDK or network.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time

import pytest
import rb2
from ag_ui.core import (
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from fastapi import APIRouter
from fastapi.testclient import TestClient
from rb2.bugreports.store import REPORTS
from rb2.core.adapter import AppCut, MemoryStamp
from rb2.core.extension import Data, Erasure, Extension, Turn
from rb2.feedback import feedback
from rb2.feedback.store import FEEDBACK
from rb2.history import retention
from rb2.history.retention import DependentConversation
from rb2.history.tables import (
    AGUI_EVENTS,
    CONVERSATIONS,
    CORE,
    LLM_CALLS,
    MEMORY_JOURNAL,
    TURNS,
    now_utc,
)
from rb2.serve.app import build_fastapi_app
from rb2.serve.configuration import resolve_extensions
from rb2.web import WebChannel

#: Stamp for this file's stub adapters — the app records it, nothing asserts on it.
_STUB_STAMP = MemoryStamp(sdk="stub", version="1")


class StubAdapter:
    sdk = "stub"

    def __init__(self, fail: bool = False) -> None:
        if fail:
            self.sdk = "boom"
        self.fail = fail
        self.seen_memory: list[bytes | None] = []

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        self.seen_memory.append(ctx.memory)
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        yield TextMessageContentEvent(message_id="m1", delta="hello")
        if self.fail:
            raise RuntimeError("stub exploded")
        yield TextMessageEndEvent(message_id="m1")
        ctx.memory_outcome = AppCut(full=json.dumps([{"turn": len(self.seen_memory)}]).encode(), stamp=_STUB_STAMP)
        ctx.usage = {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10}
        ctx.llm_calls = [{"provider": "stub", "model": "stub-1", "input_tokens": 7, "output_tokens": 3}]
        ctx.provider, ctx.model = "stub", "stub-1"
        yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)


class EraseMidStreamAdapter(StubAdapter):
    """From its second turn on, erases its own conversation mid-stream — the DELETE-while-the-
    agent-is-answering race, deterministically."""

    sdk = "eraser"

    def __init__(self, db) -> None:
        super().__init__()
        self.db = db

    async def _gen(self, ctx):
        if ctx.memory is not None:  # an existing conversation: the user hits delete mid-run
            from rb2.history.retention import erase_conversation

            erase_conversation(self.db, ctx.tenant_id, ctx.conversation_id)
        async for event in super()._gen(ctx):
            yield event


@pytest.fixture
def client(db_conn, tenant, monkeypatch):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    # No auth configured for this stub-adapter suite: exercise the pipeline via the explicit dev
    # escape hatch (get_principal then resolves the dev principal's tenant from RAGBITS_TENANT_ID).
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    app = (
        rb2.create_app()
        .set_uploads()
        .fastapi(
            adapters={"stub": StubAdapter(), "boom": StubAdapter(fail=True), "eraser": EraseMidStreamAdapter(db_conn)},
            db=db_conn,
            # Every installed extension plus the web channel, which nothing discovers.
            extensions={**resolve_extensions(), "web": WebChannel().extension()},
        )
    )
    with TestClient(app) as test_client:
        yield test_client


def _run_payload(thread_id: str, text: str, agent: str = "stub", run_id: str = "run-1") -> dict:
    return {
        "threadId": thread_id,
        "runId": run_id,
        "messages": [{"id": "u1", "role": "user", "content": text}],
        "tools": [],
        "context": [],
        "state": None,
        "forwardedProps": {"agent": agent},
    }


def _replay(client, conversation_id: str):
    return client.get("/api/conversations/replay", params={"conversation_id": conversation_id})


def _delete_conversation(client, conversation_id: str):
    return client.delete("/api/conversations", params={"conversation_id": conversation_id})


def _rename_conversation(client, conversation_id: str, title: str):
    return client.patch("/api/conversations", json={"conversation_id": conversation_id, "title": title})


def _upload_payload(thread_id: str, text: str, data: bytes, run_id: str = "run-1") -> dict:
    """A run payload whose trailing user message carries one inline (data-source) attachment."""
    payload = _run_payload(thread_id, text, run_id=run_id)
    payload["messages"][-1]["content"] = [
        {"type": "text", "text": text},
        {
            "type": "image",
            "source": {"type": "data", "value": base64.b64encode(data).decode(), "mimeType": "image/png"},
            "metadata": {"name": "upload.png"},
        },
    ]
    return payload


def _sse_events(text: str) -> list[dict]:
    return [json.loads(line[len("data: ") :]) for line in text.splitlines() if line.startswith("data: ")]


def _turn_rows(db_conn, tenant: str, conversation_id: str) -> list[dict]:
    with db_conn.read() as view:
        return [row for _, row in view.prefix(TURNS, tenant, conversation_id)]


def _feedback_rows(db_conn, tenant: str, conversation_id: str) -> list[dict]:
    with db_conn.read() as view:
        return [row for _, row in view.prefix(FEEDBACK, tenant, conversation_id)]


def _journal_rows(db_conn, tenant: str, conversation_id: str) -> list[dict]:
    with db_conn.read() as view:
        return [row for _, row in view.prefix(MEMORY_JOURNAL, tenant, conversation_id)]


def test_agui_streams_sse_and_records_everything(client, db_conn, tenant):
    response = client.post("/agui", json=_run_payload("conv-1", "What's the weather in Warsaw?"))
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")

    events = _sse_events(response.text)
    types = [e["type"] for e in events]
    assert types == ["RUN_STARTED", "TEXT_MESSAGE_START", "TEXT_MESSAGE_CONTENT", "TEXT_MESSAGE_END", "RUN_FINISHED"]
    # the log-only user-message event is stored but never streamed
    assert not any(e.get("name") == "ragbits.user_message" for e in events)

    # conversation list — a conversation you started is your own
    listed = client.get("/api/conversations").json()["conversations"]
    assert [c["conversation_id"] for c in listed] == ["conv-1"]
    assert listed[0]["title"] == "What's the weather in Warsaw?"
    assert listed[0]["sdk"] == "stub"
    assert listed[0]["owned"] is True and listed[0]["shared_by"] is None

    # replay: same events, turn-grouped, plus the user message; owned by the caller
    replay = _replay(client, "conv-1").json()
    assert replay["owned"] is True
    assert len(replay["turns"]) == 1
    turn = replay["turns"][0]
    assert turn["user"] == {"message_id": "u1", "content": "What's the weather in Warsaw?"}
    assert [e["type"] for e in turn["events"]] == types

    # usage + llm_calls + journal memory landed
    (turn_row,) = _turn_rows(db_conn, tenant, "conv-1")
    assert turn_row["status"] == "ok" and turn_row["input_tokens"] == 7 and turn_row["sdk"] == "stub"
    with db_conn.read() as view:
        calls = [row for _, row in view.prefix(LLM_CALLS, tenant, "conv-1")]
    assert [c["model"] for c in calls] == ["stub-1"]
    assert [r["kind"] for r in _journal_rows(db_conn, tenant, "conv-1")] == ["entry"]


@pytest.mark.parametrize("failure", ["exception", "reported"])
def test_failed_turn_keeps_completed_usage_without_storing_error_details(client, db_conn, tenant, failure):
    class ChargedFailureAdapter:
        sdk = "charged-failure"

        async def stream(self, ctx):
            yield RunStartedEvent(thread_id=ctx.conversation_id, run_id=ctx.run_input.run_id)
            ctx.usage = {
                "input_tokens": 7,
                "output_tokens": 3,
                "total_tokens": 10,
                "requests": 1,
                "tool_calls": 2,
                "estimated_cost": 0.125,
            }
            if failure == "exception":
                raise RuntimeError("private provider detail")
            yield RunErrorEvent(message="private provider detail")

    client.app.state.adapters["charged-failure"] = ChargedFailureAdapter()
    response = client.post("/agui", json=_run_payload("charged-failure", "hi", agent="charged-failure"))
    assert _sse_events(response.text)[-1]["type"] == "RUN_ERROR"
    (row,) = _turn_rows(db_conn, tenant, "charged-failure")
    assert row["status"] == "error"
    assert row["error"] == ("RuntimeError" if failure == "exception" else "AdapterReportedError")
    assert row["input_tokens"] == 7
    assert row["output_tokens"] == 3
    assert row["total_tokens"] == 10
    assert row["raw"]["requests"] == 1
    assert row["tool_calls"] == 2
    assert row["raw"]["estimated_cost"] == 0.125
    assert "private provider detail" not in str(row)


def test_second_turn_gets_stored_memory_and_keeps_sdk(client):
    client.post("/agui", json=_run_payload("conv-2", "first"))
    # second turn asks for a different adapter — the conversation's registered SDK must win
    client.post("/agui", json=_run_payload("conv-2", "second", agent="boom", run_id="run-2"))

    replay = _replay(client, "conv-2").json()
    assert replay["sdk"] == "stub"
    assert [t["user"]["content"] for t in replay["turns"]] == ["first", "second"]

    adapter = client.app.state.adapters["stub"]
    assert adapter.seen_memory[0] is None  # first turn: no memory yet
    assert json.loads(adapter.seen_memory[1]) == [{"turn": 1}]  # second turn: stored journal loaded


def test_failed_run_emits_run_error_and_records_error_turn(client, db_conn, tenant):
    response = client.post("/agui", json=_run_payload("conv-err", "hi", agent="boom"))
    events = _sse_events(response.text)
    assert events[-1]["type"] == "RUN_ERROR"
    assert "stub exploded" in events[-1]["message"]

    (row,) = _turn_rows(db_conn, tenant, "conv-err")
    # The persisted error is the exception class only — a stable code for metrics. The full text
    # lives in the server log and the client's RUN_ERROR, never in a billing row that tombstone-mode
    # erasure preserves.
    assert row["status"] == "error" and row["error"] == "RuntimeError"

    # the partial stream + RUN_ERROR are still the user-visible record
    replay = _replay(client, "conv-err").json()
    assert replay["status"] == "error"
    assert [e["type"] for e in replay["turns"][0]["events"]][-1] == "RUN_ERROR"


def test_rerun_without_new_user_input_does_not_duplicate_history(client, db_conn, tenant):
    """A re-post whose trailing entry is the assistant's reply carries no new input — the old
    user message must not be logged again (nor re-fed to the agent)."""
    client.post("/agui", json=_run_payload("conv-d", "hello"))

    replayed = _run_payload("conv-d", "hello", run_id="run-2")
    replayed["messages"].append({"id": "a1", "role": "assistant", "content": "hi there"})
    client.post("/agui", json=replayed)

    replay = _replay(client, "conv-d").json()
    users = [t["user"] for t in replay["turns"] if t["user"]]
    assert len(users) == 1  # the answered message shows once, not once per re-post


def _user_turns(client, conversation_id: str) -> list[dict]:
    replay = _replay(client, conversation_id).json()
    return [turn["user"] for turn in replay["turns"] if turn["user"]]


# The `resume` array the widget posts to answer a tool confirmation — see
# `ChatStore.respondToConfirmation` in channels/web/packages/agui/src/store.ts.
_CONFIRMATION_RESUME = [{"interruptId": "conf-1", "status": "resolved", "payload": {"approved": True}}]


@pytest.mark.parametrize("preamble", [None, "This action needs your approval:"])
def test_resume_after_a_confirmation_carries_no_new_user_input(client, preamble):
    """Both real interrupt-resume wire shapes (verified against `ChatStore`).

    The widget answers a confirmation by re-posting the conversation plus a `resume` entry; the
    user typed nothing new. `messagesOfConversation` emits only user and assistant-text items —
    a confirmation and a tool call become no message at all — so what sits trailing depends
    entirely on whether the agent streamed a preamble before interrupting:

      - preamble:   [user, assistant] — trailing-only alone already reads this as replay;
      - tool-first: [user]            — the already-answered message is trailing, and
                                        trailing-only alone would read it as NEW input.

    Both must record no second user message: the resume flag decides, not the position.
    """
    conversation_id = f"conv-resume-{'pre' if preamble else 'toolfirst'}"
    client.post("/agui", json=_run_payload(conversation_id, "delete the file"))

    resumed = _run_payload(conversation_id, "delete the file", run_id="run-2")
    if preamble:
        resumed["messages"].append({"id": "a1", "role": "assistant", "content": preamble})
    resumed["resume"] = _CONFIRMATION_RESUME
    client.post("/agui", json=resumed)

    assert len(_user_turns(client, conversation_id)) == 1


def test_resume_still_records_the_turn_and_advances_memory(client):
    """A resume run carries no new input but is still a real turn: it runs on stored memory and
    persists its own events and memory (no-new-input is not an error)."""
    client.post("/agui", json=_run_payload("conv-resume-turn", "delete the file"))
    resumed = _run_payload("conv-resume-turn", "delete the file", run_id="run-2")
    resumed["resume"] = _CONFIRMATION_RESUME
    response = client.post("/agui", json=resumed)

    assert [e["type"] for e in _sse_events(response.text)][-1] == "RUN_FINISHED"
    replay = _replay(client, "conv-resume-turn").json()
    assert len(replay["turns"]) == 2  # the resume is its own recorded turn...
    assert replay["turns"][1]["user"] is None  # ...with no user message of its own
    adapter = client.app.state.adapters["stub"]
    assert json.loads(adapter.seen_memory[1]) == [{"turn": 1}]  # ran on the first turn's memory


def test_a_resume_records_what_it_answered_for_replay(client):
    """A resume's decisions are stored log-only, first in its turn, so a reload shows the answered
    interrupts as decided rather than pending again — and they are never streamed back."""
    client.post("/agui", json=_run_payload("conv-resume-decided", "book two"))
    resumed = _run_payload("conv-resume-decided", "book two", run_id="run-2")
    resumed["resume"] = [
        {"interruptId": "conf-1", "status": "resolved", "payload": {"approved": True}},
        {"interruptId": "conf-2", "status": "cancelled"},
    ]
    response = client.post("/agui", json=resumed)

    assert all(e.get("name") != "ragbits.resume_decisions" for e in _sse_events(response.text))
    first = _replay(client, "conv-resume-decided").json()["turns"][1]["events"][0]
    assert first["name"] == "ragbits.resume_decisions"
    assert first["value"] == {
        "decisions": [
            {"interrupt_id": "conf-1", "approved": True},
            {"interrupt_id": "conf-2", "approved": False},
        ]
    }


def test_a_resumed_answer_is_recorded_as_answered_not_declined(client):
    """A resume that answers an interrupt's ``response_schema`` (a choice) approves nothing, so its
    ``approved`` is ``False`` — the record marks it ``answered`` so a replay does not read a
    decline. The answer itself is not stored; an approval's and a cancellation's record are as before."""
    client.post("/agui", json=_run_payload("conv-resume-answered", "pick a seat"))
    resumed = _run_payload("conv-resume-answered", "pick a seat", run_id="run-2")
    resumed["resume"] = [
        {"interruptId": "seat-1", "status": "resolved", "payload": {"seat": "window"}},
        {"interruptId": "conf-1", "status": "resolved", "payload": {"approved": False}},
        {"interruptId": "conf-2", "status": "cancelled"},
    ]
    client.post("/agui", json=resumed)

    first = _replay(client, "conv-resume-answered").json()["turns"][1]["events"][0]
    assert first["value"] == {
        "decisions": [
            {"interrupt_id": "seat-1", "approved": False, "answered": True},
            {"interrupt_id": "conf-1", "approved": False},
            {"interrupt_id": "conf-2", "approved": False},
        ]
    }
    assert "window" not in str(first)


def test_retry_after_cancelling_a_run_is_new_input(client):
    """Cancel-then-retry: the widget's stop() appends only a local RUN_CANCELLED entry (no
    message), so a retry re-posts with the user's message trailing and no `resume`. That is new
    input by both halves of the rule — a cancelled turn never stores its reply, and this stub
    adapter leaves memory untouched on cancel, so the message must reach the agent
    again rather than be dropped as replay."""
    client.post("/agui", json=_run_payload("conv-cancel", "first"))

    retried = _run_payload("conv-cancel", "first", run_id="run-2")
    retried["messages"] = [
        {"id": "u1", "role": "user", "content": "first"},
        {"id": "a1", "role": "assistant", "content": "hi"},
        {"id": "u2", "role": "user", "content": "second"},
    ]
    client.post("/agui", json=retried)

    assert [t["content"] for t in _user_turns(client, "conv-cancel")] == ["first", "second"]


def test_context_limit_failure_reports_readably_and_persists_compacted_memory(db_conn, tenant, monkeypatch):
    """The autocompact floor: when an adapter gives up on a context-window
    rejection, the client gets a user-facing RUN_ERROR with code=context_limit — and the
    compacted memory the adapter left in its MemoryOutcome is persisted despite the error turn,
    so the user's next message runs against the shortened history."""
    from rb2.core.adapter import ContextWindowExceededError

    class GivesUpAdapter(StubAdapter):
        sdk = "limited"

        async def _gen(self, ctx):
            yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
            ctx.memory_outcome = AppCut(full=json.dumps(["compacted history"]).encode(), stamp=_STUB_STAMP)
            raise ContextWindowExceededError("The conversation grew too long — please send your message again.")

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    app = build_fastapi_app(adapters={"limited": GivesUpAdapter()}, db=db_conn)
    with TestClient(app) as limited_client:
        response = limited_client.post("/agui", json=_run_payload("conv-limit", "hi", agent="limited"))
        events = _sse_events(response.text)
        assert events[-1]["type"] == "RUN_ERROR"
        assert events[-1]["code"] == "context_limit"
        assert events[-1]["message"] == "The conversation grew too long — please send your message again."

    with db_conn.read() as view:
        assert view.get(CONVERSATIONS, (tenant, "conv-limit"))["status"] == "error"
    from rb2.history.memory_journal import MemoryJournalStore

    materialized, _ = MemoryJournalStore(db_conn).materialize(tenant, "conv-limit")
    assert json.loads(materialized) == ["compacted history"]  # survived the failed turn


def test_config_flags_and_health(client, monkeypatch):
    config = client.get("/api/config").json()
    assert config["conversation_history"] is True
    # Nothing launched this process, so there is no instance to name.
    # `ragbits_version` is the installed distribution's version — a live fact, whatever it is here.
    health = client.get("/health").json()
    assert health["status"] == "ok" and health["instance"] is None
    assert "ragbits_version" in health  # a string when installed, None from a bare source tree
    # A launcher-started process says which replica answered, so a probe's `200` is attributable to
    # the instance that owns the database behind it (`contract/agent-image/v1.md`).
    monkeypatch.setenv("RAGBITS_INSTANCE_ID", "travel--blue-0")
    assert client.get("/health").json()["instance"] == "travel--blue-0"
    # The widget renders the reason/bug vocabularies the server sends rather than a second copy of
    # its own — so the server has to actually send them.
    feedback = config["features"]["feedback"]
    assert feedback["like"]["enabled"] is True
    assert "incorrect" in feedback["categories"]
    bugreports = config["features"]["bugreports"]
    assert bugreports["enabled"] is True
    assert set(bugreports["kinds"]) == {"bug", "feedback"}
    assert bugreports["selection"] is True


def test_unknown_conversation_404s(client):
    assert _replay(client, "nope").status_code == 404


def _activity(client, conversation_id: str):
    return client.get("/api/conversations/activity", params={"conversation_id": conversation_id})


def test_conversation_activity_moves_when_a_turn_lands(client):
    client.post("/agui", json=_run_payload("conv-a", "hello"))
    first = _activity(client, "conv-a").json()
    assert first["conversation_id"] == "conv-a"

    client.post("/agui", json=_run_payload("conv-a", "again", run_id="run-2"))
    assert _activity(client, "conv-a").json()["updated_at"] > first["updated_at"]


def test_conversation_activity_is_as_private_as_the_replay(client, monkeypatch):
    assert _activity(client, "nope").status_code == 404
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    client.post("/agui", json=_run_payload("conv-mine", "hello"))
    monkeypatch.setenv("RAGBITS_USER_ID", "bob")
    assert _activity(client, "conv-mine").status_code == 404


def test_current_context_is_readable_from_inside_a_turn(db_conn, tenant, monkeypatch):
    """rb2.current_context(): a bring-your-own-agent tool has no argument carrying the turn's
    identity, so the app installs it ambiently around the adapter stream — any code the turn runs
    (here: the adapter body standing in for tool code) can read who/where it is running for."""
    import rb2

    seen: list = []

    class NosyAdapter(StubAdapter):
        sdk = "nosy"

        async def _gen(self, ctx):
            seen.append(rb2.current_context())
            async for event in super()._gen(ctx):
                yield event

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    app = build_fastapi_app(adapters={"nosy": NosyAdapter()}, db=db_conn)
    with TestClient(app) as nosy_client:
        nosy_client.post("/agui", json=_run_payload("conv-ctx", "hi", agent="nosy"))

    assert len(seen) == 1 and seen[0] is not None
    assert seen[0].conversation_id == "conv-ctx"
    assert seen[0].tenant_id == tenant
    assert seen[0].user_id == "alice"
    assert rb2.current_context() is None  # reset once the turn is over


# --- feedback: rating one message ------------------------------------------------------------------


def _rate(client, conversation_id: str, message_id: str, rating: str, **extra):
    body = {"conversation_id": conversation_id, "message_id": message_id, "rating": rating, **extra}
    return client.post("/api/feedback", json=body)


def _unrate(client, conversation_id: str, message_id: str):
    return client.delete("/api/feedback", params={"conversation_id": conversation_id, "message_id": message_id})


def test_rating_upserts_replays_and_clears(client, db_conn, tenant):
    client.post("/agui", json=_run_payload("conv-f", "hello"))

    assert _rate(client, "conv-f", "m1", "up").status_code == 200
    assert _replay(client, "conv-f").json()["feedback"] == {"m1": {"rating": "up", "category": None, "comment": None}}

    # Changing your mind overwrites the vote — it does not stack a second row behind it.
    assert _rate(client, "conv-f", "m1", "down", category="incorrect", comment="  wrong city  ").status_code == 200
    replay = _replay(client, "conv-f").json()
    assert replay["feedback"] == {"m1": {"rating": "down", "category": "incorrect", "comment": "wrong city"}}
    with db_conn.read() as view:
        assert len(view.prefix(FEEDBACK, tenant)) == 1

    # Un-voting is idempotent: the second DELETE still leaves the caller in the state they asked for.
    assert _unrate(client, "conv-f", "m1").status_code == 204
    assert _unrate(client, "conv-f", "m1").status_code == 204
    assert _replay(client, "conv-f").json()["feedback"] == {}


def test_rating_only_write_keeps_the_note_the_user_wrote(client):
    """The rating and the note are two writes, and they can be in flight at once (press 👎, then
    immediately save the note). HTTP gives no ordering guarantee, so if a bare rating clobbered the
    note, the press landing *second* would silently delete text the user just typed.

    Omitting category/comment therefore means "leave them alone"; sending them (even as null) means
    "overwrite". That makes the two writes commute, and the arrival order stops mattering.
    """
    client.post("/agui", json=_run_payload("conv-n", "hello"))
    assert _rate(client, "conv-n", "m1", "down", category="incorrect", comment="Warsaw is in Poland").status_code == 200

    # A bare thumb press — the exact shape the widget sends on a click — must not eat the note.
    assert _rate(client, "conv-n", "m1", "up").status_code == 200
    assert _replay(client, "conv-n").json()["feedback"] == {
        "m1": {"rating": "up", "category": "incorrect", "comment": "Warsaw is in Poland"}
    }

    # Explicit nulls (the note form saved with its fields cleared) DO clear it.
    assert _rate(client, "conv-n", "m1", "down", category=None, comment=None).status_code == 200
    assert _replay(client, "conv-n").json()["feedback"] == {"m1": {"rating": "down", "category": None, "comment": None}}


def test_a_conversation_id_containing_a_slash_is_fully_addressable(client, db_conn, tenant):
    """Every history operation can address the same opaque id that ``POST /agui`` accepted."""
    conversation_id = "tenant/acme/conv-1"
    message_id = "provider/item/1"
    client.post("/agui", json=_run_payload(conversation_id, "hello"))

    assert _replay(client, conversation_id).status_code == 200
    assert _rate(client, conversation_id, message_id, "up").status_code == 200
    assert _replay(client, conversation_id).json()["feedback"][message_id]["rating"] == "up"

    renamed = _rename_conversation(client, conversation_id, "Structured id")
    assert renamed.status_code == 200
    assert renamed.json()["conversation_id"] == conversation_id
    assert _replay(client, conversation_id).json()["title"] == "Structured id"

    assert _unrate(client, conversation_id, message_id).status_code == 204
    assert _feedback_rows(db_conn, tenant, conversation_id) == []

    assert _delete_conversation(client, conversation_id).status_code == 204
    assert _replay(client, conversation_id).status_code == 404


def test_rating_records_the_principal_not_the_body(client, db_conn, tenant):
    """Identity comes from the Principal. A body that tries to name its own tenant/user is rejected
    outright (extra="forbid") rather than quietly ignored."""
    client.post("/agui", json=_run_payload("conv-p", "hello"))

    smuggled = _rate(client, "conv-p", "m1", "up", tenant_id="somebody-else", user_id="root")
    assert smuggled.status_code == 422

    assert _rate(client, "conv-p", "m1", "up").status_code == 200
    # The row landed under the caller's tenant (the key prefix) and the dev principal's user id.
    (row,) = _feedback_rows(db_conn, tenant, "conv-p")
    assert row["user_id"] == "dev"


def test_rating_rejects_unknown_and_foreign_conversations(client, tenant2, monkeypatch):
    assert _rate(client, "no-such-conv", "m1", "up").status_code == 404

    client.post("/agui", json=_run_payload("conv-mine", "hello"))
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant2)  # same widget, different tenant behind it
    assert _rate(client, "conv-mine", "m1", "up").status_code == 404


def test_rating_is_scoped_to_the_callers_user(client, monkeypatch):
    """Owner-scoped reads: a rating route must check ownership, not just tenant+existence."""
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    client.post("/agui", json=_run_payload("conv-mine", "hello"))

    monkeypatch.setenv("RAGBITS_USER_ID", "bob")
    assert _rate(client, "conv-mine", "m1", "up").status_code == 404

    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    assert _rate(client, "conv-mine", "m1", "up").status_code == 200


@pytest.mark.parametrize(("disabled", "rating", "allowed"), [("like", "up", "down"), ("dislike", "down", "up")])
def test_a_disabled_rating_is_refused_not_just_hidden(db_conn, tenant, monkeypatch, disabled, rating, allowed):
    """Turning a thumb off in the config must close the endpoint too, not only hide the button: a
    client that posts the disabled rating anyway gets a 403 and nothing is stored."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    app = build_fastapi_app(
        adapters={"stub": StubAdapter()},
        db=db_conn,
        extensions={
            **resolve_extensions(),
            "feedback": feedback(config={disabled: {"enabled": False}}),
            "web": WebChannel().extension(),
        },
    )
    with TestClient(app) as client:
        client.post("/agui", json=_run_payload("conv-off", "hello"))

        refused = _rate(client, "conv-off", "m1", rating)
        assert refused.status_code == 403
        assert _feedback_rows(db_conn, tenant, "conv-off") == []

        # The other thumb still works, and a rating stored earlier can still be cleared.
        assert _rate(client, "conv-off", "m1", allowed).status_code == 200
        assert _unrate(client, "conv-off", "m1").status_code == 204


def test_unrate_is_scoped_to_the_callers_user(client, db_conn, monkeypatch, tenant):
    """Clearing someone else's rating must stay a no-op 204 (idempotent-by-design), not actually
    delete the real owner's rating."""
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    client.post("/agui", json=_run_payload("conv-mine", "hello"))
    assert _rate(client, "conv-mine", "m1", "up").status_code == 200

    monkeypatch.setenv("RAGBITS_USER_ID", "bob")
    assert _unrate(client, "conv-mine", "m1").status_code == 204  # no-op, not an error

    (row,) = _feedback_rows(db_conn, tenant, "conv-mine")
    assert row["rating"] == "up"  # alice's rating survived bob's attempt

    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    assert _unrate(client, "conv-mine", "m1").status_code == 204
    assert _replay(client, "conv-mine").json()["feedback"] == {}


def test_rating_rejects_a_rating_that_is_not_a_rating(client):
    client.post("/agui", json=_run_payload("conv-v", "hello"))
    assert _rate(client, "conv-v", "m1", "sideways").status_code == 422
    assert _rate(client, "conv-v", "m1", "down", category="not-a-category").status_code == 422
    assert _rate(client, "conv-v", "m1", "down", comment="x" * 4_001).status_code == 422


def test_rating_accepts_a_message_the_log_has_not_caught_up_with(client):
    """Events are only persisted once the stream ends, so a thumb clicked the instant a reply lands
    can beat its own message into the DB. That must not 404 — the conversation is what we verify."""
    client.post("/agui", json=_run_payload("conv-race", "hello"))
    assert _rate(client, "conv-race", "m-not-yet-in-the-log", "up").status_code == 200


# --- feedback: filing a bug report -----------------------------------------------------------------


def _report_row(db_conn, tenant: str, report_id: int) -> dict | None:
    with db_conn.read() as view:
        return view.get(REPORTS, (tenant, report_id))


def test_bug_report_without_a_conversation(client, db_conn, tenant):
    """The complaint a user files when nothing works — there is no conversation to attach."""
    response = client.post(
        "/api/bug-reports",
        json={"kind": "bug", "description": "the widget never opens"},
    )
    assert response.status_code == 201
    report_id = response.json()["id"]

    # Found under the caller's tenant (the key prefix is the old row's tenant_id column).
    row = _report_row(db_conn, tenant, report_id)
    assert row is not None
    assert row["kind"] == "bug"
    assert row["conversation_id"] is None
    assert row["status"] == "new"
    assert row["include_conversation"] is False  # nothing to attach, so no consent to record


def test_bug_report_attaches_a_conversation_and_scrubs_diagnostics(client, db_conn, tenant):
    client.post("/agui", json=_run_payload("conv-b", "hello"))
    response = client.post(
        "/api/bug-reports",
        json={
            "kind": "bug",
            "description": "it invented a city",
            "conversation_id": "conv-b",
            "include_conversation": True,
            "diagnostics": {
                "run_id": "run-1",
                "url": "https://app.example.com/chat?session_token=hunter2#frag",
                "user_agent": "Firefox",
                "session_cookie": "leak-me",  # not on the allowlist
            },
        },
    )
    assert response.status_code == 201

    row = _report_row(db_conn, tenant, response.json()["id"])
    assert row["include_conversation"] is True
    assert row["conversation_id"] == "conv-b"
    # The query string carried a token and the client sent a key we never asked for: neither is
    # stored, because a human opens this record later.
    assert row["diagnostics"] == {
        "run_id": "run-1",
        "url": "https://app.example.com/chat",
        "user_agent": "Firefox",
    }


def test_bug_report_cannot_attach_someone_elses_conversation(client, tenant2, monkeypatch):
    """`include_conversation` is a grant to read that transcript — so the id must be checked, or a
    user could get a reviewer to open a stranger's conversation."""
    client.post("/agui", json=_run_payload("conv-secret", "my private question"))
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant2)

    response = client.post(
        "/api/bug-reports",
        json={
            "kind": "bug",
            "description": "look at this",
            "conversation_id": "conv-secret",
            "include_conversation": True,
        },
    )
    assert response.status_code == 404


def test_bug_report_cannot_attach_a_same_tenant_strangers_conversation(client, monkeypatch):
    """Owner-scoped reads: the same protection, one level down from tenant — a same-tenant stranger's
    conversation must be rejected too, not just a cross-tenant one."""
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    client.post("/agui", json=_run_payload("conv-secret", "my private question"))

    monkeypatch.setenv("RAGBITS_USER_ID", "bob")
    response = client.post(
        "/api/bug-reports",
        json={"kind": "bug", "description": "look at this", "conversation_id": "conv-secret"},
    )
    assert response.status_code == 404

    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    response = client.post(
        "/api/bug-reports",
        json={"kind": "bug", "description": "look at this", "conversation_id": "conv-secret"},
    )
    assert response.status_code == 201


def test_bug_report_selection_is_stored_distinct_and_in_order(client, db_conn, tenant):
    client.post("/agui", json=_run_payload("conv-sel", "hello"))
    response = client.post(
        "/api/bug-reports",
        json={
            "description": "this answer",
            "conversation_id": "conv-sel",
            "include_conversation": True,
            "message_ids": ["m1", "u1", "m1"],
        },
    )
    assert response.status_code == 201
    assert _report_row(db_conn, tenant, response.json()["id"])["message_ids"] == ["m1", "u1"]


@pytest.mark.parametrize(
    "message_ids",
    [["m"] * 101 + ["x"], [f"m{n}" for n in range(101)], ["x" * 201], [""], "m1", [1]],
    ids=["too-many-duplicates", "too-many", "id-too-long", "empty-id", "not-a-list", "not-strings"],
)
def test_bug_report_selection_is_bounded_with_a_422(client, db_conn, tenant, message_ids):
    client.post("/agui", json=_run_payload("conv-sel", "hello"))
    response = client.post(
        "/api/bug-reports",
        json={
            "description": "this answer",
            "conversation_id": "conv-sel",
            "include_conversation": True,
            "message_ids": message_ids,
        },
    )
    assert response.status_code == 422
    with db_conn.read() as view:
        assert view.prefix(REPORTS, tenant) == []


def test_bug_report_selection_accepts_the_bounds_exactly(client, db_conn, tenant):
    client.post("/agui", json=_run_payload("conv-sel", "hello"))
    ids = ["x" * 200] + [f"m{n}" for n in range(99)]
    response = client.post(
        "/api/bug-reports",
        json={
            "description": "this answer",
            "conversation_id": "conv-sel",
            "include_conversation": True,
            "message_ids": ids,
        },
    )
    assert response.status_code == 201
    assert _report_row(db_conn, tenant, response.json()["id"])["message_ids"] == ids


def test_bug_report_still_forbids_unknown_fields(client):
    response = client.post("/api/bug-reports", json={"description": "x", "message_ids": [], "tenant_id": "other"})
    assert response.status_code == 422


@pytest.mark.parametrize(
    ("conversation_id", "include_conversation"),
    [(None, True), ("conv-sel", False)],
    ids=["no-conversation", "no-consent"],
)
def test_bug_report_selection_without_a_conversation_and_consent_is_coerced_away(
    client, db_conn, tenant, conversation_id, include_conversation
):
    client.post("/agui", json=_run_payload("conv-sel", "hello"))
    response = client.post(
        "/api/bug-reports",
        json={
            "description": "this answer",
            "conversation_id": conversation_id,
            "include_conversation": include_conversation,
            "message_ids": ["m1"],
        },
    )
    assert response.status_code == 201
    row = _report_row(db_conn, tenant, response.json()["id"])
    assert row["message_ids"] == [] and row["include_conversation"] is False


def test_bug_report_selection_cannot_reach_someone_elses_conversation(client, db_conn, tenant, monkeypatch):
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    client.post("/agui", json=_run_payload("conv-secret", "my private question"))
    monkeypatch.setenv("RAGBITS_USER_ID", "bob")
    response = client.post(
        "/api/bug-reports",
        json={
            "description": "look",
            "conversation_id": "conv-secret",
            "include_conversation": True,
            "message_ids": ["u1"],
        },
    )
    assert response.status_code == 404
    with db_conn.read() as view:
        assert view.prefix(REPORTS, tenant) == []


def test_replayed_ids_are_the_ids_a_report_selects_by(client):
    """The chat store holds the user message under the id it sent (`u1`) and a reply under its
    `messageId` (`m1`); replay reads the same two back from the event log."""
    client.post("/agui", json=_run_payload("conv-ids", "hello"))
    (turn,) = _replay(client, "conv-ids").json()["turns"]
    assert turn["user"]["message_id"] == "u1"
    assert {event["messageId"] for event in turn["events"] if "messageId" in event} == {"m1"}


def test_bug_report_kind_is_bug_or_feedback(client, db_conn, tenant):
    """`kind` forks the report; a feature idea files as `feedback`, and anything else is rejected."""
    assert client.post("/api/bug-reports", json={"kind": "feedback", "description": "add export"}).status_code == 201
    with db_conn.read() as view:
        (last,) = view.prefix(REPORTS, tenant, reverse=True, limit=1)
    assert last[1]["kind"] == "feedback"

    # An unknown kind is a validation error, not a silently-stored row.
    assert client.post("/api/bug-reports", json={"kind": "rant", "description": "x"}).status_code == 422
    # `kind` defaults to bug when omitted.
    assert client.post("/api/bug-reports", json={"description": "no kind given"}).status_code == 201


def test_bug_report_rejects_empty_text_and_throttles_floods(client, monkeypatch):
    assert client.post("/api/bug-reports", json={"description": "   "}).status_code == 422

    monkeypatch.setenv("RAGBITS_BUG_REPORTS_PER_HOUR", "2")
    for _ in range(2):
        assert client.post("/api/bug-reports", json={"description": "again"}).status_code == 201
    throttled = client.post("/api/bug-reports", json={"description": "and again"})
    assert throttled.status_code == 429
    assert throttled.headers["Retry-After"] == "3600"


def test_agui_caps_turns_per_user_and_the_cap_is_live(client, monkeypatch):
    """The route that spends provider tokens. Counted per user, not per tenant: one
    person looping must not lock their colleagues out of the app they share."""
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    monkeypatch.setenv("RAGBITS_TURNS_PER_HOUR", "2")
    for i in range(2):
        assert client.post("/agui", json=_run_payload(f"conv-{i}", "hi")).status_code == 200

    refused = client.post("/agui", json=_run_payload("conv-3", "hi"))
    assert refused.status_code == 429
    assert 0 < int(refused.headers["Retry-After"]) <= 3600

    # Alice's window is Alice's.
    monkeypatch.setenv("RAGBITS_USER_ID", "bob")
    assert client.post("/agui", json=_run_payload("conv-bob", "hi")).status_code == 200


def test_agui_cap_admits_ordinary_use_and_zero_turns_it_off(client, monkeypatch):
    """The default has to be invisible to real use, and 0 has to mean "no cap" — an operator who
    turns a guard off and still gets 429s has been lied to."""
    monkeypatch.setenv("RAGBITS_USER_ID", "carol")
    for i in range(5):
        assert client.post("/agui", json=_run_payload(f"free-{i}", "hi")).status_code == 200

    monkeypatch.setenv("RAGBITS_TURNS_PER_HOUR", "0")
    for i in range(5):
        assert client.post("/agui", json=_run_payload(f"uncapped-{i}", "hi")).status_code == 200


# --- cancel propagation: client disconnect tears the agent down ---------------------


class ForeverAdapter:
    """Streams indefinitely (like a real agent mid-generation) and records its own teardown.

    ``teardown_completed`` only flips true if the generator's ``finally`` await runs to completion —
    the exact await Starlette's anyio cancellation would otherwise interrupt, leaving a real SDK's
    subprocess alive.
    """

    sdk = "forever"

    def __init__(self) -> None:
        self.torn_down = False
        self.teardown_completed = False

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        try:
            while True:
                yield TextMessageContentEvent(message_id="m1", delta="tick")
                await asyncio.sleep(0.02)
        finally:
            self.torn_down = True
            await asyncio.sleep(0.02)  # emulate an awaiting teardown (e.g. terminating a subprocess)
            self.teardown_completed = True


def _agui_scope() -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},  # matches uvicorn -> Starlette's cancel path
        "http_version": "1.1",
        "method": "POST",
        "path": "/agui",
        "raw_path": b"/agui",
        "query_string": b"",
        "scheme": "http",
        "server": ("test", 80),
        "client": ("test", 12345),
        "headers": [(b"content-type", b"application/json"), (b"host", b"test")],
    }


async def _post_agui_then_disconnect(app, payload: dict, *, deadline: float = 5.0) -> list[bytes]:
    """Drive one POST /agui through the ASGI interface, then disconnect mid-stream.

    Returns the SSE body chunks the client received before disconnecting — one per yielded frame.
    """
    body = json.dumps(payload).encode()
    scope = _agui_scope()
    disconnect = asyncio.Event()
    chunks: list[bytes] = []
    body_read = False

    async def receive():
        nonlocal body_read
        if not body_read:
            body_read = True
            return {"type": "http.request", "body": body, "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            chunks.append(message["body"])

    task = asyncio.ensure_future(app(scope, receive, send))
    for _ in range(int(deadline / 0.01)):  # wait until the stream is clearly mid-flight
        if any(b"tick" in c for c in chunks):
            break
        await asyncio.sleep(0.01)
    assert any(b"tick" in c for c in chunks), "stream never started"
    disconnect.set()
    await asyncio.wait_for(task, timeout=deadline)
    return chunks


async def _wait_for(predicate, *, deadline: float = 5.0) -> bool:
    for _ in range(int(deadline / 0.02)):
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return False


async def test_client_disconnect_cancels_run_and_records_cancelled(db_conn, tenant, monkeypatch):
    """Stop → disconnect must tear the agent down (its awaiting teardown completes) and record the
    interrupted turn as ``cancelled`` — not run to completion server-side."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    adapter = ForeverAdapter()
    app = build_fastapi_app(adapters={"forever": adapter}, db=db_conn)

    async with app.router.lifespan_context(app):
        await _post_agui_then_disconnect(app, _run_payload("conv-x", "stream forever", agent="forever"))
        # The producer finishes teardown + persist off the response's call stack, just after the
        # response returns; wait for it.
        assert await _wait_for(lambda: adapter.teardown_completed), "SDK teardown did not complete"

        def _status():
            return _conv_row(db_conn, tenant, "conv-x")

        assert await _wait_for(lambda: _status() is not None and _status()["status"] == "cancelled")

    assert _status()["status"] == "cancelled"
    # the stub adapter leaves no memory on cancel, and the runtime adds none of its own
    assert _journal_rows(db_conn, tenant, "conv-x") == []

    assert [r["status"] for r in _turn_rows(db_conn, tenant, "conv-x")] == ["cancelled"]

    # The partial stream is recorded (user message + started content), with no RUN_FINISHED.
    replay_events = _run_and_load_events(db_conn, tenant, "conv-x")
    types = [e["type"] for e in replay_events]
    assert "RUN_STARTED" in types and "RUN_FINISHED" not in types


def _run_and_load_events(db_conn, tenant: str, conversation_id: str) -> list[dict]:
    with db_conn.read() as view:
        return [row["event"] for _, row in view.prefix(AGUI_EVENTS, tenant, conversation_id)]


class BurstAdapter:
    """Emits a fixed burst of content frames with no awaits between them, then streams forever.

    With a small stream queue the burst outruns a mid-stream disconnect, so frames pile up in the
    bounded queue — the exact backlog that must NOT be persisted (the client never saw it).
    """

    sdk = "burst"

    def __init__(self, burst: int = 20) -> None:
        self.burst = burst
        self.teardown_completed = False

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        try:
            for _ in range(self.burst):
                yield TextMessageContentEvent(message_id="m1", delta="tick")  # no await: fills the queue
            while True:
                await asyncio.sleep(0.02)
                yield TextMessageContentEvent(message_id="m1", delta="tick")
        finally:
            self.teardown_completed = True


async def _post_agui_receive_until_then_disconnect(app, payload: dict, marker: bytes, *, deadline: float = 5.0):
    """Drive one POST /agui, wait until a frame containing ``marker`` is received, then disconnect."""
    body = json.dumps(payload).encode()
    scope = _agui_scope()
    disconnect = asyncio.Event()
    chunks: list[bytes] = []
    body_read = False

    async def receive():
        nonlocal body_read
        if not body_read:
            body_read = True
            return {"type": "http.request", "body": body, "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            chunks.append(message["body"])

    task = asyncio.ensure_future(app(scope, receive, send))
    for _ in range(int(deadline / 0.01)):
        if any(marker in c for c in chunks):
            break
        await asyncio.sleep(0.01)
    assert any(marker in c for c in chunks), f"never received {marker!r}"
    disconnect.set()
    await asyncio.wait_for(task, timeout=deadline)
    return chunks


async def _post_agui_stall_then_disconnect(app, payload: dict, *, stall_after: int, deadline: float = 5.0):
    """Drive one POST /agui, let the client accept ``stall_after`` frames then stop draining (so the
    bounded stream queue backs up behind it), and finally disconnect. Returns the received chunks."""
    body = json.dumps(payload).encode()
    scope = _agui_scope()
    disconnect = asyncio.Event()
    gate = asyncio.Event()  # never set: the stalled client blocks here until the disconnect cancels it
    stalled = asyncio.Event()
    chunks: list[bytes] = []
    body_read = False

    async def receive():
        nonlocal body_read
        if not body_read:
            body_read = True
            return {"type": "http.request", "body": body, "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            if len(chunks) >= stall_after:
                # Block *before* appending, so a frame the stalled client never accepted is neither
                # counted here nor delivery-confirmed on the relay side — the two stay in lockstep.
                stalled.set()
                await gate.wait()
            chunks.append(message["body"])

    task = asyncio.ensure_future(app(scope, receive, send))
    await asyncio.wait_for(stalled.wait(), timeout=deadline)
    await asyncio.sleep(0.1)  # let the producer fill the bounded queue behind the stalled client
    disconnect.set()
    await asyncio.wait_for(task, timeout=deadline)
    return chunks


def _conv_row(db_conn, tenant: str, conversation_id: str):
    with db_conn.read() as view:
        return view.get(CONVERSATIONS, (tenant, conversation_id))


def _turn_count(db_conn, tenant: str, conversation_id: str) -> int:
    """Committed turns — written only inside ``_persist_turn``'s transaction, so a count of 1 is
    proof the persist worker ran to completion (unlike the conversation row, which exists from
    turn start)."""
    return len(_turn_rows(db_conn, tenant, conversation_id))


async def test_cancelled_turn_persists_only_delivered_frames(db_conn, tenant, monkeypatch):
    """A disconnect must persist only the frames the relay actually yielded — never the queue
    backlog the client never saw (the event log's 'what the user saw' invariant)."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setattr("rb2.core.runtime._STREAM_QUEUE_MAXSIZE", 4)  # tiny queue => backlog on disconnect
    adapter = BurstAdapter(burst=20)
    app = build_fastapi_app(adapters={"burst": adapter}, db=db_conn)

    async with app.router.lifespan_context(app):
        # Accept 3 frames (RUN_STARTED, TextMessageStart, one tick) then stall; the 20-frame burst
        # piles up in the 4-slot queue behind the stalled client before we disconnect.
        chunks = await _post_agui_stall_then_disconnect(
            app, _run_payload("conv-trunc", "burst", agent="burst"), stall_after=3
        )
        assert await _wait_for(lambda: _conv_row(db_conn, tenant, "conv-trunc") is not None)
        assert await _wait_for(lambda: _conv_row(db_conn, tenant, "conv-trunc")["status"] == "cancelled")

    persisted = _run_and_load_events(db_conn, tenant, "conv-trunc")
    delivered = [c for c in chunks if b"data:" in c]  # one SSE frame per body chunk
    assert len(delivered) == 3
    # Log-only user message (never streamed) + exactly the 3 frames the client saw. Without
    # truncation the queue backlog (far more than 3 of the 20 burst frames) would be persisted too.
    assert len(persisted) == 1 + len(delivered)


async def test_disconnect_during_persist_still_records_the_turn(db_conn, tenant, monkeypatch):
    """A disconnect that lands while the persistence worker is running must not abandon it: the turn
    is recorded in full and its connection is closed only after the worker finishes."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")

    import rb2.core.runtime as app_module

    original_persist = app_module._persist_turn

    def slow_persist(*args, **kwargs):
        time.sleep(0.3)  # widen the window so the disconnect lands mid-persist
        return original_persist(*args, **kwargs)

    monkeypatch.setattr(app_module, "_persist_turn", slow_persist)
    app = build_fastapi_app(adapters={"stub": StubAdapter()}, db=db_conn)

    async with app.router.lifespan_context(app):
        # The stub streams to completion (RUN_FINISHED), then the producer enters the slow persist;
        # disconnecting right after RUN_FINISHED cancels the task while that worker is in flight.
        await _post_agui_receive_until_then_disconnect(
            app, _run_payload("conv-persist", "hi", agent="stub"), marker=b"RUN_FINISHED"
        )
        # Wait on the turn's own usage row, not on the conversation row: the
        # registry row is written at turn start, so its presence — and its default 'active' status —
        # say nothing about whether the shielded persist worker ever finished. The `turns` row is
        # written only inside that worker's transaction, so it is the honest barrier here.
        assert await _wait_for(lambda: _turn_count(db_conn, tenant, "conv-persist") == 1)

    row = _conv_row(db_conn, tenant, "conv-persist")
    assert row["status"] == "active"  # the completed run is recorded, not lost to the disconnect
    # the persist worker ran to completion (memory advanced)
    assert len(_journal_rows(db_conn, tenant, "conv-persist")) == 1

    types = [e["type"] for e in _run_and_load_events(db_conn, tenant, "conv-persist")]
    assert "RUN_STARTED" in types and "RUN_FINISHED" in types


def test_blob_download_forces_attachment(client, db_conn, tenant):
    from rb2.core.store import AguiStore
    from rb2.history.blobs import RecordBlobStore

    # A blob is only downloadable through a conversation that references it (per-user isolation) — link
    # it to the dev principal's own conversation before downloading.
    client.post("/agui", json=_run_payload("conv-blob", "hi"))
    data = b"# report\n\nhi"
    ref = RecordBlobStore(db_conn).put(data, "text/markdown", tenant_id=tenant)
    AguiStore(db_conn, sdk="stub").link_blobs(tenant, "conv-blob", [ref])

    resp = client.get(f"/blobs/{ref.removeprefix('blob://')}")
    assert resp.status_code == 200
    assert resp.content == data
    assert resp.headers["content-type"].startswith("text/markdown")
    # A client/agent-supplied media type must never render inline on this cookie-auth origin.
    assert resp.headers["content-disposition"] == "attachment"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert client.get("/blobs/deadbeef").status_code == 404


def test_blob_download_is_tenant_scoped(client, db_conn, tenant2):
    from rb2.history.blobs import RecordBlobStore

    # A blob owned by another tenant is invisible to this client's tenant — 404, not 200.
    ref = RecordBlobStore(db_conn).put(b"secret", "text/plain", tenant_id=tenant2)
    assert client.get(f"/blobs/{ref.removeprefix('blob://')}").status_code == 404


def test_delete_conversation_erases_it_end_to_end(client, db_conn, tenant):
    client.post("/agui", json=_run_payload("conv-del", "remember me"))
    assert _replay(client, "conv-del").status_code == 200

    assert _delete_conversation(client, "conv-del").status_code == 204

    assert _replay(client, "conv-del").status_code == 404
    assert client.get("/api/conversations").json()["conversations"] == []
    assert _delete_conversation(client, "conv-del").status_code == 404  # second delete: gone is gone
    # default policy tombstones the usage rows instead of dropping them
    with db_conn.read() as view:
        turn_keys = [key for key, _ in view.prefix(TURNS, tenant)]
    assert [key[1].startswith("deleted:") for key in turn_keys] == [True]


@pytest.mark.parametrize("factory", ["application", "compatibility"])
@pytest.mark.parametrize("erase_usage", ["tombstone", "delete"])
def test_application_erase_policy_reaches_runtime_through_http(db_conn, tenant, monkeypatch, factory, erase_usage):
    from rb2 import create_app

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("BASE_URL", "http://localhost:8000")
    options = {
        "adapters": {"stub": StubAdapter()},
        "db": db_conn,
        "extensions": {"web": WebChannel().extension()},
        "erase_usage": erase_usage,
    }
    app = create_app().fastapi(**options) if factory == "application" else build_fastapi_app(**options)
    with TestClient(app) as http:
        response = http.post("/agui", json=_run_payload("policy", "record this turn"))
        assert _sse_events(response.text)[-1]["type"] == "RUN_FINISHED"
        assert _delete_conversation(http, "policy").status_code == 204
        assert _replay(http, "policy").status_code == 404
    with db_conn.read() as view:
        assert view.prefix(AGUI_EVENTS, tenant) == []
        assert view.prefix(MEMORY_JOURNAL, tenant) == []
        for table in (TURNS, LLM_CALLS):
            rows = view.prefix(table, tenant)
            if erase_usage == "delete":
                assert rows == []
            else:
                assert len(rows) == 1
                key, row = rows[0]
                assert key[1].startswith("deleted:")
                assert row["input_tokens"] == 7


def test_erase_landing_mid_run_cannot_be_resurrected_by_the_late_persist(client, db_conn, tenant):
    """The user deletes the conversation while the agent is still answering: the stream finishes
    for the client, but the turn's persistence is dropped — the erased conversation stays gone
    instead of being recreated by the post-stream persist."""
    client.post("/agui", json=_run_payload("conv-race", "first", agent="eraser"))
    assert _replay(client, "conv-race").status_code == 200

    response = client.post("/agui", json=_run_payload("conv-race", "second", agent="eraser", run_id="run-2"))
    assert response.status_code == 200  # the in-flight stream itself completes normally

    assert _replay(client, "conv-race").status_code == 404
    assert client.get("/api/conversations").json()["conversations"] == []
    assert _run_and_load_events(db_conn, tenant, "conv-race") == []  # nothing persisted after the erase
    assert _conv_row(db_conn, tenant, "conv-race")["status"] == "deleted"  # the gravestone held


def test_delete_is_scoped_to_the_callers_tenant(client, monkeypatch, tenant):
    client.post("/agui", json=_run_payload("conv-mine", "hello"))

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant + "-someone-else")  # the dev principal's tenant
    assert _delete_conversation(client, "conv-mine").status_code == 404  # not yours: not found

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    assert _delete_conversation(client, "conv-mine").status_code == 204


@pytest.fixture
def dependents_client(db_conn, tenant, monkeypatch):
    """An app whose demo extension names, as dependents of a conversation, the rows whose registry
    metadata says ``derived_from`` it — the test-only stand-in for an extension's own index."""

    def derived_from(view, tenant_id, conversation_id):
        return [
            DependentConversation(key[1], "demo", row["title"])
            for key, row in view.prefix(CONVERSATIONS, tenant_id)
            if (row["metadata"] or {}).get("derived_from") == conversation_id
        ]

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    app = build_fastapi_app(
        adapters={"stub": StubAdapter()},
        db=db_conn,
        extensions={
            "web": WebChannel().extension(),
            "demo": Extension(id="demo", data=Data(erasure=Erasure(dependents=derived_from))),
        },
    )
    with TestClient(app) as http:
        http.post("/agui", json=_run_payload("src", "the source"))
        http.post("/agui", json=_run_payload("dep", "the excerpt"))
        with db_conn.write_sync(CORE.module_id) as txn:
            row = txn.get(CONVERSATIONS, (tenant, "dep"))
            row["metadata"] = {"derived_from": "src"}
            txn.put(CONVERSATIONS, (tenant, "dep"), row)
        yield http


def _dependents(client, conversation_id: str, **params):
    return client.get("/api/conversations/dependents", params={"conversation_id": conversation_id, **params})


def test_dependents_route_lists_what_an_erase_could_take_along(dependents_client):
    listed = _dependents(dependents_client, "src").json()["dependents"]

    assert [(d["conversation_id"], d["kind"]) for d in listed] == [("dep", "demo")]
    assert set(listed[0]) == {"conversation_id", "kind", "title"}
    assert _dependents(dependents_client, "dep").json()["dependents"] == []
    assert _replay(dependents_client, "dep").status_code == 200  # reading erased nothing


def test_dependents_route_is_owner_only(dependents_client, monkeypatch):
    assert _dependents(dependents_client, "nope").status_code == 404

    monkeypatch.setenv("RAGBITS_USER_ID", "someone-else")
    assert _dependents(dependents_client, "src").status_code == 404


def test_dependents_route_past_the_bound_answers_the_erases_refusal(dependents_client, monkeypatch):
    monkeypatch.setattr(retention, "MAX_ERASE_DEPENDENTS", 0)

    response = _dependents(dependents_client, "src")

    assert response.status_code == 409
    assert "at most 0 dependents" in response.json()["detail"]


def test_delete_without_the_flag_leaves_the_dependents(dependents_client):
    assert _delete_conversation(dependents_client, "src").status_code == 204

    assert _replay(dependents_client, "dep").status_code == 200


def _delete_with_dependents(client, conversation_id: str, **params):
    fingerprint = _dependents(client, conversation_id).json()["fingerprint"]
    return client.delete(
        "/api/conversations",
        params={"conversation_id": conversation_id, "dependents": "true", "fingerprint": fingerprint, **params},
    )


def test_delete_with_the_listings_fingerprint_erases_the_dependents_in_the_same_request(dependents_client):
    response = _delete_with_dependents(dependents_client, "src")

    assert response.status_code == 204
    assert _replay(dependents_client, "src").status_code == 404
    assert _replay(dependents_client, "dep").status_code == 404


@pytest.mark.parametrize(
    "params",
    [{"dependents": "true"}, {"fingerprint": "f1"}, {"dependents": "false", "fingerprint": "f1"}],
    ids=["opt-in-without-fingerprint", "fingerprint-without-opt-in", "fingerprint-with-opt-out"],
)
def test_delete_wants_the_opt_in_and_the_fingerprint_together(dependents_client, params):
    response = dependents_client.delete("/api/conversations", params={"conversation_id": "src", **params})

    assert response.status_code == 422
    assert _replay(dependents_client, "src").status_code == 200
    assert _replay(dependents_client, "dep").status_code == 200


def test_delete_ignores_dependent_ids_the_client_names(dependents_client, db_conn, tenant):
    dependents_client.post("/agui", json=_run_payload("bystander", "not a dependent"))

    response = _delete_with_dependents(dependents_client, "src", dependent_ids="bystander")

    assert response.status_code == 204
    assert _replay(dependents_client, "bystander").status_code == 200


def test_a_dependent_of_another_owner_refuses_the_listing_and_the_delete(dependents_client, db_conn, tenant):
    fingerprint = _dependents(dependents_client, "src").json()["fingerprint"]
    with db_conn.write_sync(CORE.module_id) as txn:
        row = txn.get(CONVERSATIONS, (tenant, "dep"))
        row["user_id"] = "someone-else"
        txn.put(CONVERSATIONS, (tenant, "dep"), row)

    listing = _dependents(dependents_client, "src")
    response = dependents_client.delete(
        "/api/conversations", params={"conversation_id": "src", "dependents": "true", "fingerprint": fingerprint}
    )

    assert listing.status_code == 409  # told before choosing, and a stranger's title never listed
    assert "belongs to someone else" in listing.json()["detail"]
    assert response.status_code == 409
    assert response.json()["detail"].endswith("nothing was erased")
    assert _replay(dependents_client, "src").status_code == 200
    assert _delete_conversation(dependents_client, "src").status_code == 204  # a plain erase still works


def test_delete_refuses_dependents_derived_after_the_listing(dependents_client, db_conn, tenant):
    fingerprint = _dependents(dependents_client, "src").json()["fingerprint"]
    dependents_client.post("/agui", json=_run_payload("dep-2", "derived after the owner was asked"))
    with db_conn.write_sync(CORE.module_id) as txn:
        row = txn.get(CONVERSATIONS, (tenant, "dep-2"))
        row["metadata"] = {"derived_from": "src"}
        txn.put(CONVERSATIONS, (tenant, "dep-2"), row)

    response = dependents_client.delete(
        "/api/conversations", params={"conversation_id": "src", "dependents": "true", "fingerprint": fingerprint}
    )

    assert response.status_code == 409
    assert "changed since they were listed" in response.json()["detail"]
    for cid in ("src", "dep", "dep-2"):
        assert _replay(dependents_client, cid).status_code == 200


def test_an_anonymous_caller_takes_its_ownerless_dependents_along(dependents_client, db_conn, tenant):
    with db_conn.write_sync(CORE.module_id) as txn:  # the source predates owner stamping
        row = txn.get(CONVERSATIONS, (tenant, "src"))
        row["user_id"] = None
        txn.put(CONVERSATIONS, (tenant, "src"), row)

    assert [d["conversation_id"] for d in _dependents(dependents_client, "src").json()["dependents"]] == ["dep"]
    response = _delete_with_dependents(dependents_client, "src")

    assert response.status_code == 204
    assert _replay(dependents_client, "dep").status_code == 404


def test_rename_conversation_end_to_end(client):
    client.post("/agui", json=_run_payload("conv-ren", "hello"))

    response = _rename_conversation(client, "conv-ren", "  My renamed chat  ")
    assert response.status_code == 200
    assert response.json() == {"conversation_id": "conv-ren", "title": "My renamed chat"}  # server-side strip

    listed = client.get("/api/conversations").json()["conversations"]
    assert listed[0]["title"] == "My renamed chat"


def test_rename_unknown_conversation_404s(client):
    assert _rename_conversation(client, "nope", "x").status_code == 404


def test_rename_is_scoped_to_the_callers_tenant(client, monkeypatch, tenant):
    client.post("/agui", json=_run_payload("conv-mine", "hello"))

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant + "-someone-else")  # the dev principal's tenant
    assert _rename_conversation(client, "conv-mine", "not yours").status_code == 404

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    assert _rename_conversation(client, "conv-mine", "mine").status_code == 200


def test_rename_rejects_empty_title(client):
    client.post("/agui", json=_run_payload("conv-blank", "hello"))
    original = _replay(client, "conv-blank").json()["title"]

    assert _rename_conversation(client, "conv-blank", "   ").status_code == 400

    assert _replay(client, "conv-blank").json()["title"] == original


def test_rename_rejects_over_length_title(client):
    client.post("/agui", json=_run_payload("conv-long", "hello"))
    original = _replay(client, "conv-long").json()["title"]

    response = _rename_conversation(client, "conv-long", "x" * 81)
    assert response.status_code == 400

    assert _replay(client, "conv-long").json()["title"] == original


def test_rename_of_an_erased_conversation_404s(client):
    """A gravestone reads as nonexistent for rename too — attaching a title to it would
    resurrect content on a dead conversation."""
    client.post("/agui", json=_run_payload("conv-x", "hello"))
    assert _delete_conversation(client, "conv-x").status_code == 204
    response = _rename_conversation(client, "conv-x", "back from the dead")
    assert response.status_code == 404


# --- per-user isolation: same tenant, different owner ------------------------------
# RAGBITS_USER_ID mirrors RAGBITS_TENANT_ID's role in the tenant-scoping tests above — the dev
# escape hatch's only way to simulate "a different caller" within the same tenant.


def test_list_conversations_is_scoped_to_the_callers_user(client, monkeypatch):
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    client.post("/agui", json=_run_payload("conv-alice", "hello"))

    monkeypatch.setenv("RAGBITS_USER_ID", "bob")
    client.post("/agui", json=_run_payload("conv-bob", "hi"))
    assert [c["conversation_id"] for c in client.get("/api/conversations").json()["conversations"]] == ["conv-bob"]

    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    assert [c["conversation_id"] for c in client.get("/api/conversations").json()["conversations"]] == ["conv-alice"]


def test_get_conversation_is_scoped_to_the_callers_user(client, monkeypatch):
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    client.post("/agui", json=_run_payload("conv-mine", "hello"))

    monkeypatch.setenv("RAGBITS_USER_ID", "bob")
    assert _replay(client, "conv-mine").status_code == 404  # exists, but not bob's

    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    assert _replay(client, "conv-mine").status_code == 200


def test_rename_is_scoped_to_the_callers_user(client, monkeypatch):
    client.post("/agui", json=_run_payload("conv-mine", "hello"))  # default dev user

    monkeypatch.setenv("RAGBITS_USER_ID", "someone-else")
    assert _rename_conversation(client, "conv-mine", "not yours").status_code == 404

    monkeypatch.setenv("RAGBITS_USER_ID", "dev")
    assert _rename_conversation(client, "conv-mine", "mine").status_code == 200


def test_delete_is_scoped_to_the_callers_user(client, monkeypatch):
    client.post("/agui", json=_run_payload("conv-mine", "hello"))  # default dev user

    monkeypatch.setenv("RAGBITS_USER_ID", "someone-else")
    assert _delete_conversation(client, "conv-mine").status_code == 404

    monkeypatch.setenv("RAGBITS_USER_ID", "dev")
    assert _delete_conversation(client, "conv-mine").status_code == 204


def test_agui_continuation_is_scoped_to_the_callers_user(client, db_conn, monkeypatch, tenant):
    """Reusing someone else's thread_id must refuse the run, not silently append to it."""
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    client.post("/agui", json=_run_payload("conv-mine", "first"))
    before = len(_run_and_load_events(db_conn, tenant, "conv-mine"))

    monkeypatch.setenv("RAGBITS_USER_ID", "bob")
    response = client.post("/agui", json=_run_payload("conv-mine", "second", run_id="run-2"))
    events = _sse_events(response.text)
    assert len(events) == 1 and events[0]["type"] == "RUN_ERROR" and events[0]["message"] == "conversation not found"

    # nothing bob sent was persisted into alice's conversation
    assert len(_run_and_load_events(db_conn, tenant, "conv-mine")) == before

    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    replay = _replay(client, "conv-mine").json()
    assert [t["user"]["content"] for t in replay["turns"]] == ["first"]  # bob's "second" never landed


def test_blob_download_is_scoped_to_the_callers_user(client, db_conn, monkeypatch, tenant):
    """A blob is downloadable only through a conversation the caller owns — via the
    conversation_blobs link written when the server stored the bytes."""
    from rb2.core.store import AguiStore
    from rb2.history.blobs import RecordBlobStore

    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    client.post("/agui", json=_run_payload("conv-mine", "hello"))

    attachment = RecordBlobStore(db_conn).put(b"attachment bytes", "image/png", tenant_id=tenant)
    AguiStore(db_conn, sdk="stub").link_blobs(tenant, "conv-mine", [attachment])

    monkeypatch.setenv("RAGBITS_USER_ID", "bob")
    assert client.get(f"/blobs/{attachment.removeprefix('blob://')}").status_code == 404

    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    assert client.get(f"/blobs/{attachment.removeprefix('blob://')}").status_code == 200


def test_blob_download_allows_every_owner_of_deduplicated_bytes(client, db_conn, monkeypatch, tenant):
    """Content-addressed dedup means one blob row can legitimately back attachments in several
    users' conversations — every conversation the server stored the bytes for gets a link, so
    every legitimate uploader can download it, not just the first (this is why ownership lives
    in per-conversation link rows, not a single denormalized owner column on `blobs`)."""
    from rb2.core.store import AguiStore
    from rb2.history.blobs import RecordBlobStore

    data = b"the same bytes, uploaded twice"
    ref_a = RecordBlobStore(db_conn).put(data, "image/png", tenant_id=tenant)

    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    client.post("/agui", json=_run_payload("conv-alice", "hi"))
    store = AguiStore(db_conn, sdk="stub")
    store.link_blobs(tenant, "conv-alice", [ref_a])

    monkeypatch.setenv("RAGBITS_USER_ID", "bob")
    client.post("/agui", json=_run_payload("conv-bob", "hi"))
    ref_b = RecordBlobStore(db_conn).put(data, "image/png", tenant_id=tenant)  # dedups to the same row
    assert ref_b == ref_a
    store.link_blobs(tenant, "conv-bob", [ref_b])

    assert client.get(f"/blobs/{ref_a.removeprefix('blob://')}").status_code == 200  # bob's own upload

    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    assert client.get(f"/blobs/{ref_a.removeprefix('blob://')}").status_code == 200  # alice's, same bytes


def test_upload_grants_download_to_the_uploader_only(client, monkeypatch):
    """End-to-end through /agui: attachment dehydration stores the bytes AND links them to the
    conversation in the same turn — the link, not the ref's presence in the log, is what
    authorizes GET /blobs."""
    data = b"real upload bytes"
    sha = hashlib.sha256(data).hexdigest()

    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    client.post("/agui", json=_upload_payload("conv-upload", "here you go", data))
    assert client.get(f"/blobs/{sha}").status_code == 200

    monkeypatch.setenv("RAGBITS_USER_ID", "bob")
    assert client.get(f"/blobs/{sha}").status_code == 404


def test_mentioning_a_blob_ref_grants_nothing(client, monkeypatch):
    """Per-user isolation's threat model: learning a blob id must never be sufficient. Writing the
    ref into your own transcript — as message text, or smuggled as a url-source attachment —
    must not make someone else's blob downloadable."""
    data = b"alice's secret attachment"
    sha = hashlib.sha256(data).hexdigest()
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    client.post("/agui", json=_upload_payload("conv-secret", "mine", data))

    monkeypatch.setenv("RAGBITS_USER_ID", "bob")
    client.post("/agui", json=_run_payload("conv-mention", f"see blob://{sha} and /blobs/{sha}"))
    smuggle = _run_payload("conv-smuggle", "look")
    smuggle["messages"][-1]["content"] = [
        {"type": "text", "text": "look"},
        {"type": "image", "source": {"type": "url", "value": f"/blobs/{sha}", "mimeType": "image/png"}},
    ]
    client.post("/agui", json=smuggle)

    assert client.get(f"/blobs/{sha}").status_code == 404


def test_blob_route_rejects_malformed_ids(client):
    # Anything that isn't a bare sha256 hexdigest cannot exist — 404 before any query runs.
    assert client.get("/blobs/%25").status_code == 404  # a LIKE metacharacter, historically
    assert client.get("/blobs/zz").status_code == 404
    assert client.get("/blobs/" + "A" * 64).status_code == 404  # hexdigest is lowercase


def test_null_owner_conversation_visible_only_while_auth_is_disabled(client, db_conn, tenant):
    """A conversation created with no principal (RAGBITS_AUTH_DISABLED, no login) has
    user_id = None. It stays visible under the dev escape hatch (auth is currently disabled
    too), but real per-user isolation only means something once real auth is in play — the
    scope here is the two owner-check call sites the dev escape hatch actually exercises."""
    from rb2.core.store import AguiStore

    store = AguiStore(db_conn, sdk="stub")
    with store.turn(tenant, "conv-orphan"):  # no user_id -> ownerless row
        store.append_events(tenant, "conv-orphan", 0, "r-0", [{"type": "RUN_STARTED"}])

    assert _replay(client, "conv-orphan").status_code == 200
    listed = client.get("/api/conversations").json()["conversations"]
    assert "conv-orphan" in [c["conversation_id"] for c in listed]


# --- audit hardening: pre-stream failures, body caps, teardown-window cancel ----------------------


def test_db_failure_at_turn_start_streams_run_error(db_conn, tenant, monkeypatch):
    """The database blinking at turn start (here: the pre-stream conversation load raising) must
    end the stream with a RUN_ERROR — not hang the SSE response forever with zero bytes (the
    producer used to die before queueing its sentinel)."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    from rb2.core.store import AguiStore

    fail = {"on": False}
    original = AguiStore.aget_conversation

    async def flaky_get(self, tenant_id, conversation_id):
        if fail["on"]:
            raise RuntimeError("storage failed at path=/var/lib/ragbits/ragbits.redb (simulated outage)")
        return await original(self, tenant_id, conversation_id)

    monkeypatch.setattr(AguiStore, "aget_conversation", flaky_get)
    app = build_fastapi_app(adapters={"stub": StubAdapter()}, db=db_conn)
    with TestClient(app) as test_client:
        fail["on"] = True
        response = test_client.post("/agui", json=_run_payload("conv-outage", "hello"))
        fail["on"] = False

    assert response.status_code == 200
    events = _sse_events(response.text)
    assert [e["type"] for e in events] == ["RUN_ERROR"]
    assert events[0]["code"] == "internal_error"
    # Generic by design: storage failures quote paths/refs, which must not reach the client.
    assert "simulated outage" not in events[0]["message"]


def test_unmaterializable_memory_streams_run_error(client, db_conn, tenant):
    """A conversation whose stored memory can't be materialized (a corrupt journal payload) must fail
    loudly with a RUN_ERROR, not end the stream silently with zero events."""
    assert client.post("/agui", json=_run_payload("conv-dangle", "turn one")).status_code == 200
    # Corrupt the journal: a payload that isn't valid JSON makes materialize() raise on the next
    # load (memory is a per-turn journal now, not a blob pointer). A high seq guarantees it's read.
    with db_conn.write_sync() as txn:
        txn.put(
            MEMORY_JOURNAL,
            (tenant, "conv-dangle", 999999),
            {"kind": "entry", "sdk": None, "sdk_version": None, "payload": b"not valid json", "created_at": now_utc()},
        )
    response = client.post("/agui", json=_run_payload("conv-dangle", "turn two", run_id="run-2"))
    events = _sse_events(response.text)
    assert [e["type"] for e in events] == ["RUN_ERROR"]
    assert events[0]["code"] == "internal_error"


def test_agui_malformed_body_is_a_422_not_a_500(client):
    # Invalid JSON: the client's fault, so a validation error — not a logged internal error.
    response = client.post("/agui", content=b"{not json", headers={"content-type": "application/json"})
    assert response.status_code == 422
    # Valid JSON that isn't a RunAgentInput.
    response = client.post("/agui", json={"threadId": 42})
    assert response.status_code == 422


def test_agui_body_over_the_request_cap_is_413(client, monkeypatch):
    monkeypatch.setenv("RAGBITS_MAX_REQUEST_BYTES", "256")
    response = client.post("/agui", json=_run_payload("conv-huge", "x" * 1024))
    assert response.status_code == 413


def test_agui_rejects_inline_data_smuggled_through_a_url_source(client, db_conn, tenant):
    """A url-source attachment carrying a data: URI dodges the data-source size caps — refused
    before anything is streamed, stored, or run; nothing lands in the event log."""
    payload = _run_payload("conv-smuggle-inline", "look")
    payload["messages"][-1]["content"] = [
        {"type": "text", "text": "look"},
        {"type": "image", "source": {"type": "url", "value": "data:image/png;base64," + "A" * 400_000}},
    ]
    response = client.post("/agui", json=payload)
    events = _sse_events(response.text)
    assert [e["type"] for e in events] == ["RUN_ERROR"]
    assert events[0]["code"] == "attachment_invalid"
    assert _run_and_load_events(db_conn, tenant, "conv-smuggle-inline") == []


def test_agui_rejects_an_undecodable_attachment_before_the_run(client, db_conn, tenant):
    """A data source that is not base64 has no bytes to store — dehydration used to drop it from the
    log while the adapter still forwarded the raw text to the model. Refused at the gate instead,
    before any blob is written or anything streamed."""
    payload = _run_payload("conv-undecodable", "look")
    payload["messages"][-1]["content"] = [
        {"type": "text", "text": "look"},
        {"type": "document", "source": {"type": "data", "value": "this is not base64!!", "mimeType": "text/plain"}},
    ]
    response = client.post("/agui", json=payload)
    events = _sse_events(response.text)
    assert [e["type"] for e in events] == ["RUN_ERROR"]
    assert events[0]["code"] == "attachment_invalid"
    assert "attachment-1" in events[0]["message"]
    assert _run_and_load_events(db_conn, tenant, "conv-undecodable") == []


def test_config_publishes_the_console_url_the_application_passes(db_conn, tenant, monkeypatch):
    """`ui.console_url` is the widget's *Admin console* link: absent unless the main
    file passes one — the launcher's `RAGBITS_CONSOLE_URL` never reaches the channel on its own.
    """
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("RAGBITS_CONSOLE_URL", "http://localhost:8000/admin/")
    silent = rb2.create_app().add_channel(WebChannel()).fastapi(adapters={"stub": StubAdapter()}, db=db_conn)
    with TestClient(silent) as client:
        assert client.get("/api/config").json()["ui"]["console_url"] == "/admin/"  # the default, not the env's

    application = rb2.create_app().set_console_url("https://ops.example/console/").add_channel(WebChannel())
    app = application.fastapi(adapters={"stub": StubAdapter()}, db=db_conn)
    with TestClient(app) as client:
        assert client.get("/api/config").json()["ui"]["console_url"] == "https://ops.example/console/"

    assert rb2.create_app().set_console_url("/x/").set_console_url(None).console_url() is None


def test_agui_enforces_the_applications_upload_limits_and_publishes_them(db_conn, tenant, monkeypatch):
    """What `/api/config` tells the composer and what the gate refuses are one object."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    application = (
        rb2.create_app().add_channel(WebChannel()).set_uploads(True, max_count=1, allowed_mime_types=["image/png"])
    )
    app = application.fastapi(adapters={"stub": StubAdapter()}, db=db_conn)
    with TestClient(app) as client:
        published = client.get("/api/config").json()["ui"]["upload_limits"]
        assert published["max_count"] == 1
        assert published["allowed_mime_types"] == ["image/png"]

        payload = _upload_payload("conv-limits-type", "look", b"PNG")
        payload["messages"][-1]["content"][1]["source"]["mimeType"] = "text/plain"
        events = _sse_events(client.post("/agui", json=payload).text)
        assert [e["type"] for e in events] == ["RUN_ERROR"]
        assert events[0]["code"] == "attachment_type_not_allowed"

        payload = _upload_payload("conv-limits-count", "look", b"PNG")
        payload["messages"][-1]["content"].append(dict(payload["messages"][-1]["content"][1]))
        events = _sse_events(client.post("/agui", json=payload).text)
        assert [e["type"] for e in events] == ["RUN_ERROR"]
        assert events[0]["code"] == "too_many_attachments"

        # within the limits the turn runs as before
        events = _sse_events(client.post("/agui", json=_upload_payload("conv-limits-ok", "look", b"PNG")).text)
        assert events[-1]["type"] == "RUN_FINISHED"
    assert _run_and_load_events(db_conn, tenant, "conv-limits-type") == []
    assert _run_and_load_events(db_conn, tenant, "conv-limits-count") == []


def _resume_payload(thread_id: str, parts: list[dict], run_id: str = "run-2") -> dict:
    """A run shaped like a confirmation resume: the user's message with its files, the assistant's
    interrupt summary trailing it, and one resolved ``resume`` entry."""
    payload = _run_payload(thread_id, "send it", run_id=run_id)
    payload["messages"] = [
        {"id": "u1", "role": "user", "content": [{"type": "text", "text": "send it"}, *parts]},
        {"id": "a1", "role": "assistant", "content": "I need your approval first."},
    ]
    payload["resume"] = [{"interruptId": "c-1", "status": "resolved", "payload": {"approved": True}}]
    return payload


def test_agui_judges_a_resumes_replayed_attachments_with_the_applications_limits(db_conn, tenant, monkeypatch):
    """A resume carries no new trailing message, so the gate used to skip it — and the replayed
    history is client-supplied, so a fabricated resume was the one path around the application's
    limits. Same limits, same refusal, before anything streams."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    application = rb2.create_app().set_uploads(True, max_count=1, allowed_mime_types=["image/png"])
    app = application.fastapi(adapters={"stub": StubAdapter()}, db=db_conn)
    png = {
        "type": "image",
        "source": {"type": "data", "value": base64.b64encode(b"PNG").decode(), "mimeType": "image/png"},
    }
    txt = {"type": "document", "source": {"type": "data", "value": "aGVsbG8=", "mimeType": "text/plain"}}
    with TestClient(app) as client:
        events = _sse_events(client.post("/agui", json=_resume_payload("conv-resume-type", [txt])).text)
        assert [e["type"] for e in events] == ["RUN_ERROR"]
        assert events[0]["code"] == "attachment_type_not_allowed"

        events = _sse_events(client.post("/agui", json=_resume_payload("conv-resume-count", [png, png])).text)
        assert [e["type"] for e in events] == ["RUN_ERROR"]
        assert events[0]["code"] == "too_many_attachments"

        # a genuine resume within the limits still runs
        events = _sse_events(client.post("/agui", json=_resume_payload("conv-resume-ok", [png])).text)
        assert events[-1]["type"] == "RUN_FINISHED"
    assert _run_and_load_events(db_conn, tenant, "conv-resume-type") == []
    assert _run_and_load_events(db_conn, tenant, "conv-resume-count") == []

    # ...and the application's per-file cap, below core's, holds on a resume as well
    small = rb2.create_app().set_uploads(True, max_bytes=2, max_total_bytes=2)
    with TestClient(small.fastapi(adapters={"stub": StubAdapter()}, db=db_conn)) as client:
        events = _sse_events(client.post("/agui", json=_resume_payload("conv-resume-size", [png])).text)
        assert [e["type"] for e in events] == ["RUN_ERROR"]
        assert events[0]["code"] == "attachment_too_large"
    assert _run_and_load_events(db_conn, tenant, "conv-resume-size") == []


class BlockingCloseAdapter:
    """Completes its stream normally, then blocks in ``aclose`` — the SDK-teardown window where a
    late disconnect used to unwind past persistence and drop the completed turn entirely."""

    sdk = "slowclose"

    def __init__(self) -> None:
        self.close_started = asyncio.Event()
        self.gate = asyncio.Event()  # never set: teardown hangs until the disconnect cancels it
        self.teardown_completed = False

    def stream(self, ctx):
        adapter = self

        class _Stream:
            def __init__(self) -> None:
                self._events = iter(
                    [
                        RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id),
                        TextMessageStartEvent(message_id="m1", role="assistant"),
                        TextMessageContentEvent(message_id="m1", delta="all done"),
                        TextMessageEndEvent(message_id="m1"),
                        RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id),
                    ]
                )

            def __aiter__(self):
                return self

            async def __anext__(self):
                try:
                    return next(self._events)
                except StopIteration:
                    raise StopAsyncIteration from None

            async def aclose(self):
                adapter.close_started.set()
                try:
                    await adapter.gate.wait()
                finally:
                    adapter.teardown_completed = True

        return _Stream()


async def test_disconnect_during_adapter_teardown_still_records_the_turn(db_conn, tenant, monkeypatch):
    """The stream ran to completion (RUN_FINISHED delivered); the client disconnects while the SDK
    is still tearing down in ``aclose``. The reply was delivered whole, so the disconnect only
    detaches the consumer: the turn is recorded as an ordinary completed turn, never
    unwound past persistence."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    adapter = BlockingCloseAdapter()
    app = build_fastapi_app(adapters={"slowclose": adapter}, db=db_conn)

    async with app.router.lifespan_context(app):
        body = json.dumps(_run_payload("conv-lateclose", "finish then hang", agent="slowclose")).encode()
        scope = _agui_scope()
        disconnect = asyncio.Event()
        chunks: list[bytes] = []
        body_read = False

        async def receive():
            nonlocal body_read
            if not body_read:
                body_read = True
                return {"type": "http.request", "body": body, "more_body": False}
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body" and message.get("body"):
                chunks.append(message["body"])

        task = asyncio.ensure_future(app(scope, receive, send))
        # The producer is parked in aclose, and the relay has delivered the whole stream.
        await asyncio.wait_for(adapter.close_started.wait(), timeout=5)
        assert await _wait_for(lambda: any(b"RUN_FINISHED" in c for c in chunks))
        disconnect.set()
        await asyncio.wait_for(task, timeout=5)

        assert await _wait_for(lambda: adapter.teardown_completed), "aclose teardown did not complete"

        def _turn_status():
            rows = _turn_rows(db_conn, tenant, "conv-lateclose")
            return rows[0] if rows else None

        assert await _wait_for(lambda: _turn_status() is not None), "the turn was never persisted"

    assert _turn_status()["status"] == "ok"
    # Everything the client actually received — through RUN_FINISHED — is in the log.
    types = [e["type"] for e in _run_and_load_events(db_conn, tenant, "conv-lateclose")]
    assert types[-1] == "RUN_FINISHED"


# --- audit hardening: loud env fallbacks, diagnostics URL scrubbing --------------------------------


def test_malformed_env_limits_warn_and_fall_back(monkeypatch, caplog):
    from rb2.bugreports import DEFAULT_BUG_REPORTS_PER_HOUR, bug_reports_per_hour
    from rb2.core.config import DEFAULT_MAX_REQUEST_BYTES, max_request_bytes

    monkeypatch.setenv("RAGBITS_BUG_REPORTS_PER_HOUR", "off")
    monkeypatch.setenv("RAGBITS_MAX_REQUEST_BYTES", "lots")
    with caplog.at_level("WARNING", logger="serve"):
        assert bug_reports_per_hour() == DEFAULT_BUG_REPORTS_PER_HOUR
        assert max_request_bytes() == DEFAULT_MAX_REQUEST_BYTES
    assert "RAGBITS_BUG_REPORTS_PER_HOUR" in caplog.text
    assert "RAGBITS_MAX_REQUEST_BYTES" in caplog.text


def test_diagnostics_url_drops_userinfo_query_and_fragment():
    from rb2.bugreports import Diagnostics

    diag = Diagnostics(url="https://user:hunter2@example.com/app?token=s3cret#frag")
    assert diag.url == "https://example.com/app"


# --- consolidated frontend serving (WebChannel.set_frontend / rb2.web.extension(frontend_dir=...)) ----


def _dist(tmp_path):
    """A minimal built frontend: an index.html shell plus one fingerprinted asset."""
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<!doctype html><div id=root>ragbits chat</div>")
    (tmp_path / "assets" / "index-abc123.js").write_text("console.log('chat')")
    return tmp_path


def test_frontend_dir_without_a_build_fails_at_boot(tmp_path):
    """A missing/unbuilt dist fails loudly at startup naming the fix — the same boot-time-validation
    policy as connections — instead of 404ing on first visit."""
    with pytest.raises(ValueError, match="index.html"):
        build_fastapi_app(
            extensions={"web": WebChannel(frontend_dir=tmp_path).extension()}
        )  # exists but has no index.html
    with pytest.raises(ValueError, match="index.html"):
        build_fastapi_app(extensions={"web": WebChannel(frontend_dir=tmp_path / "nope").extension()})


def test_frontend_is_served_same_origin_behind_the_api(db_conn, tenant, monkeypatch, tmp_path):
    """The whole point of the mount: UI and API on one origin. `/` is the app shell, an unknown
    extensionless path falls back to the shell (client-side routes reload cleanly), and the API
    surface always wins the match — including its 404s, which must never answer with HTML."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    app = build_fastapi_app(
        adapters={"stub": StubAdapter()},
        db=db_conn,
        extensions={"web": WebChannel(frontend_dir=_dist(tmp_path)).extension()},
    )
    with TestClient(app) as client:
        shell = client.get("/")
        assert shell.status_code == 200 and "ragbits chat" in shell.text

        # SPA fallback: an unknown extensionless path is the client's route, not the server's.
        assert "ragbits chat" in client.get("/some/client/route").text

        # The API keeps winning the match — and its 404s stay 404s, never the app shell.
        assert client.get("/api/config").headers["content-type"].startswith("application/json")
        assert client.get("/api/nope").status_code == 404
        assert client.get("/agui/nope").status_code == 404

        # A missing *file* is a broken build, not a route — real 404.
        assert client.get("/assets/index-abc123.js").status_code == 200
        assert client.get("/assets/missing.js").status_code == 404


class YieldsErrorAdapter(StubAdapter):
    """Reports failure by *yielding* a terminal RUN_ERROR instead of raising.

    The shape the Pydantic adapter has always had (the SDK swallows run exceptions into an event)
    and the one the ragbits ChatInterface path grew when v1's ``ErrorResponse`` became terminal.
    """

    sdk = "yields-error"

    async def _gen(self, ctx):
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        yield TextMessageContentEvent(message_id="m1", delta="partial")
        yield TextMessageEndEvent(message_id="m1")
        yield RunErrorEvent(message="the vector store is unreachable")


def test_an_adapter_that_yields_run_error_still_records_a_failed_turn(db_conn, tenant, monkeypatch):
    """Without this the turn recorded as `active` and collected post-commit hooks
    and an epilogue for a reply that never landed — the error was on the wire but nowhere else."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    app = build_fastapi_app(adapters={"yields-error": YieldsErrorAdapter()}, db=db_conn)
    with TestClient(app) as client:
        response = client.post("/agui", json=_run_payload("conv-yield", "hi", agent="yields-error"))

        events = _sse_events(response.text)
        # the adapter's own message reaches the client unchanged — not re-worded, not duplicated
        assert [e["type"] for e in events].count("RUN_ERROR") == 1
        assert events[-1]["type"] == "RUN_ERROR"
        assert events[-1]["message"] == "the vector store is unreachable"

        (row,) = _turn_rows(db_conn, tenant, "conv-yield")
        assert row["status"] == "error"
        assert row["error"] == "AdapterReportedError"

        assert _replay(client, "conv-yield").json()["status"] == "error"


class YieldsErrorThenRaisesAdapter(StubAdapter):
    """Yields a terminal RUN_ERROR and *then* raises — one failure, reported both ways.

    The generator-teardown shape: an SDK that reports its run failure as an event may still blow
    up unwinding afterwards. The turn failed exactly once."""

    sdk = "yields-then-raises"

    async def _gen(self, ctx):
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        yield RunErrorEvent(message="the vector store is unreachable")
        raise RuntimeError("teardown after the terminal event")


def test_a_raise_after_a_yielded_run_error_is_one_failure_not_two(db_conn, tenant, monkeypatch):
    """The yielded RUN_ERROR already classified the turn and fired the error hooks; the raise that
    follows must not fire them again, overwrite the classification, or emit a second error event."""
    from rb2.core.extension import Extension
    from rb2.core.hooks import TurnHooks

    class CountingHooks(TurnHooks):
        def __init__(self) -> None:
            self.errors: list[BaseException] = []

        def on_turn_error(self, ctx, exc) -> None:  # noqa: ANN001 — hook protocol
            self.errors.append(exc)

    hooks = CountingHooks()
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    app = build_fastapi_app(
        adapters={"yields-then-raises": YieldsErrorThenRaisesAdapter()},
        db=db_conn,
        extensions={"web": WebChannel().extension(), "counter": Extension(id="counter", turn=Turn(hooks=hooks))},
    )
    with TestClient(app) as client:
        response = client.post("/agui", json=_run_payload("conv-both", "hi", agent="yields-then-raises"))

        events = _sse_events(response.text)
        assert [e["type"] for e in events].count("RUN_ERROR") == 1
        assert events[-1]["message"] == "the vector store is unreachable"

        (row,) = _turn_rows(db_conn, tenant, "conv-both")
        assert row["status"] == "error"
        assert row["error"] == "AdapterReportedError"  # the event's classification, not the raise's

    assert len(hooks.errors) == 1
    assert type(hooks.errors[0]).__name__ == "AdapterReportedError"


# --- the application's own HTTP surface --------------------------------------


def _app_router() -> APIRouter:
    """An application's own routes, the shape a mounted v1 app brings."""
    router = APIRouter()

    @router.get("/api/bookmarks")
    async def bookmarks() -> list[dict]:
        return [{"id": "q1", "text": "how is memory stored?"}]

    return router


def test_an_application_router_is_served_alongside_ragbitss_own(db_conn, tenant, monkeypatch):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    app = build_fastapi_app(adapters={"stub": StubAdapter()}, db=db_conn, extra_routers=[(_app_router(), "")])

    with TestClient(app) as client:
        assert client.get("/api/bookmarks").json() == [{"id": "q1", "text": "how is memory stored?"}]
        # ragbits's own surface is untouched
        assert client.get("/health").json()["status"] == "ok"
        assert client.get("/api/conversations").status_code == 200


def test_a_route_colliding_with_ragbits_refuses_to_build(db_conn):
    """FastAPI matches in registration order, so the alternative is a route that silently never
    runs — found much later as a wrong-shaped response."""
    router = APIRouter()

    @router.get("/api/conversations")
    async def conversations() -> list:
        return []

    with pytest.raises(ValueError, match="collide with endpoints ragbits already serves") as exc:
        build_fastapi_app(adapters={"stub": StubAdapter()}, db=db_conn, extra_routers=[(router, "")])

    assert "GET /api/conversations" in str(exc.value)


def test_a_collision_is_caught_even_when_the_path_parameter_is_named_differently(db_conn):
    """`/api/share-links/{id}` and `/api/share-links/{token}` are different strings
    that match the same URL — comparing raw paths would wave the collision through."""
    router = APIRouter()

    @router.get("/api/share-links/{id}")
    async def one(id: str) -> dict:
        return {}

    with pytest.raises(ValueError, match="collide"):
        build_fastapi_app(adapters={"stub": StubAdapter()}, db=db_conn, extra_routers=[(router, "")])


def test_every_collision_is_reported_at_once(db_conn):
    router = APIRouter()

    @router.get("/api/conversations")
    async def conversations() -> list:
        return []

    @router.post("/api/feedback")
    async def feedback() -> dict:
        return {}

    with pytest.raises(ValueError) as exc:
        build_fastapi_app(adapters={"stub": StubAdapter()}, db=db_conn, extra_routers=[(router, "")])

    assert "GET /api/conversations" in str(exc.value)
    assert "POST /api/feedback" in str(exc.value)


def test_two_application_routers_claiming_one_path_refuse_to_build(db_conn):
    """The guard only ever compared against *ragbits's* routes, so the collision an app is most likely
    to actually hit — two of its own routers on one path — was waved through and one silently never
    ran. That is the same failure, from the other direction."""
    first, second = APIRouter(), APIRouter()

    @first.get("/api/bookmarks")
    async def one() -> list:
        return ["first"]

    @second.get("/api/bookmarks")
    async def two() -> list:
        return ["second"]

    with pytest.raises(ValueError, match="collide with each other") as exc:
        build_fastapi_app(adapters={"stub": StubAdapter()}, db=db_conn, extra_routers=[(first, ""), (second, "")])

    assert "GET /api/bookmarks" in str(exc.value)


def test_one_router_declaring_the_same_path_twice_refuses_to_build(db_conn):
    """Same shadowing, inside a single router — FastAPI keeps both and matches the first."""
    router = APIRouter()

    @router.get("/api/reports/{id}")
    async def by_id(id: str) -> dict:
        return {}

    @router.get("/api/reports/{report_id}")
    async def by_report_id(report_id: str) -> dict:
        return {}

    with pytest.raises(ValueError, match="collide with each other"):
        build_fastapi_app(adapters={"stub": StubAdapter()}, db=db_conn, extra_routers=[(router, "")])


def test_two_routers_on_distinct_prefixes_do_not_collide(db_conn, tenant, monkeypatch):
    """The same path under two prefixes is two different URLs — mounting both must still work, or
    the new check would refuse the very fix the error message recommends."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    first, second = APIRouter(), APIRouter()

    @first.get("/api/bookmarks")
    async def one() -> list[str]:
        return ["first"]

    @second.get("/api/bookmarks")
    async def two() -> list[str]:
        return ["second"]

    app = build_fastapi_app(adapters={"stub": StubAdapter()}, db=db_conn, extra_routers=[(first, "/a"), (second, "/b")])

    with TestClient(app) as client:
        assert client.get("/a/api/bookmarks").json() == ["first"]
        assert client.get("/b/api/bookmarks").json() == ["second"]


def test_a_prefix_resolves_a_collision(db_conn, tenant, monkeypatch):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    router = APIRouter()

    @router.get("/api/conversations")
    async def conversations() -> list[str]:
        return ["the app's own"]

    app = build_fastapi_app(adapters={"stub": StubAdapter()}, db=db_conn, extra_routers=[(router, "/app")])

    with TestClient(app) as client:
        assert client.get("/app/api/conversations").json() == ["the app's own"]
        # ragbits's own still answers on the unprefixed path
        assert client.get("/api/conversations").status_code == 200


def test_use_router_reaches_the_built_app():
    """The RagbitsApp-level seam, not just the factory parameter."""
    import rb2

    app = rb2.create_app()
    app.use_router(_app_router())

    assert len(app.routers()) == 1
    paths = {r.path for r, _ in app.routers() for r in [r.routes[0]]}
    assert paths == {"/api/bookmarks"}


def test_the_shutdown_budget_clips_what_teardown_may_still_spend(monkeypatch: pytest.MonkeyPatch) -> None:
    """uvicorn's ``timeout_graceful_shutdown`` bounds only its connection drain; the lifespan's own
    teardown — the replication drain, the background-task grace — runs after it and uvicorn bounds
    none of it. The contract's budget bounds the *process*, so every wait left in teardown is
    clipped to what remains of it (contract/agent-image/v1.md, "The process")."""
    from rb2.serve import lifecycle as serve_app

    monkeypatch.setattr(serve_app, "_shutdown_deadline", None)
    assert serve_app._remaining(20.0) == 20.0, "no budget stated: the wait keeps its own default"

    monkeypatch.setattr(serve_app, "_shutdown_deadline", time.monotonic() + 3.0)
    assert 2.0 < serve_app._remaining(20.0) <= 3.0, "a 20 s drain may not outlive a 3 s budget"
    assert serve_app._remaining(1.0) <= 1.0, "a shorter wait is clipped, never stretched"

    monkeypatch.setattr(serve_app, "_shutdown_deadline", time.monotonic() - 1.0)
    assert serve_app._remaining(20.0) == 0.0, "past the deadline nothing more may be spent"


@pytest.mark.parametrize("explicit", [False, True])
def test_disabled_uploads_reject_new_and_resumed_files_before_running_or_storing(
    db_conn, tenant, monkeypatch, explicit
):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    agent = StubAdapter()
    app = rb2.create_app().add_channel(WebChannel()).add_adapter(agent)
    if explicit:
        app.set_uploads(True).set_uploads(False)
    with TestClient(app.fastapi(db=db_conn)) as client:
        assert client.get("/api/config").json()["supports_upload"] is False
        upload = _upload_payload("disabled", "look", b"test")
        resume = _resume_payload("resumed", [upload["messages"][0]["content"][1]])
        for payload in (upload, resume):
            events = _sse_events(client.post("/agui", json=payload).text)
            assert [event["code"] for event in events] == ["uploads_disabled"]
            assert _replay(client, payload["threadId"]).status_code == 404
        assert agent.seen_memory == []


def test_invalid_mime_list_does_not_enable_uploads():
    app = rb2.create_app()
    with pytest.raises(ValueError, match="sequence"):
        app.set_uploads(allowed_mime_types="image/png")
    assert not app.uploads_enabled()
