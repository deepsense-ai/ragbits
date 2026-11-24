"""The Insights quality workflow end to end (#512), on ``examples/insights_quality``.

One application, every Insights extension configured the way the example ships them, driven only
through public routes: conversations are classified, scored online and in a queued batch run by a
deterministic metric and the offline judge, rated 0-5 by their owners, read back in Analytics, and
compared with a simulation population that never touches production. Then the edges: a judge error,
erasure and retention, a restricted operator and another user, and an extension switched off.
"""

from __future__ import annotations

import importlib.util
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from launcher_credential import signed_user_headers
from rb2.analytics.access import SCOPE_ANALYTICS
from rb2.analytics.insights import CONTRACTS, conformance
from rb2.history.retention import erase_conversation
from rb2.serve import configuration

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "insights_quality"


def _example():
    spec = importlib.util.spec_from_file_location("insights_quality_example", EXAMPLE / "server.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _identity(application_launcher):
    return application_launcher


@pytest.fixture
def served(db_conn, launcher, monkeypatch):
    """The example as a launcher starts it, with only its own extensions installed."""
    monkeypatch.setattr(configuration, "discover_extensions", lambda: {})
    monkeypatch.delenv("RAGBITS_AUTH_DISABLED", raising=False)
    monkeypatch.delenv("INSIGHTS_JUDGE_MODEL", raising=False)
    # The example's scripted agent has no tools: it states that explicitly (see server.py).
    monkeypatch.setenv("RAGBITS_SCREENING_FAILURE_POLICY", "fail_open")
    example = _example()

    def make(**options):
        monkeypatch.setenv("RAGBITS_DISABLE_EXTENSIONS", options.pop("disable", ""))
        client = TestClient(example.build(sign_in=False, **options).fastapi(db=db_conn))
        client.launcher = launcher
        return client

    return make


# --- helpers over the public routes ---------------------------------------------------------------


def _chat(client, conversation_id: str, text: str, headers: dict) -> None:
    run = {
        "threadId": conversation_id,
        "runId": f"run-{time.monotonic_ns()}",
        "messages": [{"id": f"u-{time.monotonic_ns()}", "role": "user", "content": text}],
        "tools": [],
        "context": [],
        "state": None,
        "forwardedProps": {"agent": "support"},
    }
    answer = client.post("/agui", json=run, headers=headers)
    assert answer.status_code == 200, answer.text


def _console(client, method: str, path: str, scope: str, body=None):
    return client.request(method, path, json=body, headers=client.launcher.headers(scope))


def _query(client, dataset: str, filters=()) -> dict:
    answer = client.post(
        f"/api/analytics/datasets/{dataset}/query",
        json={"filters": list(filters)},
        headers=client.launcher.headers(SCOPE_ANALYTICS),
    )
    assert answer.status_code == 200, answer.text
    return answer.json()


def _rate(client, conversation_id: str, rating, headers: dict):
    return client.put(
        f"/api/feedback/conversations/{conversation_id}/rating",
        content=json.dumps({"rating": rating}).encode(),
        headers={**headers, "content-type": "application/json"},
    )


def _eventually(probe, timeout: float = 10.0):
    deadline = time.monotonic() + timeout
    while True:
        value = probe()
        if value or time.monotonic() > deadline:
            return value
        time.sleep(0.02)


def _mine(rows, tenant):
    return [row for row in rows if row.get("tenant_id") == tenant]


# --- the workflow -----------------------------------------------------------------------------------


def test_conversation_to_annotation_evaluation_rating_analytics_and_simulation(served, tenant):
    # A user of its own: the batch run selects by user, not among every conversation in the database.
    user = f"ada-{tenant}"
    ada = signed_user_headers(user, tenant)
    with served() as client:
        # An operator saves an online evaluation using both metrics before traffic arrives.
        saved = _console(
            client,
            "POST",
            "/api/console/evaluations/definitions",
            "evaluations-manage",
            {
                "name": "Support quality",
                "online": True,
                "filters": {"user_id": user},
                "metrics": [
                    {"id": "policy", "metric": "states_policy", "minimum": 1},
                    {"id": "helpful", "metric": "llm_judge.helpfulness", "minimum": 4},
                ],
            },
        )
        assert saved.status_code in (200, 201), saved.text
        definition_id = saved.json()["id"]

        # Production traffic: three conversations, one of which the scripted agent deflects.
        for conversation_id, text in (("refund", "I'd like a refund"), ("invoice", "Where is my invoice?")):
            _chat(client, conversation_id, text, ada)
        _chat(client, "joke", "Tell me a joke", ada)

        # Annotation: the native facts carry each conversation's current topic label.
        def topics():
            facts = client.get("/api/analytics/facts", headers=client.launcher.headers(SCOPE_ANALYTICS)).json()
            labels = {
                (f["conversation_id"], f["label"])
                for f in facts["annotations"]
                if f["tenant_id"] == tenant and f["dimension"] == "topic" and f["role"] == "main"
            }
            return labels if len(labels) == 3 else None

        assert _eventually(topics) == {("refund", "refunds"), ("invoice", "billing"), ("joke", "other")}

        # Online evaluation: latest score per conversation and check, both metrics, honest values.
        def online():
            rows = [
                r
                for r in _mine(_query(client, "evaluations.scores")["rows"], tenant)
                if r["definition_id"] == definition_id
            ]
            return rows if len(rows) == 6 else None

        rows = _eventually(online)
        assert rows, "online scores never arrived"
        scores = {(r["conversation_id"], r["metric_id"]): r for r in rows}
        assert scores[("refund", "policy")]["value"] == 1.0 and scores[("refund", "policy")]["passed"] is True
        assert scores[("refund", "helpful")]["value"] == 5.0
        assert scores[("joke", "helpful")]["value"] == 2.0 and scores[("joke", "helpful")]["passed"] is False
        assert {r["metric_version"] for r in rows if r["metric_id"] == "helpful"} == {"helpfulness@1"}
        assert all(r["status"] == "scored" and r["stale"] is False for r in rows)

        # Batch evaluation over the same population: a separate dataset, never mixed with online.
        run = _console(
            client, "POST", "/api/console/evaluations/runs", "evaluations-run", {"definition_id": definition_id}
        )
        assert run.status_code in (200, 201, 202), run.text
        run_id = run.json()["id"]
        finished = _eventually(
            lambda: (
                (r := _console(client, "GET", f"/api/console/evaluations/runs/{run_id}", "evaluations-read").json())[
                    "status"
                ]
                in ("completed", "error", "cancelled")
                and r
            )
        )
        assert finished["status"] == "completed", finished
        batch = [r for r in _query(client, "evaluations.batch_scores")["rows"] if r["run_id"] == run_id]
        assert {(r["conversation_id"], r["metric_id"]) for r in batch} >= set(scores)

        # Ratings: owner-only, 0 is a rating, unrated has no row.
        assert _rate(client, "refund", 5, ada).status_code == 200
        assert _rate(client, "invoice", 0, ada).status_code == 200
        ratings = _query(client, "feedback.conversation_ratings")
        mine = {r["conversation_id"]: r["rating"] for r in _mine(ratings["rows"], tenant)}
        assert mine == {"refund": 5, "invoice": 0}
        assert ratings["metrics"]["enabled"] == 1
        assert ratings["metrics"]["unrated"] >= 1  # "joke" is live and unrated

        # Simulation: a separate population with its own dataset; production rows do not change.
        before = len(_mine(_query(client, "evaluations.scores")["rows"], tenant))
        conversations_before = client.get(
            "/api/analytics/facts", headers=client.launcher.headers(SCOPE_ANALYTICS)
        ).json()["stats"]["total_conversations"]
        started = _console(
            client,
            "POST",
            "/api/console/simulations/runs",
            "simulations-run",
            {
                "target_id": "support-staging",
                "max_turns": 4,
                "scenario": {
                    "name": "Refund journey",
                    "persona": "A customer with a kettle to return",
                    "tasks": [{"goal": "Ask for a refund", "expected": "30 days"}],
                },
            },
        )
        assert started.status_code == 202, started.text
        runs = _eventually(lambda: [r for r in _query(client, "simulations.runs")["rows"] if r["complete"]])
        assert runs and runs[0]["outcome"] == "passed" and runs[0]["population"] == "simulation"
        assert "tenant_id" not in runs[0] and "conversation_id" not in runs[0]
        assert len(_mine(_query(client, "evaluations.scores")["rows"], tenant)) == before
        facts = client.get("/api/analytics/facts", headers=client.launcher.headers(SCOPE_ANALYTICS)).json()
        assert facts["stats"]["total_conversations"] == conversations_before  # no production conversation added

        # Analytics: every quality dataset is discovered, conforms, and readiness says so.
        discovery = client.get("/api/analytics/datasets", headers=client.launcher.headers(SCOPE_ANALYTICS)).json()
        ids = {d["id"] for d in discovery["datasets"]}
        assert set(CONTRACTS) | {"insights_demo.sample_week"} <= ids
        assert discovery["insights"]["state"] == "ready"
        assert all(check["ok"] for check in discovery["insights"]["checks"])
        assert discovery["layout"]["title"] == "Support quality"


def test_a_judge_error_is_an_error_row_never_a_zero(served, tenant):
    ada = signed_user_headers("ada", tenant)
    with served() as client:
        definition_id = _console(
            client,
            "POST",
            "/api/console/evaluations/definitions",
            "evaluations-manage",
            {"name": "Judge", "online": True, "metrics": [{"id": "helpful", "metric": "llm_judge.helpfulness"}]},
        ).json()["id"]
        _chat(client, "noise", "gibberish refund", ada)
        rows = _eventually(
            lambda: [
                r
                for r in _mine(_query(client, "evaluations.scores")["rows"], tenant)
                if r["definition_id"] == definition_id
            ]
        )
        assert rows and rows[0]["status"] == "error"
        assert rows[0]["value"] is None and rows[0]["passed"] is None and rows[0]["error"]
        assert _query(client, "evaluations.scores")["metrics"]["errors"] >= 1


def test_erasure_retention_and_restricted_callers(served, db_conn, tenant, tenant2):
    ada, bob = signed_user_headers("ada", tenant), signed_user_headers("bob", tenant)
    eve = signed_user_headers("eve", tenant2)
    with served() as client:
        definition_id = _console(
            client,
            "POST",
            "/api/console/evaluations/definitions",
            "evaluations-manage",
            {"name": "Policy", "online": True, "metrics": [{"id": "policy", "metric": "states_policy"}]},
        ).json()["id"]

        def own():
            rows = _mine(_query(client, "evaluations.scores")["rows"], tenant)
            return [r for r in rows if r["definition_id"] == definition_id]

        _chat(client, "kept", "I'd like a refund", ada)
        _chat(client, "erased", "Can I return this?", ada)
        assert _eventually(lambda: len(own()) == 2)
        assert _rate(client, "kept", 3, ada).status_code == 200
        assert _rate(client, "erased", 4, ada).status_code == 200

        # Another user of the tenant, and a user of another tenant, cannot rate Ada's conversation.
        assert _rate(client, "kept", 1, bob).status_code == 404
        assert _rate(client, "kept", 1, eve).status_code == 404
        assert _rate(client, "kept", 6, ada).status_code == 422

        # An analytics-only operator reaches no evaluation, simulation or annotation operation.
        analytics_only = client.launcher.headers(SCOPE_ANALYTICS)
        assert client.get("/api/console/evaluations", headers=analytics_only).status_code in (401, 403)
        assert client.get("/api/console/simulations", headers=analytics_only).status_code in (401, 403)
        assert client.post("/api/console/evaluations/runs", json={}, headers=analytics_only).status_code in (401, 403)

        # Erasing a conversation removes its scores and keeps a scrubbed rating that links nowhere.
        erase_conversation(db_conn, tenant, "erased")
        assert {r["conversation_id"] for r in own()} == {"kept"}
        ratings = _query(client, "feedback.conversation_ratings")["rows"]
        assert {r["conversation_id"]: r["rating"] for r in _mine(ratings, tenant)} == {"kept": 3}
        assert any(r["retained"] and r["rating"] == 4 and r["conversation_id"] is None for r in ratings)


def test_an_extension_switched_off_leaves_the_others_working(served, tenant):
    ada = signed_user_headers("ada", tenant)
    with served(disable="feedback") as client:
        discovery = client.get("/api/analytics/datasets", headers=client.launcher.headers(SCOPE_ANALYTICS)).json()
        ids = {d["id"] for d in discovery["datasets"]}
        assert "feedback.conversation_ratings" not in ids
        assert {"evaluations.scores", "evaluations.batch_scores", "simulations.runs"} <= ids
        assert (
            client.post(
                "/api/analytics/datasets/feedback.conversation_ratings/query",
                json={},
                headers=client.launcher.headers(SCOPE_ANALYTICS),
            ).status_code
            == 404
        )
        _chat(client, "c1", "I'd like a refund", ada)
        assert _rate(client, "c1", 3, ada).status_code == 404
    with served() as client:  # switched back on: the ratings are offered and read again
        _chat(client, "c2", "I'd like a refund", ada)
        assert _rate(client, "c2", 3, ada).status_code == 200
        assert _query(client, "feedback.conversation_ratings")["metrics"]["enabled"] == 1


def test_the_example_without_illustrative_data_and_every_provider_conforms(served):
    with served(illustrative=False) as client:
        discovery = client.get("/api/analytics/datasets", headers=client.launcher.headers(SCOPE_ANALYTICS)).json()
        assert "insights_demo.sample_week" not in {d["id"] for d in discovery["datasets"]}
    from rb2.analytics.providers import discover_dataset_providers

    provided = {d.id: d for datasets in discover_dataset_providers().values() for d in datasets}
    for dataset_id in CONTRACTS:
        assert conformance(provided[dataset_id]) == [], dataset_id
