"""Render a turn's capability tools as ragbits v1 tools — the SDK edge.

Which tools the turn has at all, their names and handlers, is the capability set core resolved
(``rb2.current_capabilities()``) and shared with the Pydantic, OpenAI and Claude
adapters. This edge only does the one v1-specific step: build a ``ragbits.agents.tool.Tool`` per
bound handler.

Unlike the SDKs that infer a schema from the handler, v1's ``Tool`` takes its JSON Schema as data —
so ``ToolSpec.parameters`` is used directly instead of re-deriving it, which also means a handler
whose signature ragbits could not introspect still gets a correct schema.
"""

from __future__ import annotations

from typing import Any

from rb2.adapter import Capability, ToolSpec, resolve_capability, tool_call_scope
from rb2.adapter import build_context as build_context

from ragbits.agents.tool import Tool

from .tool_calls import install, take

# Installed with the edge that reads it: every v1 tool ragbits renders comes from `to_tool` below,
# and `to_tool` takes the id the wrapped PRE_TOOL step records.
install()


def build_tools(*, capability: Capability | None = None) -> list[Tool]:
    """A flat list of v1 tools for every tool in this turn's capability set.

    Attach in an agent function: ``Agent(..., tools=[*base_tools, *build_tools()])``.
    Pass ``capability=`` to select tools explicitly. Otherwise use the current turn.
    Without either, the result is an empty list.

    Each tool keeps core's qualified ``spec.name`` rather than the bare method name: v1 flattens
    every tool into one namespace keyed by name and raises ``AgentToolDuplicateError`` on a
    collision, so two producers exposing e.g. ``list_events`` would otherwise take down the turn.
    """
    return [to_tool(spec) for spec in resolve_capability(capability).tools]


def connected_tools() -> list[Tool]:
    """The tools this turn's capability set unlocked — the name a mounted ``ChatInterface`` knows.

    For an application whose agent it builds itself, where there is no per-turn argument the
    adapter could pass them through::

        all_tools.extend(connected_tools())

    The same list as :func:`build_tools`; kept under the name the ChatInterface path learned.
    """
    return build_tools()


def to_tool(spec: ToolSpec) -> Tool:
    """Render an application or capability spec without re-deriving its contract.

    The handler runs under the id of the call v1 hands it (``tool_call_scope``), so a
    sub-agent it starts names the call that delegated to it.
    """
    name, handler = spec.name, spec.handler

    async def on_tool_call(**arguments: Any) -> Any:
        with tool_call_scope(take(name)):
            return await handler(**arguments)

    return Tool(name=name, description=spec.description, parameters=spec.parameters, on_tool_call=on_tool_call)
