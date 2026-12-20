"""Render turn capabilities for graph nodes and model tool binding."""

from typing import Any

from langchain_core.tools import StructuredTool
from rb2.adapter import Capability, ToolSpec, resolve_capability, tool_call_scope
from rb2.adapter import build_context as build_context


class _CapabilityTool(StructuredTool):
    async def ainvoke(self, input: Any, config: Any = None, **kwargs: Any) -> Any:
        call_id = input.get("id") if isinstance(input, dict) and input.get("type") == "tool_call" else None
        with tool_call_scope(call_id):
            return await super().ainvoke(input, config, **kwargs)


def render_tool(spec: ToolSpec) -> StructuredTool:
    return _CapabilityTool(
        name=spec.name, description=spec.description, args_schema=spec.parameters, coroutine=spec.handler
    )


def build_tools(*, capability: Capability | None = None) -> list[StructuredTool]:
    """Build tools for model.bind_tools() and ToolNode() from a capability or the current turn."""
    return [render_tool(spec) for spec in resolve_capability(capability).tools]
