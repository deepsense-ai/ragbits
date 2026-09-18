import asyncio
from functools import partial

import pytest
from pydantic import BaseModel, Field
from rb2.core.tool_definition import ToolDefinition
from rb2.core.tool_declaration import to_tool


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
    definition = ToolDefinition.from_callable(summarize, name="summarize", hidden_parameters=frozenset({"context"}))
    assert definition.parameters["$defs"]["Item"]["properties"]["count"]["minimum"] == 1
    assert definition.parameters["properties"]["items"]["items"]["$ref"] == "#/$defs/Item"
    assert "context" not in definition.parameters["properties"]
    assert definition.parameters["required"] == ["items"]
    assert definition.parameters["properties"]["label"]["default"] is None
    assert {entry["type"] for entry in definition.parameters["properties"]["label"]["anyOf"]} == {"string", "null"}
    assert definition.output_schema["additionalProperties"] == {"type": "integer"}
    assert definition.parameters["properties"]["items"]["description"]


@pytest.mark.asyncio
async def test_ragbits_adapter_validates_and_converts_nested_models() -> None:
    definition = ToolDefinition.from_callable(summarize, name="summarize", hidden_parameters=frozenset({"context"}))
    spec = definition.bind(partial(summarize, context="trusted"))
    native = to_tool(spec)
    assert native.parameters == definition.parameters
    assert await native.on_tool_call(items=[{"count": 3}]) == {"total": 3}
    result = await native.on_tool_call(items=[{"count": 0}])
    assert isinstance(result, str) and "ValidationError" in result
    result = await native.on_tool_call(items=[{"count": 3}], context="spoofed")
    assert isinstance(result, str) and "ValidationError" in result


@pytest.mark.asyncio
async def test_sync_binding_and_cancellation() -> None:
    def double(value: int = 2) -> int:
        return value * 2

    async def cancel() -> str:
        raise asyncio.CancelledError

    assert await ToolDefinition.from_callable(double, name="double").bind(double).handler() == 4
    with pytest.raises(asyncio.CancelledError):
        await ToolDefinition.from_callable(cancel, name="cancel").bind(cancel).handler()


def test_invalid_contract_fails_before_binding() -> None:
    def untyped(value):
        return value

    with pytest.raises(TypeError, match="annotation"):
        ToolDefinition.from_callable(untyped, name="untyped")
    with pytest.raises(ValueError, match="Invalid tool name"):
        ToolDefinition.from_callable(summarize, name="bad.name")
    with pytest.raises(ValueError, match="unknown hidden"):
        ToolDefinition.from_callable(summarize, name="summarize", hidden_parameters=frozenset({"missing"}))
