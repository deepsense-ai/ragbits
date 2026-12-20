"""A ragbits v1 ``ChatInterface`` served end to end: real HTTP, real database, real extension.

The adapter unit tests stub the ``ragbits_chat`` extension by writing ``ctx.extras`` by hand. This
one does not: it drives two turns through the actual FastAPI app so the extension's ``before_turn``
load and ``in_commit`` write both really run, against the real turn transaction. That is the only
way to prove the thing a v1 app depends on and no unit test can see — that ``ChatContext.state``
and the conversation history survive from one HTTP request to the next.
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator

import pytest
import rb2
from fastapi.testclient import TestClient
from ragbits.chat.interface import ChatInterface
from ragbits.chat.interface.types import ChatContext, ChatResponseUnion
from rb2.adapters.ragbits import RagbitsChatAdapter, serve_chat_interface
from rb2.adapters.ragbits.state import STATE
from rb2.serve.app import build_fastapi_app


class Counter(ChatInterface):
    """Answers with the running count it kept in ``context.state`` — nothing else carries it."""

    async def chat(
        self, message: str, history: list[dict], context: ChatContext
    ) -> AsyncGenerator[ChatResponseUnion, None]:
        count = context.state.get("count", 0) + 1
        yield self.create_text_response(f"turn {count}, history {len(history)}")
        yield self.create_state_update({"count": count})


@pytest.fixture
def client(db_conn, tenant, monkeypatch):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    # ``sdk`` must match the adapter map key: a conversation is pinned to the sdk that answered its
    # first turn and looked up by it afterwards (``serve_chat_interface`` wires this for you).
    app = build_fastapi_app(adapters={"desk": RagbitsChatAdapter(interface=Counter(), sdk="desk")}, db=db_conn)
    with TestClient(app) as test_client:
        yield test_client


def _payload(thread_id: str, text: str, run_id: str) -> dict:
    return {
        "threadId": thread_id,
        "runId": run_id,
        "messages": [{"id": run_id, "role": "user", "content": text}],
        "tools": [],
        "context": [],
        "state": None,
        "forwardedProps": {"agent": "desk"},
    }


def _reply(response) -> str:
    events = [json.loads(line[len("data: ") :]) for line in response.text.splitlines() if line.startswith("data: ")]
    return "".join(e.get("delta", "") for e in events if e["type"] == "TEXT_MESSAGE_CONTENT")


def test_state_and_history_survive_between_requests(client, db_conn, tenant):
    thread = "conv-ragbits-chat"

    first = client.post("/agui", json=_payload(thread, "hello", "run-1"))
    assert first.status_code == 200
    # turn one: no stored state, no stored history
    assert _reply(first) == "turn 1, history 0"

    second = client.post("/agui", json=_payload(thread, "again", "run-2"))
    assert second.status_code == 200
    # turn two sees the state the extension committed AND the exchange the adapter journalled
    assert _reply(second) == "turn 2, history 2"

    with db_conn.read() as view:
        row = view.get(STATE, (tenant, thread))
    assert row["state"] == {"count": 2}


def test_erasing_the_conversation_takes_its_v1_state_with_it(client, db_conn, tenant):
    """The state is conversation content — a v1 app puts user data in it, so erasure must reach it."""
    thread = "conv-ragbits-erase"
    client.post("/agui", json=_payload(thread, "hello", "run-1"))
    with db_conn.read() as view:
        assert view.get(STATE, (tenant, thread)) is not None

    assert client.delete("/api/conversations", params={"conversation_id": thread}).status_code == 204

    with db_conn.read() as view:
        assert view.get(STATE, (tenant, thread)) is None


class Rated(ChatInterface):
    """Records what its own ``save_feedback`` was handed — a v1 app's analytics side."""

    received: list[tuple] = []

    async def chat(
        self, message: str, history: list[dict], context: ChatContext
    ) -> AsyncGenerator[ChatResponseUnion, None]:
        yield self.create_text_response("ok")

    async def save_feedback(self, message_id, feedback, payload=None) -> None:
        Rated.received.append((message_id, feedback.value, payload))


def test_a_rating_reaches_both_ragbits_feedback_and_the_v1_interface(db_conn, tenant, monkeypatch):
    """rb2-feedback stays the store of record; the v1 app is notified so its own analytics keep
    receiving what they did on v1."""
    import rb2
    from rb2.feedback.store import FEEDBACK

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    Rated.received.clear()

    app = rb2.create_app()
    serve_chat_interface(app, Rated, name="desk")

    with TestClient(app.fastapi(db=db_conn)) as client:
        thread = "conv-ragbits-feedback"
        response = client.post("/agui", json=_payload(thread, "hello", "run-1"))
        message_id = next(
            json.loads(line[len("data: ") :])["messageId"]
            for line in response.text.splitlines()
            if line.startswith("data: ") and json.loads(line[len("data: ") :])["type"] == "TEXT_MESSAGE_START"
        )
        rated = client.post(
            "/api/feedback",
            json={"conversation_id": thread, "message_id": message_id, "rating": "down", "comment": "wrong"},
        )
        assert rated.status_code == 200

    # stored by rb2-feedback...
    with db_conn.read() as view:
        assert view.get(FEEDBACK, (tenant, thread, message_id))["rating"] == "down"
    # ...and the v1 interface heard about it
    assert Rated.received == [(message_id, "dislike", {"category": None, "comment": "wrong"})]


def test_rejected_upload_never_reaches_chat_or_changes_continuation(db_conn, tenant, monkeypatch):
    calls = []

    class Validated(Counter):
        def __init__(self):
            self.upload_handler = self.validate

        async def validate(self, upload):
            raise ValueError("private validator details")

        async def chat(self, message, history, context):
            calls.append(message)
            async for response in super().chat(message, history, context):
                yield response

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    app = (
        rb2.create_app()
        .set_uploads()
        .fastapi(adapters={"desk": RagbitsChatAdapter(interface=Validated(), sdk="desk")}, db=db_conn)
    )
    with TestClient(app) as client:
        assert _reply(client.post("/agui", json=_payload("validated", "first", "one"))) == "turn 1, history 0"
        payload = _payload("validated", "bad upload", "two")
        payload["messages"][0]["content"] = [
            {"type": "text", "text": "bad upload"},
            {"type": "document", "source": {"type": "data", "value": "aGVsbG8=", "mimeType": "text/plain"}},
        ]
        response = client.post("/agui", json=payload)
        assert response.status_code == 200
        assert '"RUN_ERROR"' in response.text
        assert "private validator details" not in response.text
        assert _reply(response) == ""
        assert calls == ["first"]
        assert _reply(client.post("/agui", json=_payload("validated", "next", "three"))) == "turn 2, history 2"
