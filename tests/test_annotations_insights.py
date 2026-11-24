"""Annotations in the Insights area (#508, ``ragbits.insights.v1``): readiness on the status answer,
effective sources, configuration reload and switched-off dimensions, and the path from a classified
turn to the native ``annotations`` facts Analytics drills into.

The acceptance path runs end to end on a database of its own — readiness is a statement about the
whole conversation table, so the session-shared one (which other suites label) cannot answer it:

    no dimension → unconfigured; declare → no_data; classify a turn → ready; the facts carry the
    labels with honest roles; a broken classifier never fails the turn; a disallowed label never
    persists.
"""

from __future__ import annotations

import contextlib
import json
import pathlib
import time
from types import SimpleNamespace

import annotations_fixtures as fx
import pytest
from fastapi.testclient import TestClient
from launcher_credential import Launcher
from rb2.analytics import extension as analytics_extension
from rb2.analytics.access import SCOPE_ANALYTICS
from rb2.annotations import classify_annotations
from rb2.annotations.llm import AnnotationsDocument
from rb2.annotations.readiness import CONTRACT, EffectiveDimension, Labelled, Source, Trouble, readiness
from rb2.annotations.router import SCOPE_ANNOTATIONS
from rb2.annotations.serve import DimensionProvider, labelled_conversations
from rb2.annotations.serve import annotations as annotations_extension
from rb2.db import Database, apply_schemas
from rb2.history.tables import CONVERSATIONS
from rb2.serve.app import build_fastapi_app
from rb2.web import WebChannel
from test_serve_annotations import StubAdapter, _run_payload

_INSIGHTS = pathlib.Path(__file__).resolve().parents[1] / "contract/insights/v1"
READINESS_FIXTURE = json.loads((_INSIGHTS / "readiness.json").read_text())


# --- a database of its own ---------------------------------------------------------------------


@pytest.fixture
def fresh_db(tmp_path):
    from rb2.core.schemas import installed_schemas

    db = Database.open(tmp_path / "insights.redb")
    try:
        apply_schemas(db, installed_schemas())
        yield db
    finally:
        db.close()


@contextlib.contextmanager
def _served(db, monkeypatch, declared):
    """The app a launcher starts: annotations with ``declared`` dimensions plus analytics, both
    launcher-signed. Yields a client and a signer for each scope."""
    stub = Launcher()
    monkeypatch.setenv("RAGBITS_TENANT_ID", "t-insights")
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("RAGBITS_LAUNCHER", "1")
    monkeypatch.setenv("RAGBITS_LAUNCHER_PUBLIC_KEY", stub.public_key)
    monkeypatch.setenv("RAGBITS_INSTANCE_ID", stub.instance)
    # No launcher URL: the poller does not start, so the configured half stays empty.
    monkeypatch.delenv("RAGBITS_LAUNCHER_URL", raising=False)
    monkeypatch.delenv("RAGBITS_PROJECT_TOKEN", raising=False)
    analytics = analytics_extension()
    assert analytics.configure is not None
    analytics.configure(SimpleNamespace(agents=lambda: {"stub": object()}))
    app = build_fastapi_app(
        adapters={"stub": StubAdapter()},
        db=db,
        extensions={
            "web": WebChannel().extension(),
            "annotations": annotations_extension(**declared),
            "analytics": analytics,
        },
    )
    with TestClient(app) as client:
        yield client, stub
        deadline = time.monotonic() + 5
        while app.state.background_tasks and time.monotonic() < deadline:
            time.sleep(0.01)


def _drain(client: TestClient) -> None:
    deadline = time.monotonic() + 5
    while client.app.state.background_tasks and time.monotonic() < deadline:
        time.sleep(0.01)


def _status(client: TestClient, stub: Launcher) -> dict:
    response = client.get("/api/annotations/status", headers=stub.headers(SCOPE_ANNOTATIONS))
    assert response.status_code == 200, response.text
    return response.json()


def _stored(db, conversation_id: str) -> dict:
    with db.read() as view:
        row = view.get(CONVERSATIONS, ("t-insights", conversation_id))
    return ((row or {}).get("metadata") or {}).get("annotations") or {}


# --- acceptance: declare, classify, see it in the facts -----------------------------------------


def test_a_classified_multi_label_conversation_reaches_the_facts_with_honest_roles(fresh_db, monkeypatch):
    with _served(fresh_db, monkeypatch, fx.declared(with_broken=True)) as (client, stub):
        before = _status(client, stub)["insights"]
        assert before["state"] == "no_data"
        assert before["summary"] == "3 dimensions active, nothing classified yet"
        assert before["next_action"]["route"] == "annotations"

        for conversation_id, text in fx.SCRIPT:
            response = client.post("/agui", json=_run_payload(conversation_id, text))
            # A classifier that raises on every turn never fails one.
            assert response.status_code == 200
            _drain(client)

        after = _status(client, stub)
        assert after["insights"]["state"] == "ready"
        assert {d["name"]: d["source"] for d in after["effective"]} == {
            "broken": "declared",
            "language": "declared",
            "topic": "declared",
        }
        assert "dimension.topic" in {check["id"] for check in after["insights"]["checks"]}
        assert any(check["label"] == "topic (declared, v3)" for check in after["insights"]["checks"])

        facts = client.get("/api/analytics/facts", headers=stub.headers(SCOPE_ANALYTICS)).json()["annotations"]

    mine = {(row["dimension"], row["label"]): row for row in facts if row["conversation_id"] == fx.CONVERSATION}
    assert {key: (row["role"], row["time_exact"]) for key, row in mine.items()} == fx.EXPECTED_FACTS
    # Current is main + additional; a sticky seen label is not current and is not dated.
    assert mine[("topic", "account")]["is_current"] == 1
    assert mine[("topic", "refund")]["is_current"] == 0
    # The closed set held: the free-text quote the classifier returned was never stored anywhere.
    stored = _stored(fresh_db, fx.CONVERSATION)
    assert stored["topic"]["seen"] == ["account", "billing", "refund"]
    assert "broken" not in stored
    assert not any("user said" in json.dumps(record) for record in stored.values())
    assert all(row["label"] in fx.TOPIC_LABELS + fx.LANGUAGE_LABELS for row in facts)


def test_an_app_with_no_dimension_is_unconfigured_and_says_what_to_do(fresh_db, monkeypatch):
    with _served(fresh_db, monkeypatch, {}) as (client, stub):
        body = _status(client, stub)

    assert body["effective"] == []
    assert body["insights"] == {
        "contract": CONTRACT,
        "state": "unconfigured",
        "summary": "No dimension is active",
        "checks": [],
        "next_action": {"label": "Add a dimension", "route": "annotations", "permission": "admin:annotations:manage"},
    }


# --- the readiness decision --------------------------------------------------------------------


def _dim(name: str, source: Source = "configured", version: str = "1") -> EffectiveDimension:
    return EffectiveDimension(name=name, source=source, version=version, phase="after", labels=("a", "b"))


def test_readiness_matches_the_contracts_annotations_example():
    """The example the shell is built against (`contract/insights/v1/readiness.json`) is what this
    module answers for the same situation, byte for byte."""
    block = readiness(
        [_dim("outcome", "configured", "1"), _dim("topic", "declared", "3")],
        [],
        disabled=[],
        labelled=Labelled(found=False, scanned=12, complete=True),
    )
    expected = READINESS_FIXTURE["modules"]["annotations"]
    assert block["contract"] == expected["contract"]
    assert block["state"] == expected["state"]
    assert block["next_action"] == expected["next_action"]
    assert sorted(block["checks"], key=lambda c: c["id"]) == sorted(expected["checks"], key=lambda c: c["id"])


def test_a_failing_configured_dimension_is_a_failed_check_and_the_next_action():
    block = readiness(
        [_dim("mood")],
        [Trouble(name="mood", version="2", state="failing", detail="UserError: no key")],
        disabled=["topic"],
        labelled=Labelled(found=True, scanned=3, complete=True),
    )
    assert block["state"] == "ready"
    assert block["summary"] == "1 dimension active, 1 configured dimension switched off, 1 failing"
    assert block["checks"] == [
        {"id": "dimension.mood", "label": "mood (configured, v1)", "ok": False, "detail": "UserError: no key"}
    ]
    assert block["next_action"]["label"] == "Review failing dimensions"


def test_a_dimension_that_could_not_be_built_and_a_shadowed_one_are_both_named():
    block = readiness(
        [_dim("topic", "declared", "3")],
        [
            Trouble(name="intent", version="4", state="skipped", detail="ValueError: bad"),
            Trouble(name="topic", version="1", state="shadowed", detail="declared in code"),
        ],
        disabled=[],
        labelled=None,
    )
    ids = {check["id"]: check for check in block["checks"]}
    assert ids["dimension.topic"]["ok"] is True, "the declared dimension that won is healthy"
    assert ids["configured.topic"]["ok"] is False
    assert ids["dimension.intent"] == {
        "id": "dimension.intent",
        "label": "intent (configured, v4)",
        "ok": False,
        "detail": "ValueError: bad",
    }
    assert block["state"] == "no_data"
    assert block["summary"].endswith("labelled conversations not checked")


def test_a_scan_that_stopped_early_says_how_far_it_looked():
    block = readiness([_dim("mood")], [], disabled=[], labelled=Labelled(found=False, scanned=500, complete=False))
    assert block["summary"] == "1 dimension active, nothing classified in the 500 conversations checked"


def test_the_labelled_scan_is_bounded_and_says_whether_it_finished(fresh_db, monkeypatch):
    assert labelled_conversations(fresh_db) == Labelled(found=False, scanned=0, complete=True)
    with _served(fresh_db, monkeypatch, fx.declared()) as (client, _stub):
        client.post("/agui", json=_run_payload("c-plain", "hello"))
        client.post("/agui", json=_run_payload("c-second", "hello again"))
        _drain(client)
    assert labelled_conversations(fresh_db).found is True
    assert labelled_conversations(fresh_db, limit=1).scanned == 1


# --- configuration reload and switched-off dimensions -------------------------------------------


@pytest.fixture
def stub_model(monkeypatch):
    """Configured dimensions build a pydantic-ai Agent; TestModel answers the first label, offline."""
    import pydantic_ai
    from pydantic_ai.models.test import TestModel

    real = pydantic_ai.Agent
    monkeypatch.setattr(pydantic_ai, "Agent", lambda _m, **kw: real(TestModel(), **kw))


@pytest.mark.anyio
async def test_a_reload_switches_a_dimension_off_and_back_on_without_a_restart(stub_model):
    provider = DimensionProvider(fx.declared())
    text = fx.SCRIPT[0]

    provider.apply_document(AnnotationsDocument.model_validate(fx.document(1, fx.outcome_spec())))
    status = provider.status()
    assert {d["name"]: d["source"] for d in status["effective"]}["outcome"] == "configured"
    applied = await classify_annotations(provider.snapshot(), _turn(text[1]), "after")
    assert applied["outcome"].labels == ["resolved"]
    assert applied["outcome"].version == "1"

    # Switched off: kept in the record, gone from what a turn classifies with, named as switched off.
    provider.apply_document(AnnotationsDocument.model_validate(fx.document(2, fx.outcome_spec(enabled=False))))
    status = provider.status()
    assert "outcome" not in provider.snapshot()
    assert status["disabled"] == ["outcome"]
    assert "outcome" not in {d["name"] for d in status["effective"]}
    assert "1 configured dimension switched off" in status["insights"]["summary"]
    applied = await classify_annotations(provider.snapshot(), _turn(text[1]), "after")
    assert "outcome" not in applied

    # Back on, at a new taxonomy version the launcher stamped: the next turn carries it.
    provider.apply_document(AnnotationsDocument.model_validate(fx.document(3, fx.outcome_spec(version="2"))))
    applied = await classify_annotations(provider.snapshot(), _turn(text[1]), "after")
    assert applied["outcome"].version == "2"
    assert provider.status()["revision"] == 3


def test_a_declared_dimension_keeps_precedence_and_the_configured_one_is_reported(stub_model):
    provider = DimensionProvider(fx.declared())
    provider.apply_document(AnnotationsDocument.model_validate(fx.document(1, fx.outcome_spec(name="topic"))))

    status = provider.status()
    topic = next(d for d in status["effective"] if d["name"] == "topic")
    assert topic == {
        "name": "topic",
        "source": "declared",
        "version": "3",
        "phase": "after",
        "labels": list(fx.TOPIC_LABELS),
    }
    checks = {check["id"]: check for check in status["insights"]["checks"]}
    assert checks["dimension.topic"]["ok"] is True
    assert checks["configured.topic"]["ok"] is False
    assert provider.snapshot()["topic"].labels == fx.TOPIC_LABELS


def test_a_disabled_only_document_leaves_the_module_unconfigured(stub_model):
    provider = DimensionProvider()
    provider.apply_document(AnnotationsDocument.model_validate(fx.document(1, fx.outcome_spec(enabled=False))))

    block = provider.status()["insights"]
    assert block["state"] == "unconfigured"
    assert block["summary"] == "No dimension is active, 1 configured dimension switched off"


def _turn(text: str):
    from rb2.annotations import TurnText

    return TurnText(user_text=text, assistant_text="", conversation=text)
