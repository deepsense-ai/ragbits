"""The shipped simulation example remains runnable offline without provider credentials."""

import importlib.util
import json
import time
from pathlib import Path

from fastapi.testclient import TestClient
from rb2.serve import configuration
from rb2.simulations import TargetRequest, UserRequest

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "agent_simulation"


def load_targets():
    spec = importlib.util.spec_from_file_location("simulation_example_targets", EXAMPLE / "targets.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_offline_example_completes_supplied_scenario_without_credentials(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    targets = load_targets().registrations()
    assert len(targets) == 1
    target = targets[0]
    assert target.id == "policy-fixture"
    scenario = json.loads((EXAMPLE / "scenario.json").read_text())
    for index, task in enumerate(scenario["tasks"]):
        message = await target.simulated_user(
            UserRequest(
                run_id="offline-test",
                persona=scenario["persona"],
                goal=task["goal"],
                task_index=index,
                task_count=len(scenario["tasks"]),
                turn_index=index,
                task_turn=0,
                history=(),
            )
        )
        result = await target.respond(
            TargetRequest(
                run_id="offline-test",
                conversation_id="isolated-offline-test",
                turn_index=index,
                message=message,
                history=(),
            )
        )
        assert task["expected"].casefold() in result.text.casefold()
        assert result.input_tokens == result.output_tokens == 0
        assert not result.tool_calls


async def test_offline_target_does_not_claim_external_actions():
    target = load_targets().registrations()[0]
    result = await target.respond(
        TargetRequest(
            run_id="offline-test",
            conversation_id="isolated-offline-test",
            turn_index=0,
            message="Send a refund now and email the customer",
            history=(),
        )
    )
    assert result.text == "I can explain the return window and required proof of purchase."


async def test_llm_target_preserves_per_run_sdk_history_without_network(monkeypatch):
    import pydantic_ai
    from pydantic_ai.models.test import TestModel

    real_agent = pydantic_ai.Agent
    monkeypatch.setattr(
        pydantic_ai,
        "Agent",
        lambda model, **kwargs: real_agent(TestModel(custom_output_text="30 days; receipt required"), **kwargs),
    )
    target = load_targets().registrations("test-only")[1]
    assert target.id == "policy-llm"
    first_state, second_state = {}, {}
    for state, run_id in ((first_state, "first"), (second_state, "second"), (first_state, "first")):
        previous = len(state.get("messages", []))
        reply = await target.respond(
            TargetRequest(
                run_id=run_id,
                conversation_id=run_id,
                turn_index=previous // 2,
                message="What is your return policy?",
                history=(),
                state=state,
            )
        )
        assert reply.text == "30 days; receipt required"
        assert reply.input_tokens is not None
        assert reply.output_tokens is not None
        assert len(state["messages"]) > previous
    assert first_state["messages"] is not second_state["messages"]
    assert len(first_state["messages"]) > len(second_state["messages"])


def test_example_runs_through_signed_console_api_and_survives_restart(tmp_path, launcher, monkeypatch):
    monkeypatch.setattr(configuration, "discover_extensions", lambda: {})
    monkeypatch.delenv("RAGBITS_DISABLE_EXTENSIONS", raising=False)

    monkeypatch.setenv("RAGBITS_DB_PATH", str(tmp_path / "example.redb"))
    monkeypatch.setenv("RAGBITS_DB_BACKEND", "redb")
    monkeypatch.delenv("SIMULATION_MODEL", raising=False)
    spec = importlib.util.spec_from_file_location("simulation_example_server", EXAMPLE / "server.py")
    assert spec is not None and spec.loader is not None
    server = importlib.util.module_from_spec(spec)
    monkeypatch.syspath_prepend(str(EXAMPLE))
    spec.loader.exec_module(server)

    base = "/api/console/simulations"
    read = launcher.headers("simulations-read")
    run = launcher.headers("simulations-run")
    scenario = json.loads((EXAMPLE / "scenario.json").read_text())
    with TestClient(server.build().fastapi()) as client:
        assert client.get(base).status_code == 401
        discovery = client.get(base, headers=read)
        assert discovery.headers["cache-control"] == "no-store"
        catalogue = discovery.json()
        assert catalogue["contract"] == "ragbits.simulations.v1"
        assert catalogue["targets"][0]["id"] == "policy-fixture"
        body = {"target_id": "policy-fixture", "scenario": scenario, "max_turns": 2}
        assert client.post(f"{base}/runs", headers=read, json=body).status_code == 401
        response = client.post(f"{base}/runs", headers=run, json=body)
        assert response.status_code == 202
        assert response.headers["cache-control"] == "no-store"
        run_id = response.json()["id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = client.get(f"{base}/runs/{run_id}", headers=read).json()
            if result["status"] not in ("queued", "running"):
                break
            time.sleep(0.01)
        assert result["status"] == "passed"
        assert len(result["turns"]) == 2
        assert all(turn["passed"] for turn in result["turns"])
        assert result["scenario"] == scenario

    with TestClient(server.build().fastapi()) as restarted:
        response = restarted.get(f"{base}/runs/{run_id}", headers=read)
        assert response.headers["cache-control"] == "no-store"
        retained = response.json()
        assert retained == result
        # A late cancellation cannot replace a completed verdict or transcript.
        assert restarted.post(f"{base}/runs/{run_id}/cancel", headers=run).json() == result
