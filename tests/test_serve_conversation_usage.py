"""``GET /api/conversations/usage?conversation_id=``: every billed call of a conversation, grouped by turn."""

from __future__ import annotations

import pytest
import rb2.shares
from ag_ui.core import (
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from fastapi.testclient import TestClient
from launcher_credential import signed_user_headers
from rb2.core.adapter import AppCut, MemoryStamp
from rb2.core.store import AguiStore, Permission
from rb2.serve.app import build_fastapi_app
from rb2.serve.configuration import resolve_extensions
from rb2.shares.store import ConversationShareStore

_SECRET = "test-usage-secret"
_STAMP = MemoryStamp(sdk="stub", version="1")
_CONVERSATION = "c1"


class SilentAdapter:
    sdk = "stub"

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        yield TextMessageContentEvent(message_id="m1", delta="hi")
        yield TextMessageEndEvent(message_id="m1")
        ctx.memory_outcome = AppCut(full=b"[]", stamp=_STAMP)
        yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)


def _bearer(user_id: str, tenant: str) -> dict[str, str]:
    return signed_user_headers(user_id, tenant)


def _run(text: str, run_id: str) -> dict:
    return {
        "threadId": _CONVERSATION,
        "runId": run_id,
        "messages": [{"id": run_id, "role": "user", "content": text}],
        "tools": [],
        "context": [],
        "state": None,
        "forwardedProps": {"agent": "stub"},
    }


def _call(**overrides) -> dict:
    return {"provider": "stub", "model": "stub-1", "input_tokens": 5, "output_tokens": 2} | overrides


@pytest.fixture
def client(db_conn, tenant, monkeypatch):
    monkeypatch.setenv("EMBED_SIGNING_SECRET", _SECRET)
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    extensions = resolve_extensions(overrides={"shares": rb2.shares.shares(allow_reply_grants=True)})
    app = build_fastapi_app(adapters={"stub": SilentAdapter()}, db=db_conn, extensions=extensions)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def seeded(client, db_conn, tenant) -> str:
    alice = _bearer("alice", tenant)
    client.post("/agui", json=_run("first question", "run-1"), headers=alice)
    client.post("/agui", json=_run("second " + "x" * 300, "run-2"), headers=alice)
    store = AguiStore(db_conn, sdk="stub")
    store.append_llm_calls(tenant, _CONVERSATION, 0, [_call(at="2026-10-14T10:00:00+00:00")])
    store.append_llm_calls(
        tenant,
        _CONVERSATION,
        1,
        [
            _call(at="2026-10-14T11:00:05+00:00", duration_ms=900),
            _call(at="2026-10-14T11:00:01+00:00", purpose="title"),
            _call(agent_id="compaction"),
        ],
    )
    return _CONVERSATION


def _usage(client: TestClient, conversation_id: str, user: str, tenant: str):
    return client.get(
        "/api/conversations/usage", params={"conversation_id": conversation_id}, headers=_bearer(user, tenant)
    )


def test_owner_reads_usage_grouped_by_turn(client, seeded, tenant) -> None:
    body = _usage(client, seeded, "alice", tenant).json()
    assert body["conversation_id"] == seeded
    assert [t["turn_index"] for t in body["turns"]] == [0, 1]
    assert body["turns"][0]["prompt"] == "first question"
    assert len(body["turns"][1]["prompt"]) == 200
    assert {c["purpose"] for c in body["turns"][1]["calls"]} == {None, "title", "compaction"}


def test_calls_are_ordered_by_time_with_undated_last(client, seeded, tenant) -> None:
    calls = _usage(client, seeded, "alice", tenant).json()["turns"][1]["calls"]
    assert [c["purpose"] for c in calls] == ["title", None, "compaction"]
    assert calls[1]["duration_ms"] == 900


def test_a_grantee_does_not_read_the_owners_usage(client, seeded, db_conn, tenant) -> None:
    ConversationShareStore(db_conn, allow_reply_grants=True).create_share(
        tenant, seeded, "bob", granted_by="alice", permission=Permission.READ
    )
    assert _usage(client, seeded, "bob", tenant).status_code == 404


def test_stranger_and_unknown_conversation_get_404(client, seeded, tenant) -> None:
    assert _usage(client, seeded, "mallory", tenant).status_code == 404
    assert _usage(client, "nope", "alice", tenant).status_code == 404


def test_missing_conversation_id_is_a_validation_error(client, tenant) -> None:
    assert client.get("/api/conversations/usage", headers=_bearer("alice", tenant)).status_code == 422


@pytest.fixture(autouse=True)
def launcher_application_identity(application_launcher):
    return application_launcher
