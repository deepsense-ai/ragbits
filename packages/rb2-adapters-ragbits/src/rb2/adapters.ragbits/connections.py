"""Render a turn's resolved connections as ragbits v1 tools — the SDK edge.

All the SDK-agnostic work (grant lookup, token refresh, per-connection isolation, "skip if not
connected", tool discovery, naming + schema) lives in ``rb2.connections.tools`` and is shared with
the Pydantic, OpenAI and Claude adapters. This edge only does the one v1-specific step: build a
``ragbits.agents.tool.Tool`` per bound handler.

Unlike the SDKs that infer a schema from the handler, v1's ``Tool`` takes its JSON Schema as data —
so ``ToolSpec.parameters`` is used directly instead of re-deriving it, which also means a handler
whose signature ragbits could not introspect still gets a correct schema.
"""

from __future__ import annotations

import contextvars
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from ragbits.agents.tool import Tool
from rb2.connections import resolve_connected_tools

if TYPE_CHECKING:
    from rb2.serve.registration import UserContext

# This turn's resolved connection tools, published for an application that builds its own agent to
# pick up via `connected_tools()`. A ContextVar for the same reason `run_context()` is one: on the
# ChatInterface path the app owns its agent end to end, so there is no argument to hand them to.
# Immutable default — a mutable one is shared by every context that never set it.
_current: contextvars.ContextVar[Sequence[Tool]] = contextvars.ContextVar("ragbits_connected_tools", default=())


def set_connected_tools(tools: Sequence[Tool]) -> contextvars.Token:
    """Publish this turn's connection tools; pass the token to :func:`reset_connected_tools`."""
    return _current.set(tools)


def reset_connected_tools(token: contextvars.Token) -> None:
    _current.reset(token)


def connected_tools() -> list[Tool]:
    """The connection tools this turn's user has unlocked — ready to append to your agent.

    For an application whose agent it builds itself (a mounted ``ChatInterface``), where there is
    no per-turn argument the adapter could pass them through::

        all_tools.extend(connected_tools())

    Returns ``[]`` when nothing is connected, when the app declares no connections, and outside a
    served turn — so the same agent code still runs standalone.
    """
    return list(_current.get())


async def build_connection_tools(catalog: Any, user_context: UserContext | None) -> list[Tool]:
    """A flat list of v1 tools for every connection with a usable credential this turn.

    Attach in an agent function: ``Agent(..., tools=[*base_tools, *connection_tools])``. Returns
    ``[]`` when there is no identity or nothing is connected.

    Each tool keeps core's connection-qualified ``spec.name`` rather than the bare method name:
    v1 flattens every tool into one namespace keyed by name and raises ``AgentToolDuplicateError``
    on a collision, so two connections exposing e.g. ``list_events`` would otherwise take down the
    whole turn.
    """
    tools = await resolve_connected_tools(catalog, user_context)
    return [
        Tool(
            name=spec.name,
            description=spec.description,
            parameters=spec.parameters,
            on_tool_call=spec.handler,
        )
        for tool in tools
        for spec in tool.specs
    ]
