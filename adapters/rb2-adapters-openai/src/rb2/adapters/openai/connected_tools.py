"""Render the declared capability schema, including tools with a generic bound handler."""

from __future__ import annotations

import json
from typing import Any

from agents import FunctionTool
from agents.tool_context import ToolContext
from rb2.adapter import Capability, ToolSpec, resolve_capability, tool_call_scope
from rb2.adapter import build_context as build_context


def render_tool(spec: ToolSpec) -> FunctionTool:
    """Use the declared parameters. The bound handler validates and converts arguments."""

    async def invoke(ctx: ToolContext[Any], arguments: str) -> Any:
        try:
            values = json.loads(arguments or "{}")
        except json.JSONDecodeError:
            return "Tool arguments must be a JSON object."
        if not isinstance(values, dict):
            return "Tool arguments must be a JSON object."
        with tool_call_scope(getattr(ctx, "tool_call_id", None)):
            return await spec.handler(**values)

    return FunctionTool(
        name=spec.name,
        description=spec.description,
        params_json_schema=spec.parameters,
        on_invoke_tool=invoke,
        # Keep defaults and optional arguments as declared.
        strict_json_schema=False,
    )


def build_tools(*, capability: Capability | None = None) -> list[FunctionTool]:
    """A flat list of OpenAI function tools for every tool in this turn's capability set.

    Attach in an agent function: ``Agent(..., tools=[*base_tools, *build_tools()])``.
    Pass ``capability=`` to select tools explicitly. Otherwise use the current turn.
    Without either, the result is an empty list.

    Core's qualified ``spec.name`` keeps tools from different producers distinct
    even when their methods share a name.
    """
    return [render_tool(spec) for spec in resolve_capability(capability).tools]
