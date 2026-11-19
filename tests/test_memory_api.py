"""The memory extension end to end: the boot guarantee, the routes, and a turn's hooks.

Two servers are built: one where the app enabled memory with a cipher and the shipped
explicit-request extractor, and one where the extension is merely installed. The guarantees
under test are the ones the feature moved with: routes 404 when memory is off, enabling it
without a key refuses to boot, the text is encrypted at rest, and only the owning principal
reaches a row.
"""

from __future__ import annotations

import asyncio
import json
import logging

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
from rb2.memory import (
    MEMORY_TTL,
    PANEL_TYPES,
    ConsentMode,
    FernetMemoryCipher,
    MemoryCandidate,
    MemoryLayer,
    MemoryPolicy,
    MemoryProposal,
    MemoryProposalBusy,
    MemoryProvenance,
    MemoryRefused,
    MemoryScreenUnavailable,
    MemoryTurn,
    MemoryType,
    MemoryWithheld,
    NoMemoryCipher,
    SavedMemory,
    explicit_request_extractor,
    memory,
    memory_proposal_event,
)
from rb2.memory.messages import (
    MEMORY_FULL,
    MEMORY_OFF,
    MEMORY_OFF_IN_CONVERSATION,
    MEMORY_SCREEN_UNAVAILABLE,
    MEMORY_WITHHELD_BLANK,
    MEMORY_WITHHELD_CREDENTIAL,
)
from rb2.memory.policy import REMEMBERED_BLOCK
from rb2.memory.store import ENTRIES
from rb2.serve.app import build_fastapi_app
from rb2.web import WebChannel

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


CLIENT_DATA_REFUSAL = "This names a client, so it can't be kept as a memory."


class ScreeningPolicy(MemoryPolicy):
    """Refuses a text naming a client, as an application's redaction model would, and records
    every text it is shown. It cannot judge a text while its "model down", and breaks outright on
    "screen broken"."""

    def __init__(self) -> None:
        super().__init__(extractor=explicit_request_extractor)
        self.screened: list[str] = []

    async def screen(self, content: str) -> str | None:
        self.screened.append(content)
        if "model down" in content:
            raise MemoryScreenUnavailable("the redaction model timed out")
        if "screen broken" in content:
            raise RuntimeError("the screen is misconfigured")
        return CLIENT_DATA_REFUSAL if "Client A" in content else None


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
def screening_policy():
    return ScreeningPolicy()


@pytest.fixture
def screened_client(db_conn, tenant, monkeypatch, adapter, screening_policy):
    """A deployment whose policy screens what a person types in the panel (ADR 0192)."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    extensions = discover_extensions()
    extensions["memory"] = memory(cipher=FernetMemoryCipher(KEY), policy=screening_policy)
    app = build_fastapi_app(
        adapters={"stub": adapter}, db=db_conn, extensions={"web": WebChannel().extension(), **extensions}
    )
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def screened_ask_client(db_conn, tenant, monkeypatch, adapter, screening_policy):
    """A deployment that asks first and screens every memory text (ADR 0192)."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    extensions = discover_extensions()
    extensions["memory"] = memory(
        cipher=FernetMemoryCipher(KEY),
        policy=screening_policy,
        consent_default=ConsentMode.ASK,
        consent_allowed=(ConsentMode.ASK, ConsentMode.AUTO),
    )
    app = build_fastapi_app(
        adapters={"stub": adapter}, db=db_conn, extensions={"web": WebChannel().extension(), **extensions}
    )
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def ask_client(db_conn, tenant, monkeypatch, adapter):
    """A deployment that asks first by default and lets each user pick auto instead."""
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    extensions = discover_extensions()
    extensions["memory"] = memory(
        cipher=FernetMemoryCipher(KEY),
        policy=MemoryPolicy(extractor=explicit_request_extractor),
        consent_default=ConsentMode.ASK,
        consent_allowed=(ConsentMode.ASK, ConsentMode.AUTO),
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
    assert config["features"]["memory"]["consent"] == {"default": "auto", "allowed": ["auto"]}
    assert "memory" in config["ui"]["plugins"]


def test_the_feature_announces_the_categories_a_person_picks_and_how_long_each_lasts(client):
    announced = client.get("/api/config").json()["features"]["memory"]

    assert announced["panel_types"] == [memory_type.value for memory_type in PANEL_TYPES]
    assert MemoryType.INSTRUCTION.value not in announced["panel_types"]
    assert announced["type_lifetimes"] == {
        memory_type.value: None if lifetime is None else lifetime.days for memory_type, lifetime in MEMORY_TTL.items()
    }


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

    retyped = client.patch("/api/memory", json={"memory_id": body["id"], "type": "note"}).json()
    assert retyped["type"] == "note" and retyped["expires_at"] is not None and retyped["provenance"] == "user_edit"
    assert retyped["shareable"] is False
    shared = client.patch("/api/memory", json={"memory_id": body["id"], "shareable": True}).json()
    assert shared["shareable"] is True and shared["type"] == "note"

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


def test_the_panel_refuses_a_credential_and_blank_text_with_a_message(client):
    refused = client.post("/api/memory", json={"content": "My API_KEY=abcd1234efgh"})
    assert refused.status_code == 422 and refused.json()["detail"] == MEMORY_WITHHELD_CREDENTIAL
    blank = client.post("/api/memory", json={"content": "   "})
    assert blank.status_code == 422 and blank.json()["detail"] == MEMORY_WITHHELD_BLANK

    entry = client.post("/api/memory", json={"content": "Likes tea"}).json()
    edited = client.patch("/api/memory", json={"memory_id": entry["id"], "content": "my password: hunter2222"})
    assert edited.status_code == 422 and edited.json()["detail"] == MEMORY_WITHHELD_CREDENTIAL
    assert [m["content"] for m in client.get("/api/memory").json()["memories"]] == ["Likes tea"]
    unknown = client.patch("/api/memory", json={"memory_id": "nope", "content": "my password: hunter2222"})
    assert unknown.status_code == 404


def test_the_policys_screen_refuses_typed_text_with_its_message(screened_client):
    refused = screened_client.post("/api/memory", json={"content": "My favorite client is Client A"})
    assert refused.status_code == 422 and refused.json()["detail"] == CLIENT_DATA_REFUSAL

    entry = screened_client.post("/api/memory", json={"content": "Likes tea"}).json()
    edited = screened_client.patch("/api/memory", json={"memory_id": entry["id"], "content": "Likes tea with Client A"})
    assert edited.status_code == 422 and edited.json()["detail"] == CLIENT_DATA_REFUSAL
    assert [m["content"] for m in screened_client.get("/api/memory").json()["memories"]] == ["Likes tea"]


def test_the_screen_is_shown_only_new_text_that_ragbits_itself_would_keep(screened_client, screening_policy):
    entry = screened_client.post("/api/memory", json={"content": "Likes tea"}).json()
    screened_client.post("/api/memory", json={"content": "my password: hunter2222"})
    screened_client.patch("/api/memory", json={"memory_id": entry["id"], "type": "preference"})
    unknown = screened_client.patch("/api/memory", json={"memory_id": "nope", "content": "Likes coffee"})
    unknown_type = screened_client.patch("/api/memory", json={"memory_id": "nope", "type": "fact"})

    assert unknown.status_code == 404 and unknown_type.status_code == 404
    assert screening_policy.screened == ["Likes tea"]


def test_an_edit_that_keeps_the_text_is_not_screened_again_and_keeps_its_author(
    screened_client, screening_policy, db_conn, tenant
):
    service = screened_client.app.state.extension_states["memory"].service_for(db_conn)

    async def learned():
        return await service.store.acreate(
            tenant,
            "alice",
            content="Likes tea",
            memory_type=MemoryType.PREFERENCE,
            layer=MemoryLayer.INFERRED,
            provenance=MemoryProvenance.USER_TURN,
        )

    entry = screened_client.portal.call(learned)

    saved = screened_client.patch("/api/memory", json={"memory_id": entry.id, "content": " Likes tea "})

    assert saved.status_code == 200 and saved.json()["provenance"] == MemoryProvenance.USER_TURN.value
    assert screening_policy.screened == []


def test_a_screen_that_fails_stores_nothing(screened_client):
    with pytest.raises(RuntimeError):
        screened_client.post("/api/memory", json={"content": "Note while the screen broken"})

    assert screened_client.get("/api/memory").json()["memories"] == []


def test_a_screen_that_cannot_judge_typed_text_asks_the_person_to_try_again(screened_client):
    entry = screened_client.post("/api/memory", json={"content": "Likes tea"}).json()

    refused = screened_client.post("/api/memory", json={"content": "Note while the model down"})
    edited = screened_client.patch("/api/memory", json={"memory_id": entry["id"], "content": "Tea, model down"})

    assert refused.status_code == 422 and refused.json()["detail"] == MEMORY_SCREEN_UNAVAILABLE
    assert edited.status_code == 422 and edited.json()["detail"] == MEMORY_SCREEN_UNAVAILABLE
    assert [m["content"] for m in screened_client.get("/api/memory").json()["memories"]] == ["Likes tea"]


def test_a_turn_saves_no_candidate_the_screen_refuses(screened_client, screening_policy):
    response = screened_client.post("/agui", json=_run("conv-s", "Remember that my favorite client is Client A"))

    assert not [e for e in _sse(response.text) if e.get("name") == "memory.saved"]
    assert _withheld(response) == [{"reason": CLIENT_DATA_REFUSAL}]
    assert screened_client.get("/api/memory").json()["memories"] == []
    assert screening_policy.screened == ["my favorite client is Client A"]


def test_in_ask_mode_the_screen_refuses_a_candidate_before_it_is_proposed(screened_ask_client, screening_policy):
    response = screened_ask_client.post("/agui", json=_run("conv-s", "Remember that I report to Client A"))

    assert _proposed(response) == []
    assert _withheld(response) == [{"reason": CLIENT_DATA_REFUSAL}]
    assert screened_ask_client.get("/api/memory/proposals").json()["proposals"] == []
    assert screening_policy.screened == ["I report to Client A"]


def test_a_turn_whose_screen_cannot_judge_keeps_nothing_and_says_so(screened_ask_client):
    response = screened_ask_client.post("/agui", json=_run("conv-s", "Remember that I like tea, model down"))

    assert response.status_code == 200
    assert "RUN_FINISHED" in [e["type"] for e in _sse(response.text)]
    assert _proposed(response) == []
    assert _withheld(response) == [{"reason": MEMORY_SCREEN_UNAVAILABLE}]
    assert screened_ask_client.get("/api/memory/proposals").json()["proposals"] == []


def test_a_restatement_reinforces_without_being_screened(screened_client, screening_policy, db_conn, tenant):
    service = screened_client.app.state.extension_states["memory"].service_for(db_conn)

    async def learned():
        return await service.store.acreate(
            tenant,
            "alice",
            content="Likes tea",
            memory_type=MemoryType.PREFERENCE,
            layer=MemoryLayer.INFERRED,
            provenance=MemoryProvenance.USER_TURN,
        )

    entry = screened_client.portal.call(learned)

    screened_client.post("/agui", json=_run("conv-s", "Remember that likes tea."))

    [stored] = screened_client.get("/api/memory").json()["memories"]
    assert stored["id"] == entry.id and stored["reinforce_count"] == 1
    assert screening_policy.screened == []


def test_a_turn_keeps_no_credential_and_never_logs_it(client, caplog):
    caplog.set_level(logging.DEBUG)

    response = client.post("/agui", json=_run("conv-s", "Remember that my password: hunter2222"))

    assert not [e for e in _sse(response.text) if e.get("name") == "memory.saved"]
    assert client.get("/api/memory").json()["memories"] == []
    assert "hunter2222" not in caplog.text


def test_in_ask_mode_a_credential_is_never_proposed(ask_client):
    response = ask_client.post("/agui", json=_run("conv-s", "Remember that my password: hunter2222"))

    assert _proposed(response) == []
    assert _withheld(response) == [{"reason": MEMORY_WITHHELD_CREDENTIAL}]
    assert ask_client.get("/api/memory/proposals").json()["proposals"] == []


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


# --- consent modes (ADR 0191) ------------------------------------------------------------------------------


def _proposed(response) -> list[dict]:
    return [e["value"] for e in _sse(response.text) if e.get("type") == "CUSTOM" and e.get("name") == "memory.proposed"]


def _withheld(response) -> list[dict]:
    return [e["value"] for e in _sse(response.text) if e.get("type") == "CUSTOM" and e.get("name") == "memory.withheld"]


def test_a_turn_that_saves_its_memory_announces_nothing_withheld(ask_client):
    response = ask_client.post("/agui", json=_run("conv-s", "Remember that I review PRs in the morning."))

    assert len(_proposed(response)) == 1
    assert _withheld(response) == []


def test_a_default_outside_the_allowed_modes_refuses_the_declaration():
    with pytest.raises(ValueError, match="allowed"):
        memory(cipher=NoMemoryCipher(), consent_default=ConsentMode.ASK, consent_allowed=(ConsentMode.AUTO,))


def test_the_deployments_consent_modes_are_announced(ask_client):
    announced = ask_client.get("/api/config").json()["features"]["memory"]
    assert announced["consent"] == {"default": "ask", "allowed": ["ask", "auto"]}
    assert ask_client.get("/api/memory").json()["consent"] == "ask"


def test_in_ask_mode_a_turn_proposes_and_saving_stores_the_entry(ask_client):
    response = ask_client.post("/agui", json=_run("conv-ask", "Remember that I like tea."))

    [proposed] = _proposed(response)
    assert proposed["summary"] == "I like tea" and proposed["action"] == "create"
    assert not [e for e in _sse(response.text) if e.get("name") == "memory.saved"]
    assert ask_client.get("/api/memory").json()["memories"] == []
    listed = ask_client.get("/api/memory/proposals", params={"conversation_id": "conv-ask"}).json()["proposals"]
    assert [p["id"] for p in listed] == [proposed["proposal_id"]]

    accepted = ask_client.post("/api/memory/proposals/accept", json={"proposal_id": proposed["proposal_id"]})

    assert accepted.status_code == 200
    assert accepted.json()["memory"]["content"] == "I like tea"
    assert accepted.json()["memory"]["source_conversation_id"] == "conv-ask"
    assert [m["content"] for m in ask_client.get("/api/memory").json()["memories"]] == ["I like tea"]
    assert ask_client.get("/api/memory/proposals").json()["proposals"] == []
    again = ask_client.post("/api/memory/proposals/accept", json={"proposal_id": proposed["proposal_id"]})
    assert again.status_code == 404


def test_dismissing_a_proposal_stores_nothing(ask_client):
    [proposed] = _proposed(ask_client.post("/agui", json=_run("conv-d", "Remember that I like tea.")))

    dismissed = ask_client.post("/api/memory/proposals/dismiss", json={"proposal_id": proposed["proposal_id"]})

    assert dismissed.status_code == 204
    assert ask_client.get("/api/memory/proposals").json()["proposals"] == []
    assert ask_client.get("/api/memory").json()["memories"] == []


def test_a_proposal_is_answered_only_by_its_owner(ask_client, monkeypatch):
    [proposed] = _proposed(ask_client.post("/agui", json=_run("conv-o", "Remember that I like tea.")))
    monkeypatch.setenv("RAGBITS_USER_ID", "bob")

    assert ask_client.get("/api/memory/proposals").json()["proposals"] == []
    assert ask_client.get("/api/memory/proposals", params={"conversation_id": "conv-o"}).json()["proposals"] == []
    answer = {"proposal_id": proposed["proposal_id"]}
    assert ask_client.post("/api/memory/proposals/accept", json=answer).status_code == 404
    assert ask_client.post("/api/memory/proposals/dismiss", json=answer).status_code == 404
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")
    assert len(ask_client.get("/api/memory/proposals").json()["proposals"]) == 1


def test_saving_while_memory_is_off_is_refused_and_the_proposal_waits(ask_client):
    [proposed] = _proposed(ask_client.post("/agui", json=_run("conv-f", "Remember that I like tea.")))
    ask_client.put("/api/memory/switch", json={"enabled": False})

    refused = ask_client.post("/api/memory/proposals/accept", json={"proposal_id": proposed["proposal_id"]})

    assert refused.status_code == 422
    assert len(ask_client.get("/api/memory/proposals").json()["proposals"]) == 1
    assert ask_client.get("/api/memory").json()["memories"] == []


def test_an_update_whose_entry_was_deleted_is_dropped_on_save(ask_client, db_conn, tenant):
    entry = ask_client.post("/api/memory", json={"content": "Likes tea"}).json()
    service = ask_client.app.state.extension_states["memory"].service_for(db_conn)
    turn = MemoryTurn(tenant, "alice", "conv-u", "I like coffee now")
    candidate = MemoryCandidate(
        content="Likes coffee", type=MemoryType.PREFERENCE, action="update", target_id=entry["id"]
    )

    async def hold():
        return await service.hold(turn, [candidate])

    [proposal] = ask_client.portal.call(hold)
    ask_client.delete("/api/memory", params={"memory_id": entry["id"]})

    gone = ask_client.post("/api/memory/proposals/accept", json={"proposal_id": proposal.id})

    assert gone.status_code == 410
    assert ask_client.get("/api/memory/proposals").json()["proposals"] == []


def test_the_switch_carries_on_off_and_the_consent_mode_as_two_independent_fields(ask_client):
    assert set(ask_client.get("/api/memory").json()) == {"enabled", "consent", "memories"}

    off_ask = {"enabled": False, "consent": "ask"}
    assert ask_client.put("/api/memory/switch", json={"enabled": False}).json() == off_ask
    assert ask_client.put("/api/memory/switch", json={"consent": "auto"}).json() == {
        "enabled": False,
        "consent": "auto",
    }
    both = {"enabled": True, "consent": "ask"}
    assert ask_client.put("/api/memory/switch", json=both).json() == both


def test_a_switch_body_naming_a_half_as_null_changes_nothing(ask_client):
    ask_client.put("/api/memory/switch", json={"enabled": False})

    assert ask_client.put("/api/memory/switch", json={"consent": None}).json() == {"enabled": False, "consent": "ask"}
    assert ask_client.put("/api/memory/switch", json={"enabled": None}).json() == {"enabled": False, "consent": "ask"}


def test_the_switch_keeps_the_consent_mode_across_off_and_on(ask_client):
    on_auto = {"enabled": True, "consent": "auto"}
    assert ask_client.put("/api/memory/switch", json={"consent": "auto"}).json() == on_auto
    assert ask_client.put("/api/memory/switch", json={"enabled": False}).json() == {"enabled": False, "consent": "auto"}
    assert ask_client.put("/api/memory/switch", json={"enabled": True}).json() == on_auto

    response = ask_client.post("/agui", json=_run("conv-auto", "Remember that I like tea."))
    assert [e for e in _sse(response.text) if e.get("name") == "memory.saved"]
    assert not _proposed(response)


def test_the_switch_refuses_a_consent_mode_the_deployment_does_not_offer(client):
    assert client.put("/api/memory/switch", json={"consent": "ask"}).status_code == 422
    assert client.put("/api/memory/switch", json={"consent": "off"}).status_code == 422
    assert client.put("/api/memory/switch", json={"mode": "auto"}).status_code == 422
    assert client.put("/api/memory/switch", json={"enabled": False}).json() == {"enabled": False, "consent": "auto"}
    assert client.put("/api/memory/switch", json={}).json() == {"enabled": True, "consent": "auto"}


def test_clear_also_drops_the_callers_proposals(ask_client):
    ask_client.post("/agui", json=_run("conv-c", "Remember that I like tea."))

    assert ask_client.post("/api/memory/clear").status_code == 204
    assert ask_client.get("/api/memory/proposals").json()["proposals"] == []


def test_the_listing_reports_the_consent_mode_that_applies_while_memory_is_off(ask_client):
    ask_client.put("/api/memory/switch", json={"enabled": False})

    listing = ask_client.get("/api/memory").json()

    assert (listing["enabled"], listing["consent"]) == (False, "ask")


def test_saving_into_a_full_memory_is_refused_and_the_proposal_keeps_waiting(ask_client):
    [proposed] = _proposed(ask_client.post("/agui", json=_run("conv-full", "Remember that I like tea.")))
    ask_client.app.state.extension_states["memory"].policy.max_entries_per_user = 0

    refused = ask_client.post("/api/memory/proposals/accept", json={"proposal_id": proposed["proposal_id"]})

    assert refused.status_code == 422
    assert refused.json()["detail"] == MEMORY_FULL
    assert [p["id"] for p in ask_client.get("/api/memory/proposals").json()["proposals"]] == [proposed["proposal_id"]]


@pytest.mark.parametrize(
    ("switch_off", "expected"),
    [
        (lambda client: client.put("/api/memory/switch", json={"enabled": False}), MEMORY_OFF),
        (
            lambda client: client.put("/api/memory/conversation", json={"conversation_id": "conv-s", "disabled": True}),
            MEMORY_OFF_IN_CONVERSATION,
        ),
    ],
)
def test_a_refused_save_says_which_switch_is_off(ask_client, switch_off, expected):
    [proposed] = _proposed(ask_client.post("/agui", json=_run("conv-s", "Remember that I like tea.")))
    switch_off(ask_client)

    refused = ask_client.post("/api/memory/proposals/accept", json={"proposal_id": proposed["proposal_id"]})

    assert refused.status_code == 422 and refused.json()["detail"] == expected


def test_another_tenant_can_neither_see_nor_answer_a_proposal(ask_client, monkeypatch, tenant2):
    [proposed] = _proposed(ask_client.post("/agui", json=_run("conv-t", "Remember that I like tea.")))
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant2)

    answer = {"proposal_id": proposed["proposal_id"]}
    assert ask_client.get("/api/memory/proposals").json()["proposals"] == []
    assert ask_client.post("/api/memory/proposals/accept", json=answer).status_code == 404
    assert ask_client.post("/api/memory/proposals/dismiss", json=answer).status_code == 404


def _held(ask_client, db_conn, tenant, candidate: MemoryCandidate) -> MemoryProposal:
    service = ask_client.app.state.extension_states["memory"].service_for(db_conn)

    async def hold():
        return await service.hold(MemoryTurn(tenant, "alice", "conv-h", "said"), [candidate])

    [proposal] = ask_client.portal.call(hold)
    return proposal


def test_an_update_proposal_lists_and_announces_the_text_it_replaces(ask_client, db_conn, tenant):
    entry = ask_client.post("/api/memory", json={"content": "Likes tea"}).json()
    update = MemoryCandidate(content="Likes coffee", type=MemoryType.PREFERENCE, action="update", target_id=entry["id"])

    proposal = _held(ask_client, db_conn, tenant, update)

    [listed] = ask_client.get("/api/memory/proposals").json()["proposals"]
    assert listed["previous"] == "Likes tea"
    assert memory_proposal_event(proposal).value["previous"] == "Likes tea"


def test_a_waiting_proposal_the_screen_now_refuses_is_closed_when_saved(screened_ask_client, db_conn, tenant):
    proposal = _held(screened_ask_client, db_conn, tenant, MemoryCandidate(content="Favorite client is Client A"))

    refused = screened_ask_client.post("/api/memory/proposals/accept", json={"proposal_id": proposal.id})

    assert refused.status_code == 410 and refused.json()["detail"] == CLIENT_DATA_REFUSAL
    assert screened_ask_client.get("/api/memory/proposals").json()["proposals"] == []
    assert screened_ask_client.get("/api/memory").json()["memories"] == []


def test_a_waiting_proposal_keeps_waiting_while_the_screen_cannot_judge_it(screened_ask_client, db_conn, tenant):
    proposal = _held(screened_ask_client, db_conn, tenant, MemoryCandidate(content="Likes tea, model down"))

    refused = screened_ask_client.post("/api/memory/proposals/accept", json={"proposal_id": proposal.id})

    assert refused.status_code == 422 and refused.json()["detail"] == MEMORY_SCREEN_UNAVAILABLE
    [waiting] = screened_ask_client.get("/api/memory/proposals").json()["proposals"]
    assert waiting["id"] == proposal.id
    assert screened_ask_client.get("/api/memory").json()["memories"] == []


def _leaking(create, leaked: str):
    """Wrap a policy's ``create`` so it writes ``leaked`` with a credential appended, as a
    summarizing override that copied too much would."""

    async def summarized(store, tenant_id, user_id, *, content, **fields):
        written = f"{content}; my password: hunter2222" if content == leaked else content
        return await create(store, tenant_id, user_id, content=written, **fields)

    return summarized


def test_persist_refuses_withheld_text_alike_for_a_new_entry_and_an_update(client, db_conn, tenant):
    service = client.app.state.extension_states["memory"].service_for(db_conn)
    entry = client.post("/api/memory", json={"content": "Likes tea"}).json()
    turn = MemoryTurn(tenant, "alice", "conv-w", "said")

    async def persist(candidate: MemoryCandidate):
        existing = await service.store.alist(tenant, "alice")
        return await service.policy.persist(service.store, turn, candidate, existing)

    for candidate in (
        MemoryCandidate(content="my password: hunter2222"),
        MemoryCandidate(content="my password: hunter2222", action="update", target_id=entry["id"]),
    ):
        with pytest.raises(MemoryWithheld):
            client.portal.call(persist, candidate)
    assert [m["content"] for m in client.get("/api/memory").json()["memories"]] == ["Likes tea"]


def test_a_turn_drops_only_the_candidate_whose_written_text_is_withheld(client, db_conn, tenant, monkeypatch):
    service = client.app.state.extension_states["memory"].service_for(db_conn)
    monkeypatch.setattr(service.policy, "create", _leaking(service.policy.create, "Likes tea"))
    candidates = [MemoryCandidate(content="Likes tea"), MemoryCandidate(content="Likes coffee")]

    async def save():
        return await service.apply(MemoryTurn(tenant, "alice", "conv-w", "said"), candidates, [])

    saved = client.portal.call(save)

    assert [memory.content for memory in saved] == ["Likes coffee"]
    assert [m["content"] for m in client.get("/api/memory").json()["memories"]] == ["Likes coffee"]


def test_a_proposal_whose_written_text_is_withheld_is_closed_when_saved(ask_client, db_conn, tenant, monkeypatch):
    proposal = _held(ask_client, db_conn, tenant, MemoryCandidate(content="Likes tea"))
    service = ask_client.app.state.extension_states["memory"].service_for(db_conn)
    original = service.store.create_in

    def leaking(*args, **kwargs):
        kwargs["content"] = "password=super-secret-value-here"
        return original(*args, **kwargs)

    monkeypatch.setattr(service.store, "create_in", leaking)

    refused = ask_client.post("/api/memory/proposals/accept", json={"proposal_id": proposal.id})

    assert refused.status_code == 410 and refused.json()["detail"] == MEMORY_WITHHELD_CREDENTIAL
    assert ask_client.get("/api/memory/proposals").json()["proposals"] == []
    assert ask_client.get("/api/memory").json()["memories"] == []


def test_a_save_that_fails_keeps_the_proposal_waiting(ask_client, db_conn, tenant, monkeypatch):
    proposal = _held(ask_client, db_conn, tenant, MemoryCandidate(content="Likes tea"))
    service = ask_client.app.state.extension_states["memory"].service_for(db_conn)

    async def broken_write(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(service.policy, "persist", broken_write)

    async def accept():
        return await service.save_proposal(tenant, "alice", proposal.id)

    with pytest.raises(OSError):
        ask_client.portal.call(accept)
    assert [p["id"] for p in ask_client.get("/api/memory/proposals").json()["proposals"]] == [proposal.id]


def test_a_proposal_cleared_while_its_save_is_refused_stays_cleared(ask_client, db_conn, tenant, monkeypatch):
    proposal = _held(ask_client, db_conn, tenant, MemoryCandidate(content="Likes tea"))
    service = ask_client.app.state.extension_states["memory"].service_for(db_conn)
    service.policy.max_entries_per_user = 0
    listed = service.store.alist

    async def cleared_meanwhile(tenant_id: str, user_id: str):
        await service.store.adelete_proposals(tenant_id, user_id)
        return await listed(tenant_id, user_id)

    monkeypatch.setattr(service.store, "alist", cleared_meanwhile)

    async def accept():
        return await service.save_proposal(tenant, "alice", proposal.id)

    with pytest.raises(MemoryRefused):
        ask_client.portal.call(accept)
    assert ask_client.get("/api/memory/proposals").json()["proposals"] == []


def test_a_proposal_being_saved_answers_409_to_a_second_save_and_a_dismissal(ask_client, db_conn, tenant):
    proposal = _held(ask_client, db_conn, tenant, MemoryCandidate(content="Likes tea"))
    service = ask_client.app.state.extension_states["memory"].service_for(db_conn)

    async def claim():
        return await service.store.aclaim_proposal(tenant, "alice", proposal.id)

    ask_client.portal.call(claim)
    answer = {"proposal_id": proposal.id}

    assert ask_client.post("/api/memory/proposals/accept", json=answer).status_code == 409
    assert ask_client.post("/api/memory/proposals/dismiss", json=answer).status_code == 409


def test_an_update_whose_entry_goes_during_the_save_is_dropped_with_410(ask_client, db_conn, tenant, monkeypatch):
    entry = ask_client.post("/api/memory", json={"content": "Likes tea"}).json()
    update = MemoryCandidate(content="Likes coffee", type=MemoryType.PREFERENCE, action="update", target_id=entry["id"])
    proposal = _held(ask_client, db_conn, tenant, update)
    service = ask_client.app.state.extension_states["memory"].service_for(db_conn)

    async def target_deleted_meanwhile(*args, **kwargs):
        return None

    monkeypatch.setattr(service.policy, "persist", target_deleted_meanwhile)

    gone = ask_client.post("/api/memory/proposals/accept", json={"proposal_id": proposal.id})

    assert gone.status_code == 410
    assert ask_client.get("/api/memory/proposals").json()["proposals"] == []


def test_two_saves_of_one_proposal_store_one_entry(ask_client, db_conn, tenant):
    proposal = _held(ask_client, db_conn, tenant, MemoryCandidate(content="Likes tea"))
    service = ask_client.app.state.extension_states["memory"].service_for(db_conn)

    async def accept_twice():
        return await asyncio.gather(
            service.save_proposal(tenant, "alice", proposal.id),
            service.save_proposal(tenant, "alice", proposal.id),
            return_exceptions=True,
        )

    outcomes = ask_client.portal.call(accept_twice)

    saved = [outcome for outcome in outcomes if isinstance(outcome, SavedMemory)]
    refused = [outcome for outcome in outcomes if isinstance(outcome, LookupError | MemoryProposalBusy)]
    assert len(saved) == 1 and len(refused) == 1
    assert [m["content"] for m in ask_client.get("/api/memory").json()["memories"]] == ["Likes tea"]
