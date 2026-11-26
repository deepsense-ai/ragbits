"""``rb2-workflows``: the launcher-only workflow contract, composed the way an application does it.

Built through ``RagbitsApp.use(workflows(...))`` with the two example registrations from
``examples/workflow_ops`` — an inline executor and a cancellable background adapter — so the tests
exercise the composition the feature documentation shows, not a private wiring.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import time
from pathlib import Path

import pytest
import rb2
from fastapi.testclient import TestClient
from pydantic import BaseModel
from rb2.serve import configuration
from rb2.workflows import (
    MemoryConfigStore,
    MemoryRunHistory,
    RunResult,
    RunUpdate,
    Workflow,
    WorkflowCatalog,
    WorkflowError,
    workflows,
)
from rb2.workflows.contract import verify_run_history

EXAMPLE = Path(__file__).parents[1] / "examples" / "workflow_ops" / "ops.py"
BASE = "/api/console/workflows"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # pydantic resolves the models' postponed annotations here
    spec.loader.exec_module(module)
    return module


ops = _load("ops", EXAMPLE)


@pytest.fixture
def app_factory(db, monkeypatch):
    monkeypatch.setattr(configuration, "discover_extensions", lambda: {})
    monkeypatch.delenv("RAGBITS_DISABLE_EXTENSIONS", raising=False)

    def build(*registrations, disable: bool = False):
        app = rb2.create_app()
        app.use(workflows(*registrations, configs=MemoryConfigStore(), history=MemoryRunHistory()))
        if disable:
            app.disable("workflows")
        return app.fastapi(db=db)

    return build


@pytest.fixture
def client(app_factory, launcher):
    jobs = ops.ReindexJobs(seconds_per_batch=0.05)
    with TestClient(app_factory(*ops.registrations(jobs))) as test_client:
        test_client.launcher = launcher
        yield test_client


def as_(client, scope):
    return client.launcher.headers(f"workflows-{scope}")


def wait_terminal(client, run_id, workflow="reindex", timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        run = client.get(f"{BASE}/{workflow}/runs/{run_id}", headers=as_(client, "read")).json()
        if run["terminal"]:
            return run
        time.sleep(0.02)
    raise AssertionError(f"run {run_id} never finished")


# --- authorization ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path", "scope"),
    [
        ("GET", "", "read"),
        ("GET", "/timeseries", "read"),
        ("GET", "/release-digest/config", "read"),
        ("PUT", "/release-digest/config", "manage"),
        ("PUT", "/release-digest/enabled", "manage"),
        ("POST", "/release-digest/run", "run"),
        ("GET", "/release-digest/runs", "read"),
        ("GET", "/reindex/runs/" + "0" * 32, "read"),
        ("POST", "/reindex/runs/" + "0" * 32 + "/cancel", "run"),
    ],
)
def test_every_route_takes_only_its_own_launcher_scope(client, method, path, scope):
    body = {"enabled": True} if path.endswith("enabled") else {}
    assert client.request(method, BASE + path, json=body).status_code == 401
    for other in {"read", "manage", "run"} - {scope}:
        refused = client.request(method, BASE + path, json=body, headers=as_(client, other))
        assert refused.status_code == 401, (method, path, other)
    foreign = client.launcher.headers(f"workflows-{scope}", aud="someone-else--blue-0")
    assert client.request(method, BASE + path, json=body, headers=foreign).status_code == 401
    admitted = client.request(method, BASE + path, json=body, headers=as_(client, scope))
    assert admitted.status_code != 401


def test_unknown_ids_and_malformed_run_ids_are_refused_before_any_adapter(client):
    assert client.get(f"{BASE}/nope/config", headers=as_(client, "read")).json() == {"detail": "Unknown workflow"}
    assert client.post(f"{BASE}/nope/run", json={}, headers=as_(client, "run")).status_code == 404
    assert client.get(f"{BASE}/reindex/runs/../../x", headers=as_(client, "read")).status_code == 404
    assert client.get(f"{BASE}/reindex/runs/NOT-A-RUN", headers=as_(client, "read")).status_code == 404
    assert client.get(f"{BASE}/reindex/runs?limit=1000", headers=as_(client, "read")).status_code == 422


# --- catalogue and configuration ----------------------------------------------------------------


def test_descriptors_carry_schemas_capabilities_and_title(client):
    listed = {w["id"]: w for w in client.get(BASE, headers=as_(client, "read")).json()}
    digest, reindex = listed["release-digest"], listed["reindex"]
    assert digest["contract"] == "ragbits.workflows/v1"
    assert "name" not in digest
    assert digest["title"] == "Release digest"
    assert digest["enabled"] is True and reindex["enabled"] is False
    assert digest["capabilities"] == {"manual_run": True, "execution": "inline", "cancel": False}
    assert reindex["capabilities"] == {"manual_run": True, "execution": "background", "cancel": True}
    assert digest["config_schema"]["properties"]["source"]["admin_editable"] is False
    assert digest["run_params_schema"]["properties"]["since_hours"]["maximum"] == 720
    assert digest["stats"] == {
        "last_run_at": None,
        "last_status": None,
        "window_24h": {"successful": 0, "failed": 0},
        "window_7d": {"successful": 0, "failed": 0},
    }


def test_config_saves_validate_and_never_store_a_fixed_field(client):
    url = f"{BASE}/release-digest/config"
    refused = client.put(url, json={"enabled": True, "config": {"max_items": 0}}, headers=as_(client, "manage"))
    assert refused.status_code == 422
    assert refused.json()["detail"][0]["loc"] == ["max_items"]
    assert "input" not in refused.json()["detail"][0]
    smuggled = client.put(url, json={"config": {}, "tenant": "x"}, headers=as_(client, "manage"))
    assert smuggled.status_code == 422

    saved = client.put(
        url,
        json={"enabled": True, "config": {"audience": "#ops", "source": "somewhere-else"}},
        headers=as_(client, "manage"),
    )
    assert saved.status_code == 200
    assert client.get(url, headers=as_(client, "read")).json() == {"enabled": True, "config": {"audience": "#ops"}}


# --- inline runs ---------------------------------------------------------------------------------


def test_an_inline_run_answers_with_the_finished_run_and_lands_in_history(client):
    started = client.post(
        f"{BASE}/release-digest/run", json={"params": {"since_hours": 720}}, headers=as_(client, "run")
    )
    assert started.status_code == 200
    run = started.json()
    assert run["status"] == "success" and run["terminal"] is True and run["cancellable"] is False
    assert run["output"]["source"] == "changelog"
    history = client.get(f"{BASE}/release-digest/runs?limit=5", headers=as_(client, "read")).json()
    assert [r["id"] for r in history] == [run["id"]]
    listed = {w["id"]: w for w in client.get(BASE, headers=as_(client, "read")).json()}
    assert listed["release-digest"]["stats"]["last_status"] == "success"
    assert listed["release-digest"]["stats"]["window_24h"] == {"successful": 1, "failed": 0}
    series = client.get(f"{BASE}/timeseries?range=24h", headers=as_(client, "read")).json()
    assert len(series["buckets"]) == 24 and sum(b["successful"] for b in series["buckets"]) == 1


def test_run_refusals_disabled_invalid_params_and_no_cancellation(client):
    run_url = f"{BASE}/reindex/run"
    disabled = client.post(run_url, json={"params": {}}, headers=as_(client, "run"))
    assert (disabled.status_code, disabled.json()) == (409, {"detail": "Workflow is disabled"})

    invalid = client.post(
        f"{BASE}/release-digest/run", json={"params": {"since_hours": -1}}, headers=as_(client, "run")
    )
    assert invalid.status_code == 422
    done = client.post(f"{BASE}/release-digest/run", json={"params": {}}, headers=as_(client, "run")).json()
    cancel = client.post(f"{BASE}/release-digest/runs/{done['id']}/cancel", headers=as_(client, "run"))
    assert (cancel.status_code, cancel.json()) == (409, {"detail": "This workflow does not support cancellation"})


# --- background runs --------------------------------------------------------------------------


def test_a_background_run_returns_a_handle_and_finishes_through_status_polls(client):
    client.put(f"{BASE}/reindex/enabled", json={"enabled": True}, headers=as_(client, "manage"))
    started = client.post(
        f"{BASE}/reindex/run", json={"params": {"collection": "tickets", "batches": 2}}, headers=as_(client, "run")
    )
    assert started.status_code == 202
    assert started.json()["status"] == "queued" and started.json()["cancellable"] is True
    assert "handle" not in started.json()
    finished = wait_terminal(client, started.json()["id"])
    assert finished["status"] == "success"
    assert finished["output"] == {"collection": "tickets", "records": 200}
    assert finished["finished_at"] is not None
    late = client.post(f"{BASE}/reindex/runs/{finished['id']}/cancel", headers=as_(client, "run"))
    assert (late.status_code, late.json()) == (409, {"detail": "Run already finished"})


def test_a_background_run_can_be_cancelled_mid_way(client):
    client.put(f"{BASE}/reindex/enabled", json={"enabled": True}, headers=as_(client, "manage"))
    started = client.post(f"{BASE}/reindex/run", json={"params": {"batches": 100}}, headers=as_(client, "run")).json()
    cancelled = client.post(f"{BASE}/reindex/runs/{started['id']}/cancel", headers=as_(client, "run"))
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled" and cancelled.json()["terminal"] is True
    assert client.get(f"{BASE}/reindex/runs/{started['id']}", headers=as_(client, "read")).json()["status"] == (
        "cancelled"
    )


def test_the_example_server_composes_both_workflows(db, monkeypatch, launcher):
    monkeypatch.setattr(configuration, "discover_extensions", lambda: {})
    server = _load("workflow_ops_server", EXAMPLE.with_name("server.py"))
    with TestClient(server.build().fastapi(db=db)) as test_client:
        listed = test_client.get(BASE, headers=launcher.headers("workflows-read")).json()
        assert [w["id"] for w in listed] == ["release-digest", "reindex"]
        assert test_client.get(BASE).status_code == 401


def test_an_empty_window_is_a_failed_run_with_its_reason(client):
    client.put(f"{BASE}/release-digest/config", json={"config": {"kinds": ["chore"]}}, headers=as_(client, "manage"))
    run = client.post(f"{BASE}/release-digest/run", json={"params": {"since_hours": 1}}, headers=as_(client, "run"))
    assert (run.status_code, run.json()["status"], run.json()["error"]) == (
        200,
        "failed",
        "No matching entries in the window",
    )


# --- disabled feature and registration errors ---------------------------------------------------


def test_a_disabled_extension_serves_no_workflow_routes(app_factory, launcher):
    with TestClient(app_factory(*ops.registrations(), disable=True)) as test_client:
        assert test_client.get(BASE, headers=launcher.headers("workflows-read")).status_code == 404


class _Params(BaseModel):
    pass


async def _ok(context):
    return RunResult(status="success")


def test_registrations_fail_the_build_not_the_first_request():
    with pytest.raises(ValueError, match="invalid workflow id"):
        Workflow(id="Bad/Id", title="x", executor=_ok)
    with pytest.raises(TypeError, match="executor"):
        Workflow(id="sync", title="x", executor=lambda context: None)
    with pytest.raises(TypeError, match="pydantic model"):
        Workflow(id="schema", title="x", executor=_ok, params=dict)
    twice = [Workflow(id="same", title="x", executor=_ok), Workflow(id="same", title="y", executor=_ok)]
    with pytest.raises(ValueError, match="registered twice"):
        workflows(*twice, configs=MemoryConfigStore(), history=MemoryRunHistory())
    with pytest.raises(TypeError, match="WorkflowRunHistory"):
        workflows(configs=MemoryConfigStore(), history=object())


# --- the catalogue without HTTP -----------------------------------------------------------------


async def test_executor_failures_are_recorded_as_failed_runs():
    async def explode(context):
        raise RuntimeError("upstream down")

    class Unreachable:
        async def start(self, context):
            raise ConnectionError("queue unavailable")

        async def status(self, handle):  # pragma: no cover - never started
            return RunUpdate(status="running")

    catalog = WorkflowCatalog(
        [
            Workflow(id="boom", title="Boom", params=_Params, executor=explode, enabled_by_default=True),
            Workflow(id="queue", title="Queue", params=_Params, executor=Unreachable(), enabled_by_default=True),
            Workflow(id="triggered", title="Triggered", executor=_ok, enabled_by_default=True),
        ],
        configs=MemoryConfigStore(),
        history=MemoryRunHistory(),
    )
    boom = await catalog.run("boom", {})
    assert (boom.status, boom.error) == ("failed", "RuntimeError: upstream down")
    queued = await catalog.run("queue", {})
    assert (queued.status, queued.error) == ("failed", "ConnectionError: queue unavailable")
    assert not catalog.workflows["queue"].cancellable
    with pytest.raises(WorkflowError) as manual:
        await catalog.run("triggered", {})
    assert manual.value.status == 400
    own_trigger = await catalog.run("triggered", {}, trigger="schedule")
    assert (own_trigger.status, own_trigger.trigger_source) == ("success", "schedule")


async def test_an_interrupted_inline_run_does_not_stay_running():
    started = asyncio.Event()

    async def slow(context):
        started.set()
        await asyncio.sleep(60)

    history = MemoryRunHistory()
    catalog = WorkflowCatalog(
        [Workflow(id="slow", title="Slow", params=_Params, executor=slow, enabled_by_default=True)],
        configs=MemoryConfigStore(),
        history=history,
    )
    task = asyncio.create_task(catalog.run("slow", {}))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    [run] = await history.recent("slow", 5)
    assert (run.status, run.error) == ("failed", "Run interrupted")


# --- concurrent writers: a terminal run is final ------------------------------------------------


class _GatedJobs:
    """A cancellable background adapter whose next ``status`` answer can be held at a gate, so a
    test decides exactly when a stale poll writes."""

    def __init__(self, state: str = "running") -> None:
        self.state = state
        self.gate: asyncio.Event | None = None
        self.held = asyncio.Event()

    async def start(self, context):
        return "job-1"

    async def status(self, handle):
        learned = self.state  # what this poll knows before it is held
        if self.gate is not None:
            gate, self.gate = self.gate, None
            self.held.set()
            await gate.wait()
        return RunUpdate(status=learned, summary=f"adapter said {learned}")

    async def cancel(self, handle):
        self.state = "cancelled"


def _catalog(jobs, history):
    return WorkflowCatalog(
        [Workflow(id="job", title="Job", params=_Params, executor=jobs, enabled_by_default=True)],
        configs=MemoryConfigStore(),
        history=history,
    )


async def _hold_a_poll(catalog, jobs, run_id):
    """Caller A: read the run while it is `running`, learn `running` from the adapter, then wait."""
    jobs.gate = gate = asyncio.Event()
    poll = asyncio.create_task(catalog.status("job", run_id))
    await jobs.held.wait()
    return gate, poll


async def test_a_stale_poll_cannot_overwrite_a_cancel_that_landed_first():
    jobs, history = _GatedJobs(), MemoryRunHistory()
    catalog = _catalog(jobs, history)
    started = await catalog.run("job", {})
    gate, poll = await _hold_a_poll(catalog, jobs, started.id)

    cancelled = await catalog.cancel("job", started.id)  # caller B
    assert cancelled.status == "cancelled"

    gate.set()  # A now writes the `running` it learned before the cancel
    stale = await poll
    assert stale.status == "cancelled", "A must answer with what is stored, not what it tried to write"
    stored = await history.get("job", started.id)
    assert (stored.status, stored.summary) == ("cancelled", "adapter said cancelled")
    assert await catalog.status("job", started.id) == stored


async def test_instances_sharing_one_history_keep_the_first_terminal_state():
    """Two instances (two catalogues, two adapters) over one store: instance B records `success`
    while instance A holds a stale `running`, and then A's own adapter claims `cancelled`."""
    history = MemoryRunHistory()
    jobs_a, jobs_b = _GatedJobs(), _GatedJobs(state="success")
    instance_a, instance_b = _catalog(jobs_a, history), _catalog(jobs_b, history)
    started = await instance_a.run("job", {})
    gate, poll = await _hold_a_poll(instance_a, jobs_a, started.id)

    assert (await instance_b.status("job", started.id)).status == "success"
    gate.set()
    assert (await poll).status == "success"
    jobs_a.state = "cancelled"
    assert (await instance_a.status("job", started.id)).status == "success"
    with pytest.raises(WorkflowError, match="Run already finished"):
        await instance_a.cancel("job", started.id)


async def test_the_run_history_contract_check_accepts_the_reference_and_rejects_a_blind_writer():
    await verify_run_history(MemoryRunHistory())

    class BlindHistory(MemoryRunHistory):
        async def advance(self, run):
            self._runs[(run.workflow_id, run.id)] = run
            return run

    with pytest.raises(AssertionError, match="stale non-terminal write replaced a terminal run"):
        await verify_run_history(BlindHistory())


@pytest.mark.asyncio
async def test_dynamic_workflows_refresh_for_listing_and_execution():
    current = []

    async def source():
        return list(current)

    async def execute(context):
        return RunResult(status="success", summary=context.workflow_id)

    catalog = WorkflowCatalog([], configs=MemoryConfigStore(), history=MemoryRunHistory(), source=source)
    assert await catalog.describe() == []
    current.append(
        Workflow(id="new-task", title="New task", executor=execute, params=ops.DigestParams, enabled_by_default=True)
    )
    assert [row["id"] for row in await catalog.describe()] == ["new-task"]
    run = await catalog.run("new-task", {})
    assert run.status == "success"
    current.clear()
    with pytest.raises(WorkflowError, match="Unknown workflow"):
        await catalog.run("new-task", {})


@pytest.mark.asyncio
async def test_dynamic_workflows_cannot_replace_static_registrations():
    async def execute(context):
        return RunResult(status="success")

    workflow = Workflow(id="fixed", title="Fixed", executor=execute)

    async def source():
        return [workflow]

    catalog = WorkflowCatalog([workflow], configs=MemoryConfigStore(), history=MemoryRunHistory(), source=source)
    with pytest.raises(ValueError, match="registered twice"):
        await catalog.describe()
    assert catalog.workflow("fixed") is workflow
