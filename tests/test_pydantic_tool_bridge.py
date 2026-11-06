"""The Pydantic AI bridge: declare and bind a ``pydantic_ai.Tool``, render specs from their schema (ADR 0243)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError
from pydantic_ai import Agent, RunContext, Tool, ToolReturn
from pydantic_ai.models.test import TestModel
from rb2.adapters.pydantic import RagbitsTools, bind_pydantic_tool, build_tools, declare_pydantic_tool
from rb2.core.capability import Capability, reset_turn_capabilities, set_turn_capabilities
from rb2.core.tool_declaration import declare_tool


class Filter(BaseModel):
    label: str


class Hit(BaseModel):
    title: str


async def search(ctx: RunContext[Any], query: str, where: Filter | None = None) -> ToolReturn:
    """Search the index.

    Args:
        query: What to search for.
        where: Narrow the search.
    """
    return ToolReturn(return_value=f"{ctx.deps.user}:{query}:{where.label if where else '-'}")


async def search_typed(ctx: RunContext[Any], query: str) -> ToolReturn[list[Hit]]:
    """Search, returning hits."""
    return ToolReturn(return_value=[Hit(title=query)])


async def search_maybe(query: str) -> ToolReturn[Hit] | None:
    """Search for one hit, maybe."""
    return None


async def search_or_envelope(query: str) -> str | ToolReturn:
    """Search, sometimes with an envelope."""
    return query


def double(value: int) -> int:
    """Double a number."""
    return value * 2


def _run_ctx(user: str = "ada") -> Any:
    # bind_pydantic_tool only forwards the context to the tool function, so a stand-in is enough.
    return SimpleNamespace(deps=SimpleNamespace(user=user))


# --- declare_pydantic_tool --------------------------------------------------------------------------


def test_the_run_context_is_never_a_tool_argument() -> None:
    declaration = declare_pydantic_tool(Tool(search))
    assert set(declaration.parameters["properties"]) == {"query", "where"}
    assert declaration.parameters["required"] == ["query"]
    assert declaration.parameters["properties"]["query"]["description"] == "What to search for."
    assert "Filter" in declaration.parameters["$defs"]


def test_name_and_description_come_from_the_tool() -> None:
    declaration = declare_pydantic_tool(Tool(search, name="find_docs", description="Find documents."))
    assert (declaration.name, declaration.description, declaration.method_name) == (
        "find_docs",
        "Find documents.",
        "search",
    )
    assert declare_pydantic_tool(Tool(search), name="other", description="Other.").name == "other"


def test_a_bare_tool_return_declares_no_output() -> None:
    assert declare_pydantic_tool(Tool(search)).output_schema is None


def test_a_parametrized_tool_return_declares_its_value() -> None:
    schema = declare_pydantic_tool(Tool(search_typed)).output_schema
    assert schema["type"] == "array"
    assert schema["items"] == {"$ref": "#/$defs/Hit"}


def test_a_union_unwraps_each_tool_return_member() -> None:
    maybe = declare_pydantic_tool(Tool(search_maybe)).output_schema
    assert {entry.get("$ref", entry.get("type")) for entry in maybe["anyOf"]} == {"#/$defs/Hit", "null"}
    assert declare_pydantic_tool(Tool(search_or_envelope)).output_schema is None


def test_an_explicit_output_type_wins() -> None:
    assert declare_pydantic_tool(Tool(search), output_type=list[str]).output_schema == {
        "type": "array",
        "items": {"type": "string"},
    }


def test_a_tool_without_context_hides_nothing_and_keeps_its_annotation() -> None:
    declaration = declare_pydantic_tool(Tool(double))
    assert set(declaration.parameters["properties"]) == {"value"}
    assert declaration.output_schema == {"type": "integer"}


def test_further_hidden_parameters_are_forwarded() -> None:
    declaration = declare_pydantic_tool(Tool(search), hidden_parameters={"where"})
    assert set(declaration.parameters["properties"]) == {"query"}


def test_matches_declaring_the_function_by_hand() -> None:
    """The bridge is the hand-written translation, not a new derivation."""
    by_hand = declare_tool(search, name="search", hidden_parameters={"ctx"}, output_type=None)
    assert declare_pydantic_tool(Tool(search)).parameters == by_hand.parameters


# --- bind_pydantic_tool -----------------------------------------------------------------------------


async def test_bind_supplies_the_run_context_and_validates_through_the_declaration() -> None:
    spec = bind_pydantic_tool(Tool(search), _run_ctx("ada"))
    assert spec.output_schema is None
    result = await spec.raw_handler(query="q", where={"label": "docs"})
    assert result.return_value == "ada:q:docs"  # the nested model arrived converted
    with pytest.raises(ValidationError):
        await spec.raw_handler(query="q", ctx="spoofed")
    # The declaration's argument check answers the model which arguments and why (ADR 0242).
    assert await spec.handler(query=3) == (
        "Tool search was called with invalid arguments: query: Input should be a valid string"
    )


async def test_bind_a_sync_tool_without_context() -> None:
    spec = bind_pydantic_tool(Tool(double))
    assert await spec.handler(value=4) == 8


def test_bind_needs_a_context_for_a_tool_that_takes_one() -> None:
    with pytest.raises(TypeError, match="RunContext"):
        bind_pydantic_tool(Tool(search))


# --- one renderer: build_tools and RagbitsTools agree with the spec -----------------------------------


class _Calls:
    def __init__(self) -> None:
        self.seen: list[dict[str, Any]] = []

    async def __call__(self, query: str, where: Filter | None = None) -> str:
        self.seen.append({"query": query, "where": where})
        return "ok"


def _turn_spec(calls: _Calls):
    declaration = declare_tool(search, name="planner__search", hidden_parameters={"ctx"}, output_type=None)
    return declaration.bind(calls)


async def _offered(agent: Agent, spec) -> tuple[list[Any], Any]:
    model = agent.model
    token = set_turn_capabilities(Capability(tools=[spec]))
    try:
        result = await agent.run("go")
    finally:
        reset_turn_capabilities(token)
    return model.last_model_request_parameters.function_tools, result


async def test_build_tools_renders_the_spec_schema_verbatim() -> None:
    spec = _turn_spec(_Calls())
    token = set_turn_capabilities(Capability(tools=[spec]))
    try:
        (toolset,) = build_tools()
    finally:
        reset_turn_capabilities(token)
    (tool,) = toolset.tools.values()
    assert tool.name == spec.name
    assert tool.description == spec.description
    assert tool.function_schema.json_schema == spec.parameters


async def test_ragbits_tools_and_build_tools_offer_the_same_tool() -> None:
    calls = _Calls()
    spec = _turn_spec(calls)
    token = set_turn_capabilities(Capability(tools=[spec]))
    try:
        toolsets = build_tools()
    finally:
        reset_turn_capabilities(token)

    via_toolsets, _ = await _offered(Agent(TestModel(), toolsets=toolsets), spec)
    via_capability, result = await _offered(Agent(TestModel(), capabilities=[RagbitsTools()]), spec)

    assert [(t.name, t.description, t.parameters_json_schema) for t in via_capability] == [
        (t.name, t.description, t.parameters_json_schema) for t in via_toolsets
    ]
    assert via_capability[0].parameters_json_schema == spec.parameters
    assert result.output is not None
    assert len(calls.seen) == 2  # TestModel called the tool on each path, through the declaration
    assert all(isinstance(call["query"], str) for call in calls.seen)


async def test_ragbits_tools_outside_a_turn_offers_nothing() -> None:
    model = TestModel()
    result = await Agent(model, capabilities=[RagbitsTools()]).run("go")
    assert result.output is not None
    assert model.last_model_request_parameters.function_tools == []
