import asyncio
from functools import partial

import pytest
from pydantic import BaseModel, Field
from rb2.adapters.ragbits.connections import to_tool
from rb2.core.tool_declaration import declare_tool


class Item(BaseModel):
    count: int = Field(ge=1)


async def summarize(items: list[Item], label: str | None = None, *, context: str) -> dict[str, int]:
    """Summarize items.

    Args:
        items: Items to summarize.
            Each count must be positive.
        label: Optional label.
        context: Trusted runtime value.
    """
    assert context == "trusted"
    return {label or "total": sum(item.count for item in items)}


def test_schema_preserves_models_nullability_defaults_and_output() -> None:
    declaration = declare_tool(summarize, name="summarize", hidden_parameters=frozenset({"context"}))
    assert declaration.parameters["$defs"]["Item"]["properties"]["count"]["minimum"] == 1
    assert declaration.parameters["properties"]["items"]["items"]["$ref"] == "#/$defs/Item"
    assert "context" not in declaration.parameters["properties"]
    assert declaration.parameters["required"] == ["items"]
    assert declaration.parameters["properties"]["label"]["default"] is None
    assert {entry["type"] for entry in declaration.parameters["properties"]["label"]["anyOf"]} == {"string", "null"}
    assert declaration.output_schema["additionalProperties"] == {"type": "integer"}
    assert declaration.parameters["properties"]["items"]["description"]


@pytest.mark.asyncio
async def test_ragbits_adapter_validates_and_converts_nested_models() -> None:
    declaration = declare_tool(summarize, name="summarize", hidden_parameters=frozenset({"context"}))
    spec = declaration.bind(partial(summarize, context="trusted"))
    native = to_tool(spec)
    assert native.parameters == declaration.parameters
    assert await native.on_tool_call(items=[{"count": 3}]) == {"total": 3}
    result = await native.on_tool_call(items=[{"count": 0}])
    assert (
        result
        == "Tool summarize was called with invalid arguments: items.0.count: Input should be greater than or equal to 1"
    )
    result = await native.on_tool_call(items=[{"count": 3}], context="spoofed")
    assert result == "Tool summarize was called with invalid arguments: context: Extra inputs are not permitted"


@pytest.mark.asyncio
async def test_sync_binding_and_cancellation() -> None:
    def double(value: int = 2) -> int:
        return value * 2

    async def cancel() -> str:
        raise asyncio.CancelledError

    assert await declare_tool(double, name="double").bind(double).handler() == 4
    with pytest.raises(asyncio.CancelledError):
        await declare_tool(cancel, name="cancel").bind(cancel).handler()


def test_invalid_contract_fails_before_binding() -> None:
    def untyped(value):
        return value

    with pytest.raises(TypeError, match="annotation"):
        declare_tool(untyped, name="untyped")
    with pytest.raises(ValueError, match="Invalid tool name"):
        declare_tool(summarize, name="bad.name")
    with pytest.raises(ValueError, match="unknown hidden"):
        declare_tool(summarize, name="summarize", hidden_parameters=frozenset({"missing"}))


def test_the_name_defaults_to_an_ordinary_function_name_and_an_alias_wins() -> None:
    declaration = declare_tool(summarize, hidden_parameters=frozenset({"context"}))
    assert (declaration.name, declaration.method_name) == ("summarize", "summarize")
    assert declaration.input_model.__name__ == "summarizeInput"

    aliased = declare_tool(summarize, name="items__summarize", hidden_parameters=frozenset({"context"}))
    assert (aliased.name, aliased.method_name) == ("items__summarize", "summarize")
    assert aliased.parameters == {**declaration.parameters, "title": "items__summarizeInput"}


@pytest.mark.parametrize(
    "handler",
    [lambda x: x, partial(summarize, context="trusted")],
    ids=["lambda", "partial"],
)
def test_a_callable_without_an_ordinary_name_needs_one(handler) -> None:
    with pytest.raises(ValueError, match="pass name="):
        declare_tool(handler)
