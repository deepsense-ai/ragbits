"""The console's tool routes (ADR 0169): an application's declarations listed, and called by an operator."""

from __future__ import annotations

from collections.abc import Sequence
from functools import partial

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel
from rb2 import ConsoleTool, ToolCatalog, declare_tool, tool_console
from rb2.core.tools import ToolSpec

TOOLS = "/api/console/tools"


class Recipient(BaseModel):
    email: str


async def greet(recipients: list[Recipient], *, operator: str | None) -> dict[str, str]:
    """Greet people on the operator's behalf.

    Args:
        recipients: Who to greet.
        operator: Trusted: who is calling.
    """
    return {recipient.email: f"hello from {operator}" for recipient in recipients}


async def explode() -> str:
    raise RuntimeError("upstream said no to sk-proj-abcdefghijklmnopqrstuvwxyz0123456789ABCD")


class Catalog:
    def __init__(self) -> None:
        self.greet = declare_tool(greet, name="greet", hidden_parameters={"operator"})
        self.explode = declare_tool(explode, name="explode")

    async def tools(self) -> Sequence[ConsoleTool]:
        return [ConsoleTool(self.greet, title="Greet", group="People", confirm=True), ConsoleTool(self.explode)]

    async def bind(self, name: str, operator: str | None) -> ToolSpec | None:
        if name == "greet":
            return self.greet.bind(partial(greet, operator=operator))
        if name == "explode":
            return self.explode.bind(explode)
        return None


@pytest.fixture
def client(launcher) -> TestClient:
    catalog = Catalog()
    assert isinstance(catalog, ToolCatalog)
    app = FastAPI()
    for router in tool_console(catalog).routers:
        app.include_router(router)
    return TestClient(app)


def test_lists_declarations_with_their_schemas(client: TestClient, launcher) -> None:
    listed = client.get(TOOLS, headers=launcher.headers("tools-read")).json()["tools"]

    assert [(tool["name"], tool["group"], tool["confirm"]) for tool in listed] == [
        ("greet", "People", True),
        ("explode", None, False),
    ]
    assert "operator" not in listed[0]["input_schema"]["properties"]
    assert listed[0]["output_schema"]["type"] == "object"
    assert listed[1]["title"] == "explode"


def test_a_call_runs_the_tool_bound_for_the_stamped_operator(client: TestClient, launcher) -> None:
    called = client.post(
        f"{TOOLS}/greet/call",
        json={"arguments": {"recipients": [{"email": "ada@example.com"}]}, "invoked_by": "op@example.com"},
        headers=launcher.headers("tools-run"),
    ).json()

    assert called["ok"] is True
    assert called["result"] == {"ada@example.com": "hello from op@example.com"}


@pytest.mark.parametrize(
    "arguments",
    [{}, {"recipients": "nobody"}, {"recipients": [], "operator": "spoofed"}],
)
def test_invalid_arguments_are_refused_before_the_tool_runs(client: TestClient, launcher, arguments: dict) -> None:
    response = client.post(f"{TOOLS}/greet/call", json={"arguments": arguments}, headers=launcher.headers("tools-run"))

    assert response.status_code == 422


def test_a_failing_tool_reports_its_screened_error(client: TestClient, launcher) -> None:
    failed = client.post(f"{TOOLS}/explode/call", json={}, headers=launcher.headers("tools-run")).json()

    assert failed["ok"] is False
    assert failed["error"]["type"] == "RuntimeError"
    assert "sk-proj-" not in failed["error"]["message"]


def test_an_unknown_tool_is_not_found(client: TestClient, launcher) -> None:
    assert client.post(f"{TOOLS}/missing/call", json={}, headers=launcher.headers("tools-run")).status_code == 404


def test_each_route_takes_only_its_own_launcher_scope(client: TestClient, launcher) -> None:
    assert client.get(TOOLS).status_code == 401
    assert client.get(TOOLS, headers=launcher.headers("tools-run")).status_code == 401
    assert client.post(f"{TOOLS}/explode/call", json={}, headers=launcher.headers("tools-read")).status_code == 401
