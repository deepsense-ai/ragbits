"""Render turn capabilities for graph nodes and model tool binding."""

from typing import Any

from langchain_core.tools import StructuredTool
from rb2.adapter import ToolSpec, current_capabilities, tool_call_scope


class _CapabilityTool(StructuredTool):
    async def ainvoke(self, input: Any, config: Any = None, **kwargs: Any) -> Any:
        call_id = input.get("id") if isinstance(input, dict) and input.get("type") == "tool_call" else None
        with tool_call_scope(call_id):
            return await super().ainvoke(input, config, **kwargs)


def render_tool(spec: ToolSpec) -> StructuredTool:
    return _CapabilityTool(
        name=spec.name, description=spec.description, args_schema=spec.parameters, coroutine=spec.handler
    )


def build_tools() -> list[StructuredTool]:
    """The current turn's tools, for both model.bind_tools() and ToolNode()."""
    return [render_tool(spec) for spec in current_capabilities().tools]


def build_context() -> str:
    """Render current context ahead of the user prompt or in a system message."""
    capability = current_capabilities()
    return "\n\n".join(filter(None, (capability.render("system"), capability.render("turn"))))
