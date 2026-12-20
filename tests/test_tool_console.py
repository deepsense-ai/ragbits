"""The console's tool routes: an application's declarations listed, and called by an operator."""

from __future__ import annotations

from collections.abc import Sequence
from functools import partial

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel
from rb2 import (
    ConsoleTool,
    DeclaredToolCatalog,
    ToolAnnotations,
    ToolCatalog,
    annotate_tool,
    declare_tool,
    tool_console,
)
from rb2.core.extension import Console, Extension
from rb2.core.tools import ToolSpec
from rb2.db import Database
from rb2.serve.app import build_fastapi_app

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


# --- tool annotations and extension catalogs --------------------------------------------


@annotate_tool(title="Erase all", destructive=True, scope="admin:erase")
async def erase_all() -> str:
    """Erase everything."""
    return "erased"


async def lookup(key: str) -> str:
    """Look a key up."""
    return key


def test_the_wire_reads_annotations_unless_the_console_tool_overrides_them() -> None:
    erase = declare_tool(erase_all, name="erase_all")

    from_annotations = ConsoleTool(erase).wire()
    overridden = ConsoleTool(erase, title="Wipe", group="Admin", confirm=False).wire()

    assert (from_annotations["title"], from_annotations["confirm"], from_annotations["scope"]) == (
        "Erase all",
        True,
        "admin:erase",
    )
    assert from_annotations["destructive"] is True
    assert from_annotations["read_only"] is None
    assert (overridden["title"], overridden["group"], overridden["confirm"]) == ("Wipe", "Admin", False)


def _console(catalog: ToolCatalog | None, extensions: dict[str, Extension], **options) -> TestClient:
    app = FastAPI()
    app.state.extensions = extensions
    for router in tool_console(catalog, **options).routers:
        app.include_router(router)
    return TestClient(app)


def _extension_catalog() -> DeclaredToolCatalog:
    declarations = [
        declare_tool(lookup, name="ext__lookup", annotations=ToolAnnotations(group="Ext", read_only=True)),
        declare_tool(explode, name="greet"),  # shadowed by the application's own `greet`
    ]
    return DeclaredToolCatalog(
        declarations, lambda declaration, operator: lookup if declaration.name == "ext__lookup" else explode
    )


def test_extension_catalogs_list_after_the_applications_own(launcher) -> None:
    client = _console(
        Catalog(),
        {"ext": Extension(id="ext", console=Console(tools=_extension_catalog())), "bare": Extension(id="bare")},
    )

    listed = client.get(TOOLS, headers=launcher.headers("tools-read")).json()["tools"]

    assert [tool["name"] for tool in listed] == ["greet", "explode", "ext__lookup"]
    assert listed[0]["title"] == "Greet"
    assert (listed[2]["group"], listed[2]["read_only"]) == ("Ext", True)


def test_an_extension_tool_is_called_through_its_own_catalog(launcher) -> None:
    client = _console(None, {"ext": Extension(id="ext", console=Console(tools=_extension_catalog()))})

    called = client.post(
        f"{TOOLS}/ext__lookup/call", json={"arguments": {"key": "k"}}, headers=launcher.headers("tools-run")
    ).json()
    refused = client.post(f"{TOOLS}/ext__lookup/call", json={"arguments": {}}, headers=launcher.headers("tools-run"))

    assert called["result"] == "k"
    assert refused.status_code == 422


def test_include_extensions_false_lists_only_the_application(launcher) -> None:
    client = _console(
        Catalog(), {"ext": Extension(id="ext", console=Console(tools=_extension_catalog()))}, include_extensions=False
    )

    listed = client.get(TOOLS, headers=launcher.headers("tools-read")).json()["tools"]

    assert [tool["name"] for tool in listed] == ["greet", "explode"]
    assert client.post(f"{TOOLS}/ext__lookup/call", json={}, headers=launcher.headers("tools-run")).status_code == 404


@pytest.mark.asyncio
async def test_a_declared_catalog_binds_through_the_declaration_and_may_refuse() -> None:
    declaration = declare_tool(lookup, name="lookup")

    async def binder(declared, operator):
        return lookup if operator == "op" else None

    catalog = DeclaredToolCatalog([ConsoleTool(declaration, title="Look up")], binder)

    assert isinstance(catalog, ToolCatalog)
    assert [tool.wire()["title"] for tool in await catalog.tools()] == ["Look up"]
    assert await (await catalog.bind("lookup", "op")).raw_handler(key="x") == "x"
    assert await catalog.bind("lookup", "someone") is None
    assert await catalog.bind("missing", "op") is None
    with pytest.raises(ValueError, match="twice"):
        DeclaredToolCatalog([declaration, declaration], binder)


# --- the schema gate at server start -----------------------------------------------------


async def tag(labels: dict[str, str]) -> str:
    """Tag something."""
    return ""


def _started(db: Database, catalog: ToolCatalog | None, extensions: dict[str, Extension], **options) -> TestClient:
    console = tool_console(catalog, **options)
    app = build_fastapi_app(db=db, adapters={}, extensions={**extensions, console.id: console})
    return TestClient(app)


def test_the_console_refuses_to_start_listing_every_unservable_tool(db) -> None:
    application = DeclaredToolCatalog([declare_tool(tag, name="app_tag")], lambda declaration, operator: tag)
    contributed = DeclaredToolCatalog([declare_tool(tag, name="ext_tag")], lambda declaration, operator: tag)

    with (
        pytest.raises(RuntimeError) as refused,
        _started(db, application, {"ext": Extension(id="ext", console=Console(tools=contributed))}),
    ):
        pass

    message = str(refused.value)
    assert "the application: tool 'app_tag': parameter 'labels'" in message
    assert "extension 'ext': tool 'ext_tag': parameter 'labels'" in message


def test_a_servable_catalog_starts_and_a_shadowed_name_is_not_a_problem(db) -> None:
    """Each catalog is checked on its own: one shadowing another is the console's precedence rule."""
    with _started(db, Catalog(), {"ext": Extension(id="ext", console=Console(tools=_extension_catalog()))}):
        pass


def test_include_extensions_false_leaves_the_extensions_unchecked(db) -> None:
    contributed = DeclaredToolCatalog([declare_tool(tag, name="ext_tag")], lambda declaration, operator: tag)

    with _started(db, None, {"ext": Extension(id="ext", console=Console(tools=contributed))}, include_extensions=False):
        pass


# --- a tool class's annotations reach the console (through describe_tools) -------


class _Calendar:
    def __init__(self, token: str) -> None:
        self._token = token

    @annotate_tool(title="List events", read_only=True, scope="calendar:read")
    async def list_events(self, day: str) -> list[str]:
        """List a day's events."""
        return [f"{self._token}:{day}"]


def test_a_class_tools_annotations_reach_the_bound_spec_and_the_console_wire(launcher) -> None:
    from rb2.core.tools import bind, describe_tools

    (declaration,) = describe_tools(_Calendar, "calendar")
    expected = ToolAnnotations(title="List events", group="calendar", read_only=True, scope="calendar:read")

    assert declaration.annotations == expected
    assert bind(declaration, _Calendar("tok")).annotations == expected

    catalog = DeclaredToolCatalog(
        [declaration], lambda declared, operator: getattr(_Calendar(operator or "anon"), declared.method_name)
    )
    client = _console(catalog, {})
    (listed,) = client.get(TOOLS, headers=launcher.headers("tools-read")).json()["tools"]
    called = client.post(
        f"{TOOLS}/calendar__list_events/call",
        json={"arguments": {"day": "mon"}, "invoked_by": "op"},
        headers=launcher.headers("tools-run"),
    ).json()

    assert (listed["name"], listed["title"], listed["group"]) == ("calendar__list_events", "List events", "calendar")
    assert (listed["read_only"], listed["destructive"], listed["scope"], listed["confirm"]) == (
        True,
        None,
        "calendar:read",
        False,
    )
    assert listed["output_schema"] is None
    assert called["result"] == ["op:mon"]


# --- DeclaredToolCatalog.from_handlers ---------------------------------------------------


@pytest.mark.asyncio
async def test_from_handlers_declares_each_under_its_own_name_and_binds_it_for_anyone() -> None:
    catalog = DeclaredToolCatalog.from_handlers([lookup, explode])

    assert isinstance(catalog, ToolCatalog)
    assert [declaration.name for declaration in catalog.declarations] == ["lookup", "explode"]
    spec = await catalog.bind("lookup", "someone")
    assert await spec.raw_handler(key="x") == "x"
    assert await (await catalog.bind("lookup", None)).raw_handler(key="y") == "y"
    assert await catalog.bind("missing", "someone") is None


@pytest.mark.asyncio
async def test_from_handlers_takes_explicit_aliases_from_a_mapping() -> None:
    catalog = DeclaredToolCatalog.from_handlers({"keys__lookup": lookup})

    assert [declaration.name for declaration in catalog.declarations] == ["keys__lookup"]
    assert [declaration.method_name for declaration in catalog.declarations] == ["lookup"]
    assert await catalog.bind("lookup", "op") is None
    assert await (await catalog.bind("keys__lookup", "op")).raw_handler(key="x") == "x"


def test_from_handlers_still_refuses_invalid_arguments_before_the_tool_runs(launcher) -> None:
    app = FastAPI()
    for router in tool_console(DeclaredToolCatalog.from_handlers([lookup])).routers:
        app.include_router(router)
    client = TestClient(app)

    listed = client.get(TOOLS, headers=launcher.headers("tools-read")).json()["tools"]
    assert [tool["name"] for tool in listed] == ["lookup"]
    refused = client.post(f"{TOOLS}/lookup/call", json={"arguments": {}}, headers=launcher.headers("tools-run"))
    assert refused.status_code == 422
    assert client.post(f"{TOOLS}/lookup/call", json={"arguments": {"key": "x"}}).status_code == 401


def test_from_handlers_refuses_what_needs_the_application() -> None:
    class Owner:
        async def find(self, key: str) -> str:
            return key

    with pytest.raises(TypeError, match="owner bound"):
        DeclaredToolCatalog.from_handlers([Owner.find])
    with pytest.raises(TypeError, match="collection"):
        DeclaredToolCatalog.from_handlers(lookup)
    with pytest.raises(TypeError, match="functions"):
        DeclaredToolCatalog.from_handlers([declare_tool(lookup)])
    with pytest.raises(ValueError, match="pass name="):
        DeclaredToolCatalog.from_handlers([partial(lookup)])
    with pytest.raises(ValueError, match="twice"):
        DeclaredToolCatalog.from_handlers([lookup, lookup])
