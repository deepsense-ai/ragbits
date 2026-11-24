"""``rb2-simulations``: the launcher-only ``/api/console/simulations`` contract, composed
through ``RagbitsApp.use``."""

from __future__ import annotations

import asyncio
import time

import pytest
import rb2
from fastapi.testclient import TestClient
from rb2.serve import configuration
from rb2.simulations import (
    BODY_MAX,
    MemorySimulationStore,
    ScriptedSimulatedUser,
    SimulationTarget,
    SqliteSimulationStore,
    TargetReply,
    simulations,
)

BASE = "/api/console/simulations"
RUN_KEYS = {
    "id",
    "target_id",
    "scenario",
    "max_turns",
    "status",
    "created_at",
    "finished_at",
    "turns",
    "error",
    "outcome",
    "scenario_version",
    "rerun_of",
}
TURN_KEYS = {
    "index",
    "task_index",
    "user",
    "assistant",
    "passed",
    "latency_ms",
    "input_tokens",
    "output_tokens",
    "tool_calls",
}


async def respond(request):
    if request.message.startswith("slow"):
        await asyncio.sleep(0.3)
    return TargetReply(text=f"You said: {request.message}", input_tokens=3, output_tokens=4, tool_calls=["echo"])


def body(expected: str = "you said: hello", goal: str = "hello", **overrides):
    return {
        "target_id": "echo",
        "scenario": {"name": "Greeting", "persona": "A polite user", "tasks": [{"goal": goal, "expected": expected}]},
        "max_turns": 3,
        **overrides,
    }


@pytest.fixture
def app_factory(db, monkeypatch):
    monkeypatch.setattr(configuration, "discover_extensions", lambda: {})
    monkeypatch.delenv("RAGBITS_DISABLE_EXTENSIONS", raising=False)

    def build(*, disable: bool = False, store=None):
        app = rb2.create_app()
        app.use(
            simulations(
                SimulationTarget(id="echo", title="Echo", description="Repeats the message", respond=respond),
                simulated_user=ScriptedSimulatedUser(),
                store=store or MemorySimulationStore(),
            )
        )
        if disable:
            app.disable("simulations")
        return app.fastapi(db=db)

    return build


@pytest.fixture
def client(app_factory, launcher):
    with TestClient(app_factory()) as test_client:
        test_client.launcher = launcher
        yield test_client


def as_(client, scope):
    return client.launcher.headers(f"simulations-{scope}")


def wait_terminal(client, run_id, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        run = client.get(f"{BASE}/runs/{run_id}", headers=as_(client, "read")).json()
        if run["status"] not in ("queued", "running"):
            return run
        time.sleep(0.01)
    raise AssertionError(f"run {run_id} never finished")


# --- authorization ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path", "scope"),
    [
        ("GET", "", "read"),
        ("POST", "/runs", "run"),
        ("GET", "/runs", "read"),
        ("GET", "/runs/" + "0" * 32, "read"),
        ("POST", "/runs/" + "0" * 32 + "/cancel", "run"),
    ],
)
def test_every_route_takes_only_its_own_launcher_scope(client, method, path, scope):
    payload = body() if path == "/runs" and method == "POST" else None
    assert client.request(method, BASE + path, json=payload).status_code == 401
    other = {"read": "run", "run": "read"}[scope]
    assert client.request(method, BASE + path, json=payload, headers=as_(client, other)).status_code == 401
    for foreign in (
        client.launcher.headers(f"simulations-{scope}", aud="someone-else--blue-0"),
        client.launcher.headers(f"workflows-{'read' if scope == 'read' else 'run'}"),
        client.launcher.headers("admin"),
        {"authorization": "Bearer " + client.launcher.mint(f"simulations-{scope}")},
    ):
        assert client.request(method, BASE + path, json=payload, headers=foreign).status_code == 401
    expired = client.launcher.headers(f"simulations-{scope}", lifetime=-60)
    assert client.request(method, BASE + path, json=payload, headers=expired).status_code == 401
    assert client.request(method, BASE + path, json=payload, headers=as_(client, scope)).status_code != 401


def test_routes_fail_closed_when_no_launcher_launched_the_project(app_factory, launcher, monkeypatch):
    monkeypatch.delenv("RAGBITS_LAUNCHER_PUBLIC_KEY")
    with TestClient(app_factory()) as unlaunched:
        assert unlaunched.get(BASE, headers=launcher.headers("simulations-read")).status_code == 401


def test_the_token_is_checked_before_the_body_is_read(client):
    huge = b"x" * (BODY_MAX * 4)
    assert client.post(f"{BASE}/runs", content=huge).status_code == 401
    assert client.post(f"{BASE}/runs", content=huge, headers=as_(client, "read")).status_code == 401


def test_a_disabled_extension_serves_no_routes(app_factory, launcher):
    with TestClient(app_factory(disable=True)) as disabled:
        assert disabled.get(BASE, headers=launcher.headers("simulations-read")).status_code == 404
        refused = disabled.post(f"{BASE}/runs", json=body(), headers=launcher.headers("simulations-run"))
        assert refused.status_code in (404, 405)
        assert not hasattr(disabled.app.state, "simulations")


# --- contract -----------------------------------------------------------------------------------


def test_the_base_route_describes_targets_and_limits(client):
    described = client.get(BASE, headers=as_(client, "read")).json()
    assert described.pop("insights")["state"] == "no_data"
    assert described == {
        "contract": "ragbits.simulations.v1",
        "targets": [
            {"id": "echo", "title": "Echo", "description": "Repeats the message", "available": True, "detail": None}
        ],
        "limits": {"max_turns": 30, "max_concurrent": 2},
    }


def test_a_run_is_accepted_played_and_listed(client):
    started = client.post(f"{BASE}/runs", json=body(), headers=as_(client, "run"))
    assert started.status_code == 202
    run = started.json()
    assert set(run) == RUN_KEYS
    assert run["status"] == "queued" and run["finished_at"] is None and run["turns"] == [] and run["error"] is None
    assert len(run["id"]) == 32 and run["id"] == run["id"].lower()

    done = wait_terminal(client, run["id"])
    assert done["status"] == "passed" and done["finished_at"]
    (turn,) = done["turns"]
    assert set(turn) == TURN_KEYS
    assert turn["tool_calls"] == [{"name": "echo"}] and (turn["input_tokens"], turn["output_tokens"]) == (3, 4)
    assert done["scenario"] == body()["scenario"]

    listed = client.get(f"{BASE}/runs?limit=20", headers=as_(client, "read")).json()
    assert [r["id"] for r in listed] == [run["id"]]
    assert client.get(f"{BASE}/runs", headers=as_(client, "read")).status_code == 200


def test_refusals_do_not_echo_input(client):
    secret = "sk-live-do-not-echo"
    invalid = client.post(f"{BASE}/runs", json=body(expected="", goal=secret, max_turns=99), headers=as_(client, "run"))
    assert invalid.status_code == 422
    assert secret not in invalid.text and all("input" not in e for e in invalid.json()["detail"])
    assert client.post(f"{BASE}/runs", content=b"{not json", headers=as_(client, "run")).status_code == 422
    assert client.post(f"{BASE}/runs", headers=as_(client, "run")).status_code == 422
    extra = client.post(f"{BASE}/runs", json={**body(), "credentials": secret}, headers=as_(client, "run"))
    assert extra.status_code == 422 and secret not in extra.text

    unknown = client.post(f"{BASE}/runs", json=body(target_id="prod"), headers=as_(client, "run"))
    assert (unknown.status_code, unknown.json()) == (404, {"detail": "Unknown target"})

    too_big = client.post(
        f"{BASE}/runs",
        content=b'{"target_id": "echo", "pad": "' + b"x" * BODY_MAX + b'"}',
        headers={**as_(client, "run"), "content-type": "application/json"},
    )
    assert too_big.status_code == 413


def test_run_lookups_validate_ids_and_limits(client):
    read = as_(client, "read")
    assert client.get(f"{BASE}/runs/{'0' * 32}", headers=read).json() == {"detail": "Unknown run"}
    assert client.get(f"{BASE}/runs/NOT-A-RUN", headers=read).status_code == 404
    assert client.get(f"{BASE}/runs/{'A' * 32}", headers=read).status_code == 404
    assert client.post(f"{BASE}/runs/{'0' * 32}/cancel", headers=as_(client, "run")).status_code == 404
    for limit in (0, 101, -1):
        assert client.get(f"{BASE}/runs?limit={limit}", headers=read).status_code == 422
    assert client.get(f"{BASE}/runs?limit=abc", headers=read).status_code == 422


def test_cancel_ends_a_live_run_and_leaves_a_finished_one(client):
    run = client.post(f"{BASE}/runs", json=body(goal="slow hello", expected="never"), headers=as_(client, "run")).json()
    cancelled = client.post(f"{BASE}/runs/{run['id']}/cancel", headers=as_(client, "run"))
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
    assert cancelled.json()["finished_at"]
    time.sleep(0.4)
    assert client.get(f"{BASE}/runs/{run['id']}", headers=as_(client, "read")).json()["status"] == "cancelled"
    again = client.post(f"{BASE}/runs/{run['id']}/cancel", headers=as_(client, "run"))
    assert again.status_code == 200 and again.json() == cancelled.json()


def test_results_survive_a_restart_in_the_sqlite_store(app_factory, launcher, tmp_path):
    path = tmp_path / "simulations.sqlite3"
    with TestClient(app_factory(store=SqliteSimulationStore(path))) as first:
        first.launcher = launcher
        run = first.post(f"{BASE}/runs", json=body(), headers=as_(first, "run")).json()
        assert wait_terminal(first, run["id"])["status"] == "passed"
    with TestClient(app_factory(store=SqliteSimulationStore(path))) as second:
        second.launcher = launcher
        kept = second.get(f"{BASE}/runs/{run['id']}", headers=as_(second, "read")).json()
        assert kept["status"] == "passed" and len(kept["turns"]) == 1
