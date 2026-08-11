"""Render a turn's resolved connections as Pydantic AI toolsets — the SDK edge.

All the SDK-agnostic work (grant lookup, token refresh, per-connection isolation, "skip if not
connected", tool discovery, naming + schema) lives in ``rb2.connections.tools`` and is shared
with the OpenAI and Claude adapters. This edge only does the one Pydantic-AI-specific step: register
each connection's bound methods on a ``FunctionToolset``. Pydantic AI infers each tool's schema from
the handler, so ``ToolSpec.parameters`` is unused here — but ``ToolSpec.name`` is not: see below.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic_ai.toolsets import FunctionToolset
from rb2.connections import resolve_connected_tools

if TYPE_CHECKING:
    from rb2.serve.registration import UserContext


async def build_connection_tools(catalog: Any, user_context: UserContext | None) -> list[FunctionToolset]:
    """One ``FunctionToolset`` per connection that currently resolves to a usable credential.

    Ready to pass to ``Agent.run_stream_events(..., toolsets=...)``.

    Each tool is registered under the connection-qualified ``spec.name`` from core, **not** its bare
    method name. A toolset *groups* a connection's tools but does not namespace them: Pydantic AI
    merges every toolset into one flat set of names for the model and refuses to run the turn at all
    if two collide (``UserError: FunctionToolset defines a tool whose name conflicts with existing
    tool from FunctionToolset``). Two connections each exposing e.g. ``list_events`` would therefore
    take down the whole agent — including tools that have nothing to do with connections.
    """
    tools = await resolve_connected_tools(catalog, user_context)
    toolsets: list[FunctionToolset] = []
    for tool in tools:
        if not tool.specs:
            continue
        toolset: FunctionToolset = FunctionToolset()
        for spec in tool.specs:
            # `name=` overrides only the name; the schema and description are still inferred from the
            # handler, exactly as when the tools were handed to the constructor.
            toolset.add_function(spec.handler, name=spec.name)
        toolsets.append(toolset)
    return toolsets
