"""The console's sub-agent routes (ADR 0244): every registered sub-agent listed, and run by an operator.

A run happens outside a conversation: its events are captured and answered, not streamed. Each
sub-agent here runs on a scripted driver, so nothing but the routes themselves is under test.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from ag_ui.core import BaseEvent, TextMessageContentEvent
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel
from rb2.core.subagents import SubagentOutcome, declare_subagent
from rb2.serve.subagent_console import PREFIX, subagent_console_router
from rb2.serve.tool_console import BODY_MAX


class Question(BaseModel):
    question: str
    depth: int = 1


class Answer(BaseModel):
    answer: str


class Driver:
    framework = "scripted"

    def accepts(self, agent: Any) -> bool:
        return True

    def output_type(self, agent: Any) -> Any:
        return Answer

    async def stream(self, agent: Any, prompt: str, *, name: str) -> AsyncIterator[BaseEvent | SubagentOutcome]:
        yield TextMessageContentEvent(message_id="m", delta="thinking")
        if agent == "broken":
            raise RuntimeError("provider refused sk-proj-abcdefghijklmnopqrstuvwxyz0123456789ABCD")
        yield SubagentOutcome(output=Answer(answer=f"answered {prompt}"), llm_calls=[{"model": "m"}])


@pytest.fixture
def client(launcher) -> TestClient:
    subagents = [
        declare_subagent(
            "researcher", name="researcher", description="Researches.", label="Researcher", driver=Driver()
        ),
        declare_subagent(
            "asker",
            name="asker",
            description="Asks.",
            input_type=Question,
            prompt=lambda value: f"{value.question}/{value.depth}",
            driver=Driver(),
        ),
        declare_subagent("broken", name="broken", description="Always fails.", driver=Driver()),
    ]
    app = FastAPI()
    app.include_router(subagent_console_router(subagents))
    return TestClient(app)


def test_lists_every_registered_sub_agent_with_its_schemas(client: TestClient, launcher) -> None:
    response = client.get(PREFIX, headers=launcher.headers("subagents-read"))

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    listed = response.json()["subagents"]
    assert [(s["name"], s["label"], s["framework"]) for s in listed] == [
        ("researcher", "Researcher", "scripted"),
        ("asker", None, "scripted"),
        ("broken", None, "scripted"),
    ]
    assert listed[0]["input_schema"]["required"] == ["task"]
    assert set(listed[1]["input_schema"]["properties"]) == {"question", "depth"}
    assert listed[0]["output_schema"]["properties"] == {"answer": {"title": "Answer", "type": "string"}}


def test_served_with_none_it_lists_nothing(launcher) -> None:
    app = FastAPI()
    app.include_router(subagent_console_router([]))

    response = TestClient(app).get(PREFIX, headers=launcher.headers("subagents-read"))

    assert response.json() == {"subagents": []}


def test_a_run_answers_with_its_output_and_its_captured_events(client: TestClient, launcher) -> None:
    response = client.post(
        f"{PREFIX}/asker/run",
        json={"input": {"question": "why"}, "invoked_by": "op@example.com"},
        headers=launcher.headers("subagents-run"),
    )

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert (body["name"], body["ok"], body["output"]) == ("asker", True, {"answer": "answered why/1"})
    assert isinstance(body["duration_ms"], int | float) and body["duration_ms"] >= 0
    events = body["events"]
    assert [event["type"] for event in events] == ["RUN_STARTED", "TEXT_MESSAGE_CONTENT", "RUN_FINISHED"]
    # the run's own events, unwrapped: no turn, so no parent run
    assert "parentRunId" not in events[0]
    assert events[-1]["result"] == {"answer": "answered why/1"}


def test_a_failing_run_is_ok_false_with_its_screened_error(client: TestClient, launcher) -> None:
    response = client.post(
        f"{PREFIX}/broken/run", json={"input": {"task": "x"}}, headers=launcher.headers("subagents-run")
    )

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["ok"] is False
    assert body["error"]["type"] == "RuntimeError"
    assert body["error"]["message"].startswith("provider refused ")
    assert "sk-proj-abcdefghijklmnopqrstuvwxyz" not in body["error"]["message"]
    assert [event["type"] for event in body["events"]] == ["RUN_STARTED", "TEXT_MESSAGE_CONTENT", "RUN_ERROR"]
    assert "sk-proj-abcdefghijklmnopqrstuvwxyz" not in str(body["events"])


@pytest.mark.parametrize(
    "body",
    [
        {"input": {}},  # task missing
        {"input": {"task": 3}},
        {"input": {"task": "x", "smuggled": True}},  # the input model is closed
        {"input": "just a string"},  # not an object
        {"invoked_by": "x" * 321},
    ],
)
def test_invalid_input_is_refused_with_422_before_anything_runs(client: TestClient, launcher, body: dict) -> None:
    response = client.post(f"{PREFIX}/researcher/run", json=body, headers=launcher.headers("subagents-run"))

    assert response.status_code == 422
    assert response.headers["cache-control"] == "no-store"
    assert "detail" in response.json()


def test_a_malformed_body_is_422(client: TestClient, launcher) -> None:
    response = client.post(
        f"{PREFIX}/researcher/run",
        content=b"{not json",
        headers={**launcher.headers("subagents-run"), "content-type": "application/json"},
    )

    assert response.status_code == 422


def test_an_empty_body_is_an_empty_input_which_the_default_model_refuses(client: TestClient, launcher) -> None:
    response = client.post(f"{PREFIX}/researcher/run", headers=launcher.headers("subagents-run"))

    # nothing to run on: the default input needs a task
    assert response.status_code == 422


def test_an_unknown_sub_agent_is_not_found(client: TestClient, launcher) -> None:
    response = client.post(
        f"{PREFIX}/missing/run", json={"input": {"task": "x"}}, headers=launcher.headers("subagents-run")
    )

    assert response.status_code == 404


def test_an_oversized_body_is_refused_with_413(client: TestClient, launcher) -> None:
    response = client.post(
        f"{PREFIX}/researcher/run",
        json={"input": {"task": "x" * (BODY_MAX + 1)}},
        headers=launcher.headers("subagents-run"),
    )

    assert response.status_code == 413
    assert response.headers["cache-control"] == "no-store"


def test_each_route_takes_only_its_own_launcher_scope(client: TestClient, launcher) -> None:
    run = f"{PREFIX}/researcher/run"
    body = {"input": {"task": "x"}}

    assert client.get(PREFIX).status_code == 401
    assert client.get(PREFIX, headers=launcher.headers("subagents-run")).status_code == 401
    assert client.get(PREFIX, headers=launcher.headers("tools-read")).status_code == 401
    assert client.post(run, json=body).status_code == 401
    assert client.post(run, json=body, headers=launcher.headers("subagents-read")).status_code == 401
    assert client.post(run, json=body, headers=launcher.headers("tools-run")).status_code == 401
    assert client.post(run, json=body, headers=launcher.headers("subagents-run")).status_code == 200


def test_the_served_app_lists_the_applications_registered_sub_agents(launcher) -> None:
    import rb2

    app = rb2.RagbitsApp()
    app.subagent("researcher", name="researcher", description="Researches.", driver=Driver())

    http = TestClient(app.fastapi(adapters={}, extensions={}))
    listed = http.get(PREFIX, headers=launcher.headers("subagents-read")).json()["subagents"]

    assert [s["name"] for s in listed] == ["researcher"]
