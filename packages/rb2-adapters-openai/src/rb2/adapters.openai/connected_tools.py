"""Render a turn's resolved connections as OpenAI Agents SDK function tools — the ~3-line SDK edge.

All the SDK-agnostic work (grant lookup, token refresh, per-connection isolation, "skip if not
connected", tool discovery, naming + schema) lives in ``rb2.connections.tools`` and is shared
with the Pydantic and Claude adapters. This edge only does the one OpenAI-specific step: wrap each
connection's bound method as a ``function_tool``. Like Pydantic AI, the SDK infers each tool's schema
from the handler (``inspect`` + ``griffe`` + pydantic), so ``ToolSpec.parameters`` is unused here.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from agents import FunctionTool, function_tool
from rb2.connections import resolve_connected_tools

if TYPE_CHECKING:
    from rb2.serve.registration import UserContext


async def build_connection_tools(catalog: Any, user_context: UserContext | None) -> list[FunctionTool]:
    """A flat list of OpenAI function tools for every connection with a usable credential this turn.

    Attach in an agent function: ``Agent(..., tools=[*base_tools, *connection_tools])``. Returns
    ``[]`` when there is no identity or nothing is connected.

    The list is flat, so each tool takes core's connection-qualified ``spec.name`` (via
    ``name_override``) rather than the bare method name the SDK would otherwise infer — two
    connections exposing the same method name would collide into one tool, and the model would
    silently reach the wrong provider.
    """
    tools = await resolve_connected_tools(catalog, user_context)
    return [function_tool(spec.handler, name_override=spec.name) for tool in tools for spec in tool.specs]
