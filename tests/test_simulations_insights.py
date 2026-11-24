"""Simulations in the Insights area (#510, ``contract/insights/v1.md``): a deterministic multi-task
scenario run, inspected, cancelled, recovered after an interruption and rerun from its recorded
scenario — and every run seen in the ``simulations.runs`` Analytics dataset, apart from production.

Driven through the real routes (``/api/console/simulations`` and ``/api/analytics/datasets``) on a
fresh embedded database per test, with the default in-record store.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone

import pytest
import rb2
from fastapi.testclient import TestClient
from rb2.analytics import analytics
from rb2.analytics.access import SCOPE_ANALYTICS
from rb2.analytics.insights import SIMULATION_RUNS, conformance
from rb2.db import Database, apply_schemas
from rb2.serve import configuration
from rb2.simulations import (
    SCHEMA,
    DatabaseSimulationStore,
    MemorySimulationStore,
    ScriptedSimulatedUser,
    SimulationRun,
    SimulationTarget,
    TargetReply,
    simulations,
)
from rb2.simulations.analytics import datasets

from .insights_fixtures import dataset_fixture

BASE = "/api/console/simulations"
DATASET = SIMULATION_RUNS.id

#: Released by a test to let a target blocked on it answer.
GATES: dict[str, asyncio.Event] = {}


async def support(request):
    """Deterministic: answers the refund question on the first try, the invoice one on the second,
    and never reports usage for a message about shipping (unknown tokens)."""
    text = request.message.lower()
    if "block" in text:
        await GATES.setdefault("block", asyncio.Event()).wait()
    if "refund" in text:
        return TargetReply(text="Your refund is approved.", input_tokens=10, output_tokens=5, tool_calls=["refunds"])
    if "invoice" in text:
        if any("invoice" in exchange.user.lower() for exchange in request.history):
            return TargetReply(text="Here is your invoice copy.", input_tokens=12, output_tokens=6)
        return TargetReply(text="Which invoice do you mean?", input_tokens=8, output_tokens=4)
    if "shipping" in text:
        return "Shipping takes three days."
    return TargetReply(text="I cannot help with that.", input_tokens=1, output_tokens=1)


def scenario(*tasks: tuple[str, str], name: str = "Support journey") -> dict:
    return {
        "name": name,
        "persona": "A customer who writes short messages",
        "tasks": [{"goal": goal, "expected": expected} for goal, expected in tasks],
    }


MULTI = scenario(("I want a refund", "refund is approved"), ("Send my invoice", "invoice copy"))


def body(target: str = "support", max_turns: int = 6, scenario_: dict | None = None, **extra) -> dict:
    return {"target_id": target, "scenario": scenario_ or MULTI, "max_turns": max_turns, **extra}


@pytest.fixture
def fresh_db(tmp_path):
    from rb2.core.schemas import installed_schemas

    db = Database.open(tmp_path / "simulations.redb")
    apply_schemas(db, installed_schemas())
    apply_schemas(db, {"simulations": SCHEMA})
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def build(fresh_db, launcher, monkeypatch):
    monkeypatch.setattr(configuration, "discover_extensions", lambda: {})
    monkeypatch.delenv("RAGBITS_DISABLE_EXTENSIONS", raising=False)
    GATES.clear()

    def make(*, staging_reason: str | None = None, store=None):
        app = rb2.create_app()
        app.use(
            simulations(
                SimulationTarget(id="support", title="Support (test)", respond=support),
                SimulationTarget(
                    id="staging",
                    title="Support (staging)",
                    respond=support,
                    readiness=lambda: staging_reason,
                ),
                simulated_user=ScriptedSimulatedUser(),
                store=store,
            )
        )
        app.use(analytics())
        client = TestClient(app.fastapi(db=fresh_db))
        client.launcher = launcher
        return client

    return make


def read(client):
    return client.launcher.headers("simulations-read")


def run_scope(client):
    return client.launcher.headers("simulations-run")


def start(client, payload) -> dict:
    answer = client.post(f"{BASE}/runs", json=payload, headers=run_scope(client))
    assert answer.status_code == 202, answer.text
    return answer.json()


def wait(client, run_id, until=lambda run: run["status"] not in ("queued", "running"), timeout=5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        run = client.get(f"{BASE}/runs/{run_id}", headers=read(client)).json()
        if until(run):
            return run
        time.sleep(0.01)
    raise AssertionError(f"run {run_id} never reached the expected state: {run}")


def query(client, filters=()) -> dict:
    answer = client.post(
        f"/api/analytics/datasets/{DATASET}/query",
        json={"filters": list(filters)},
        headers=client.launcher.headers(SCOPE_ANALYTICS),
    )
    assert answer.status_code == 200, answer.text
    return answer.json()


# --- the acceptance flow ---------------------------------------------------------------------------


def test_run_inspect_cancel_rerun_and_see_every_outcome_in_analytics(build):
    with build() as client:
        # A deterministic two-task scenario: the refund passes on turn 1, the invoice on turn 3.
        passed = wait(client, start(client, body())["id"])
        assert passed["status"] == "passed" and passed["outcome"] == "passed"
        assert [(t["task_index"], t["passed"]) for t in passed["turns"]] == [(0, True), (1, False), (1, True)]
        assert passed["scenario_version"].startswith("sha256:") and len(passed["scenario_version"]) == 19
        assert passed["rerun_of"] is None

        # Out of turns is its own outcome, not an error.
        short = wait(client, start(client, body(max_turns=2))["id"])
        assert (short["status"], short["outcome"], short["error"]) == ("failed", "turn_limit", None)

        # Cancel one mid-run: it keeps the turn it completed and ends cancelled.
        blocked = start(client, body(scenario_=scenario(("I want a refund", "refund"), ("block me please", "never"))))
        wait(client, blocked["id"], until=lambda run: len(run["turns"]) == 1)
        cancelled = client.post(f"{BASE}/runs/{blocked['id']}/cancel", headers=run_scope(client)).json()
        assert cancelled["status"] == "cancelled" and cancelled["outcome"] == "cancelled"
        assert len(cancelled["turns"]) == 1

        # Rerun the turn-limited run from its recorded scenario: linked, same scenario version.
        rerun = wait(client, start(client, {**body(max_turns=2), "rerun_of": short["id"]})["id"])
        assert rerun["rerun_of"] == short["id"]
        assert rerun["scenario_version"] == short["scenario_version"]
        assert rerun["outcome"] == "turn_limit"

        answer = query(client)
        rows = {row["run_id"]: row for row in answer["rows"]}
        assert set(rows) == {passed["id"], short["id"], blocked["id"], rerun["id"]}
        assert answer["metrics"] == {
            "runs": 4,
            "passed": 1,
            "turn_limit": 2,
            "cancelled": 1,
            "errors": 0,
            "in_progress": 0,
        }
        row = rows[passed["id"]]
        assert row == {
            **row,
            "target_id": "support",
            "scenario": "Support journey",
            "scenario_version": passed["scenario_version"],
            "status": "passed",
            "outcome": "passed",
            "tasks_total": 2,
            "tasks_passed": 2,
            "turns": 3,
            "max_turns": 6,
            "input_tokens": 30,
            "output_tokens": 15,
            "tool_calls": 1,
            "complete": True,
            "population": "simulation",
        }
        assert row["duration_ms"] >= 0 and row["mean_latency_ms"] >= 0
        assert rows[rerun["id"]]["rerun_of"] == short["id"]
        assert rows[short["id"]]["tasks_passed"] == 1
        # Filtering by the contract's filterable columns is the provider's job.
        only = query(client, [{"column": "outcome", "op": "eq", "value": "turn_limit"}])
        assert {r["run_id"] for r in only["rows"]} == {short["id"], rerun["id"]}
        assert only["metrics"]["runs"] == 2


def test_unknown_usage_stays_unknown_in_the_dataset(build):
    with build() as client:
        run = wait(client, start(client, body(scenario_=scenario(("Ask about shipping", "three days"))))["id"])
        assert run["turns"][0]["input_tokens"] is None
        (row,) = query(client, [{"column": "run_id", "op": "eq", "value": run["id"]}])["rows"]
        assert row["input_tokens"] is None and row["output_tokens"] is None
        assert row["tool_calls"] == 0 and row["mean_latency_ms"] is not None


def test_an_interrupted_run_is_recovered_as_an_error_and_counted(build, fresh_db):
    store = DatabaseSimulationStore(fresh_db)
    interrupted = SimulationRun(
        id="f" * 32,
        target_id="support",
        scenario=MULTI,
        max_turns=6,
        status="queued",
        created_at=datetime(2026, 11, 14, 10, 0, tzinfo=timezone.utc),
    )

    async def leave_running():
        await store.add(interrupted)
        await store.mark_running(interrupted.id)

    asyncio.run(leave_running())
    with build() as client:
        recovered = client.get(f"{BASE}/runs/{interrupted.id}", headers=read(client)).json()
        assert recovered["status"] == "error" and recovered["outcome"] == "error"
        assert recovered["error"] == "Simulation interrupted by server restart"
        (row,) = query(client)["rows"]
        assert (row["outcome"], row["complete"], row["turns"]) == ("error", True, 0)
        assert row["input_tokens"] is None and row["mean_latency_ms"] is None

        # A recovered run reruns from its recorded scenario like any other.
        rerun = wait(client, start(client, {**body(), "rerun_of": interrupted.id})["id"])
        assert rerun["outcome"] == "passed" and rerun["rerun_of"] == interrupted.id


def test_a_rerun_must_repeat_the_recorded_run(build):
    with build() as client:
        recorded = wait(client, start(client, body())["id"])
        changed = {**body(max_turns=5), "rerun_of": recorded["id"]}
        refused = client.post(f"{BASE}/runs", json=changed, headers=run_scope(client))
        assert refused.status_code == 409
        other = {**body(scenario_=scenario(("I want a refund", "refund"))), "rerun_of": recorded["id"]}
        assert client.post(f"{BASE}/runs", json=other, headers=run_scope(client)).status_code == 409
        unknown = client.post(f"{BASE}/runs", json={**body(), "rerun_of": "a" * 32}, headers=run_scope(client))
        assert unknown.status_code == 404
        malformed = client.post(f"{BASE}/runs", json={**body(), "rerun_of": "../x"}, headers=run_scope(client))
        assert malformed.status_code == 422


def test_rerun_from_the_service_replays_the_recorded_snapshot(build):
    with build(store=MemorySimulationStore()) as client:
        recorded = wait(client, start(client, body())["id"])
        service = client.app.state.extension_states["simulations"]
        rerun = client.portal.call(service.rerun, recorded["id"])
        assert rerun.rerun_of == recorded["id"] and rerun.scenario_version == recorded["scenario_version"]
        assert wait(client, rerun.id)["outcome"] == "passed"


# --- readiness ------------------------------------------------------------------------------------


def test_readiness_moves_from_no_data_to_ready_and_names_each_target(build):
    with build() as client:
        block = client.get(BASE, headers=read(client)).json()["insights"]
        assert block == {
            "contract": "ragbits.insights.v1",
            "state": "no_data",
            "summary": "2 of 2 targets ready, no runs yet",
            "checks": [
                {"id": "target.support", "label": "Support (test)", "ok": True},
                {"id": "target.staging", "label": "Support (staging)", "ok": True},
            ],
            "next_action": {"label": "Start a run", "route": "simulations", "permission": "admin:simulations:run"},
        }
        wait(client, start(client, body())["id"])
        block = client.get(BASE, headers=read(client)).json()["insights"]
        assert block["state"] == "ready" and block["summary"] == "2 targets, 1 run"


def test_an_unavailable_target_is_named_refused_and_points_at_a_next_action(build):
    with build(staging_reason="SUPPORT_STAGING_URL is not set") as client:
        described = client.get(BASE, headers=read(client)).json()
        staging = next(t for t in described["targets"] if t["id"] == "staging")
        assert staging == {**staging, "available": False, "detail": "SUPPORT_STAGING_URL is not set"}
        assert described["insights"]["state"] == "no_data"
        assert {
            "id": "target.staging",
            "label": "Support (staging)",
            "ok": False,
            "detail": "SUPPORT_STAGING_URL is not set",
        } in described["insights"]["checks"]
        refused = client.post(f"{BASE}/runs", json=body(target="staging"), headers=run_scope(client))
        assert refused.status_code == 409 and "SUPPORT_STAGING_URL is not set" in refused.json()["detail"]
        assert query(client)["metrics"]["runs"] == 0


def test_no_runnable_target_is_unconfigured(fresh_db, launcher, monkeypatch):
    monkeypatch.setattr(configuration, "discover_extensions", lambda: {})
    app = rb2.create_app()
    app.use(
        simulations(
            SimulationTarget(id="staging", title="Staging", respond=support, readiness=lambda: "No staging URL"),
            simulated_user=ScriptedSimulatedUser(),
        )
    )
    with TestClient(app.fastapi(db=fresh_db)) as client:
        block = client.get(BASE, headers=launcher.headers("simulations-read")).json()["insights"]
    assert block["state"] == "unconfigured"
    assert block["summary"] == "1 target registered, none can run"
    assert block["checks"] == [{"id": "target.staging", "label": "Staging", "ok": False, "detail": "No staging URL"}]
    assert block["next_action"] == {
        "label": "See why no target can run",
        "route": "simulations",
        "permission": "admin:simulations:read",
    }


def test_a_probe_that_raises_reads_as_unavailable_not_as_ready():
    target = SimulationTarget(id="x", title="X", respond=support, readiness=lambda: 1 / 0)
    assert target.unavailable() == "The target's readiness check failed"


# --- the dataset ----------------------------------------------------------------------------------


def test_the_provided_dataset_meets_the_contract_and_names_no_production_conversation():
    (dataset,) = datasets()
    assert dataset.id == DATASET and conformance(dataset) == []
    fixture = dataset_fixture(DATASET)
    assert [c.descriptor() for c in dataset.columns] == fixture["columns"]
    assert not {c.role for c in dataset.columns} & {"conversation_tenant", "conversation_id"}
    assert not {c.name for c in dataset.columns} & {"tenant_id", "conversation_id", "user_id"}


def test_the_dataset_is_unknown_not_empty_while_simulations_are_not_running():
    from rb2.analytics.dataset_router import QueryBody, run_dataset

    (dataset,) = datasets()
    answer = asyncio.run(run_dataset(dataset, QueryBody(), db=None, operator=None))
    assert answer["rows"] == [] and answer["stats"]["complete"] is False
    assert set(answer["metrics"].values()) == {None}


def test_a_disabled_extension_contributes_no_dataset(fresh_db, launcher, monkeypatch):
    monkeypatch.setattr(configuration, "discover_extensions", lambda: {})
    app = rb2.create_app()
    app.use(simulations(SimulationTarget(id="s", title="S", respond=support), simulated_user=ScriptedSimulatedUser()))
    app.use(analytics())
    app.disable("simulations")
    with TestClient(app.fastapi(db=fresh_db)) as client:
        listed = client.get("/api/analytics/datasets", headers=launcher.headers(SCOPE_ANALYTICS)).json()
        assert DATASET not in {d["id"] for d in listed["datasets"]}
        refused = client.post(
            f"/api/analytics/datasets/{DATASET}/query", json={}, headers=launcher.headers(SCOPE_ANALYTICS)
        )
        assert refused.status_code == 404


def test_every_store_keeps_rerun_of_and_an_old_sqlite_file_gains_the_column(tmp_path, fresh_db):
    import sqlite3

    from rb2.simulations import SqliteSimulationStore

    path = tmp_path / "v1.sqlite"
    old = sqlite3.connect(path)
    old.executescript(
        """CREATE TABLE simulation_runs (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
           target_id TEXT NOT NULL, scenario TEXT NOT NULL, max_turns INTEGER NOT NULL, status TEXT NOT NULL,
           created_at TEXT NOT NULL, finished_at TEXT, error TEXT);
           CREATE TABLE simulation_turns (run_id TEXT NOT NULL, idx INTEGER NOT NULL, body TEXT NOT NULL,
           PRIMARY KEY (run_id, idx));
           PRAGMA user_version = 1;"""
    )
    old.close()
    run = SimulationRun(
        id="b" * 32,
        target_id="support",
        scenario=MULTI,
        max_turns=3,
        status="queued",
        created_at=datetime(2026, 11, 14, tzinfo=timezone.utc),
        rerun_of="a" * 32,
    )

    async def round_trip(store):
        await store.open()
        try:
            await store.add(run)
            return (await store.get(run.id)).rerun_of, await store.count()
        finally:
            await store.close()

    for store in (MemorySimulationStore(), DatabaseSimulationStore(fresh_db), SqliteSimulationStore(path)):
        assert asyncio.run(round_trip(store)) == ("a" * 32, 1), store
