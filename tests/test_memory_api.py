"""The memory extension end to end: the boot guarantee, the routes, and a turn's hooks.

Two servers are built: one where the app enabled memory with a cipher and the shipped
explicit-request extractor, and one where the extension is merely installed. The guarantees
under test are the ones the feature moved with: routes 404 when memory is off, enabling it
without a key refuses to boot, the text is encrypted at rest, and only the owning principal
reaches a row.
"""

from __future__ import annotations

import json

import pytest
import rb2.memory
from ag_ui.core import (
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from rb2.core.adapter import AppCut, MemoryStamp
from rb2.core.extension import discover_extensions
from rb2.serve.app import build_fastapi_app
from rb2.web import WebChannel
from rb2.memory import FernetMemoryCipher, MemoryPolicy, NoMemoryCipher, explicit_request_extractor, memory
from rb2.memory.policy import REMEMBERED_BLOCK
from rb2.memory.store import ENTRIES

KEY = Fernet.generate_key().decode()
_STAMP = MemoryStamp(sdk="stub", version="1")


class StubAdapter:
    """Records what the model was handed ahead of the user message, then answers."""

    sdk = "stub"

    def __init__(self) -> None:
        self.turn_context: list[str] = []

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        self.turn_context.append(ctx.capabilities.render("turn"))
        yield RunStartedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        yield TextMessageContentEvent(message_id="m1", delta="noted")
        yield TextMessageEndEvent(message_id="m1")
        ctx.memory_outcome = AppCut(full=json.dumps([{"turn": 1}]).encode(), stamp=_STAMP)
        yield RunFinishedEvent(thread_id=ctx.run_input.thread_id, run_id=ctx.run_input.run_id)


def _run(thread_id: str, text: str, run_id: str = "run-1") -> dict:
    return {
        "threadId": thread_id,
        "runId": run_id,
        "messages": [{"id": "u1", "role": "user", "content": text}],
        "tools": [],
        "context": [],
        "state": None,
        "forwardedProps": {"agent": "stub"},
    }


def _sse(text: str) -> list[dict]:
    return [json.loads(line[len("data: ") :]) for line in text.splitlines() if line.startswith("data: ")]


@pytest.fixture
def adapter():
    return StubAdapter()


@pytest.fixture
def client(db_conn, tenant, monkeypatch, adapter):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    extensions = discover_extensions()
    extensions["memory"] = memory(
        cipher=FernetMemoryCipher(KEY), policy=MemoryPolicy(extractor=explicit_request_extractor)
    )
    app = build_fastapi_app(
        adapters={"stub": adapter}, db=db_conn, extensions={"web": WebChannel().extension(), **extensions}
    )
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def inert_client(db_conn, tenant, monkeypatch):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.delenv(rb2.memory.KEY_ENV, raising=False)
    monkeypatch.delenv(rb2.memory.ENABLED_ENV, raising=False)
    app = build_fastapi_app(
        adapters={}, db=db_conn, extensions={"web": WebChannel().extension(), **discover_extensions()}
    )
    with TestClient(app) as test_client:
        yield test_client


# --- the boot guarantee ----------------------------------------------------------------------------


def test_enabling_memory_without_a_key_refuses_to_boot(monkeypatch):
    monkeypatch.setenv(rb2.memory.ENABLED_ENV, "1")
    monkeypatch.delenv(rb2.memory.KEY_ENV, raising=False)
    with pytest.raises(RuntimeError, match="plaintext"):
        rb2.memory.extension()


def test_a_key_in_the_environment_turns_memory_on(monkeypatch):
    monkeypatch.setenv(rb2.memory.KEY_ENV, KEY)
    assert rb2.memory.extension().enabled is True


def test_the_declaration_requires_a_cipher_by_type():
    with pytest.raises(ValueError, match="MemoryCipher"):
        memory(cipher=None)  # type: ignore[arg-type]
    assert memory(cipher=NoMemoryCipher()).enabled is True


def test_installed_but_off_announces_nothing_and_serves_no_route(inert_client):
    assert inert_client.get("/api/config").json()["features"]["memory"] == {}
    assert inert_client.get("/api/memory").status_code == 404
    assert inert_client.post("/api/memory", json={"content": "x"}).status_code == 404
    assert inert_client.put("/api/memory/switch", json={"enabled": False}).status_code == 404


# --- the routes ----------------------------------------------------------------------------------------


def test_the_feature_is_announced_with_its_limits(client):
    config = client.get("/api/config").json()
    assert config["features"]["memory"]["enabled"] is True
    assert config["features"]["memory"]["max_content_chars"] == 280
    assert "memory" in config["ui"]["plugins"]


def test_a_note_round_trips_through_the_panel_routes(client, db_conn, tenant):
    created = client.post("/api/memory", json={"content": "  Call me Ada.  "})
    assert created.status_code == 201
    body = created.json()
    assert body["content"] == "Call me Ada." and body["provenance"] == "user_edit" and body["layer"] == "explicit"

    listing = client.get("/api/memory").json()
    assert listing["enabled"] is True
    assert [m["id"] for m in listing["memories"]] == [body["id"]]

    with db_conn.read() as view:
        assert b"Call me Ada" not in view.get(ENTRIES, (tenant, "alice", body["id"]))["content"]

    edited = client.patch("/api/memory", json={"memory_id": body["id"], "confidence": 0.6})
    assert edited.status_code == 200 and edited.json()["confidence"] == 0.6

    assert client.delete("/api/memory", params={"memory_id": body["id"]}).status_code == 204
    assert client.get("/api/memory").json()["memories"] == []


def test_a_foreign_or_missing_entry_is_a_non_disclosing_404(client, monkeypatch):
    mine = client.post("/api/memory", json={"content": "mine"}).json()["id"]
    monkeypatch.setenv("RAGBITS_USER_ID", "bob")
    assert client.get("/api/memory").json()["memories"] == []
    assert client.patch("/api/memory", json={"memory_id": mine, "content": "stolen"}).status_code == 404
    assert client.delete("/api/memory", params={"memory_id": mine}).status_code == 404
    assert client.delete("/api/memory", params={"memory_id": "nope"}).status_code == 404
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    assert client.get("/api/memory").json()["memories"][0]["content"] == "mine"


def test_clear_wipes_only_the_callers_corpus(client, monkeypatch):
    client.post("/api/memory", json={"content": "alice's"})
    monkeypatch.setenv("RAGBITS_USER_ID", "bob")
    client.post("/api/memory", json={"content": "bob's"})
    assert client.post("/api/memory/clear").status_code == 204
    assert client.get("/api/memory").json()["memories"] == []
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    assert len(client.get("/api/memory").json()["memories"]) == 1


def test_the_request_shapes_are_refused_at_the_boundary(client):
    assert client.post("/api/memory", json={"content": "x" * 281}).status_code == 422
    assert client.post("/api/memory", json={"content": "x", "user_id": "bob"}).status_code == 422
    assert client.patch("/api/memory", json={"memory_id": "a", "confidence": 2}).status_code == 422
    assert client.delete("/api/memory").status_code == 422


def test_the_conversation_switch_is_owner_scoped(client, monkeypatch):
    client.post("/agui", json=_run("conv-sw", "hello"))
    assert client.put("/api/memory/conversation", json={"conversation_id": "conv-sw", "disabled": True}).json() == {
        "conversation_id": "conv-sw",
        "disabled": True,
    }
    assert client.get("/api/memory/conversation", params={"conversation_id": "conv-sw"}).json()["disabled"] is True
    monkeypatch.setenv("RAGBITS_USER_ID", "bob")
    assert (
        client.put("/api/memory/conversation", json={"conversation_id": "conv-sw", "disabled": True}).status_code == 404
    )


def test_an_unidentified_caller_is_refused(db_conn, tenant, monkeypatch):
    from rb2.serve.identity import Principal, get_principal

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    extensions = discover_extensions()
    extensions["memory"] = memory(cipher=FernetMemoryCipher(KEY))
    app = build_fastapi_app(adapters={}, db=db_conn, extensions={"web": WebChannel().extension(), **extensions})
    app.dependency_overrides[get_principal] = lambda: Principal(user_id="", tenant_key=tenant)
    with TestClient(app) as anonymous:
        assert anonymous.get("/api/memory").status_code == 401
        assert anonymous.post("/api/memory", json={"content": "x"}).status_code == 401


# --- a turn -----------------------------------------------------------------------------------------------


def test_a_turn_injects_the_corpus_saves_a_request_and_marks_it(client, adapter, db_conn, tenant):
    client.post("/api/memory", json={"content": "Call me Ada."})

    response = client.post("/agui", json=_run("conv-1", "Remember that I review PRs in the morning."))

    # Injection: the note rode ahead of the user message, as a user-notes block.
    assert "Call me Ada." in adapter.turn_context[0] and "<user_notes>" in adapter.turn_context[0]
    # Extraction, after the commit: the request landed and the stream says so.
    saved = [e for e in _sse(response.text) if e.get("type") == "CUSTOM" and e.get("name") == "memory.saved"]
    assert len(saved) == 1 and saved[0]["value"]["summary"] == "I review PRs in the morning"
    listing = client.get("/api/memory").json()["memories"]
    stored = next(m for m in listing if m["content"] == "I review PRs in the morning")
    assert stored["provenance"] == "user_turn" and stored["source_conversation_id"] == "conv-1"
    assert stored["source_available"] is True
    # Telemetry: the injected note was counted, inside the turn transaction.
    note = next(m for m in listing if m["content"] == "Call me Ada.")
    assert note["use_count"] == 1

    # The next turn sees the extracted entry too, as reference material.
    client.post("/agui", json=_run("conv-1", "thanks", run_id="run-2"))
    assert "<user_memory>" in adapter.turn_context[1] and REMEMBERED_BLOCK.startswith("memory.")
    assert "I review PRs in the morning" in adapter.turn_context[1]


def test_a_restated_request_reinforces_instead_of_duplicating(client):
    client.post("/agui", json=_run("conv-r", "Remember that I like tea."))
    client.post("/agui", json=_run("conv-r", "Remember that I like tea.", run_id="run-2"))

    listing = client.get("/api/memory").json()["memories"]
    assert [m["content"] for m in listing] == ["I like tea"]
    assert listing[0]["reinforce_count"] == 1


def test_switching_memory_off_stops_injection_and_extraction(client, adapter):
    client.post("/api/memory", json={"content": "Call me Ada."})
    client.put("/api/memory/switch", json={"enabled": False})

    response = client.post("/agui", json=_run("conv-off", "Remember that I like tea."))

    assert adapter.turn_context[0] == ""
    assert not [e for e in _sse(response.text) if e.get("name") == "memory.saved"]
    assert [m["content"] for m in client.get("/api/memory").json()["memories"]] == ["Call me Ada."]
    assert client.get("/api/memory").json()["enabled"] is False


def test_a_conversation_switched_off_keeps_the_others_working(client, adapter):
    client.post("/api/memory", json={"content": "Call me Ada."})
    client.put("/api/memory/conversation", json={"conversation_id": "conv-quiet", "disabled": True})

    client.post("/agui", json=_run("conv-quiet", "Remember that I like tea."))
    client.post("/agui", json=_run("conv-loud", "hello"))

    assert adapter.turn_context[0] == "" and "Call me Ada." in adapter.turn_context[1]
    assert [m["content"] for m in client.get("/api/memory").json()["memories"]] == ["Call me Ada."]


def test_a_custom_policy_owns_persistence(db_conn, tenant, monkeypatch):
    """The worked example of the contract: an application that overrides one step."""
    from rb2.memory import MemoryCandidate, SavedMemory

    written: list[tuple[str, str]] = []

    class AuditedPolicy(MemoryPolicy):
        async def extract(self, turn, existing):
            return [MemoryCandidate(content=f"said: {turn.user_text}")]

        async def persist(self, store, turn, candidate, existing):
            written.append((turn.user_id, candidate.content))
            return SavedMemory("audit-1", candidate.content)

    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    extensions = discover_extensions()
    extensions["memory"] = memory(cipher=FernetMemoryCipher(KEY), policy=AuditedPolicy())
    app = build_fastapi_app(
        adapters={"stub": StubAdapter()}, db=db_conn, extensions={"web": WebChannel().extension(), **extensions}
    )
    with TestClient(app) as client:
        response = client.post("/agui", json=_run("conv-audit", "hi there"))

    assert written == [("alice", "said: hi there")]
    marker = next(e for e in _sse(response.text) if e.get("name") == "memory.saved")
    assert marker["value"] == {"memory_id": "audit-1", "summary": "said: hi there", "action": "create"}
