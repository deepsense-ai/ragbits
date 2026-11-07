"""Render a turn's capability tools as a Pydantic AI toolset — the SDK edge.

Which tools the turn has at all, their names and handlers, is the capability set core resolved
(``rb2.current_capabilities()``, ADR 0038) and shared with the OpenAI, Claude and ragbits
adapters. This edge only does the one Pydantic-AI-specific step: render each ``ToolSpec`` as a
``Tool`` on a ``FunctionToolset``. It renders the spec as core described it — ``spec.name``,
``spec.description`` and ``spec.parameters`` as the JSON schema — and infers nothing from the
handler (ADR 0243). A ``ToolDeclaration``'s bound handler validates its own arguments; a schema
Pydantic AI re-inferred from it would be a second derivation of the same contract.

Two shapes read the same renderer: :func:`build_tools` for an agent function that passes
``toolsets=`` per run, and :class:`RagbitsTools` for an ``Agent`` built once with
``capabilities=[RagbitsTools()]``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from pydantic_ai import RunContext, Tool
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.tools import AgentDepsT
from pydantic_ai.toolsets import AbstractToolset, DynamicToolset, FunctionToolset
from rb2.core.capability import Placement, current_capabilities
from rb2.core.tools import ToolSpec, tool_call_scope


def render_tool(spec: ToolSpec) -> Tool[Any]:
    """One ``ToolSpec`` as a Pydantic AI ``Tool``, under its schema and qualified name.

    ``Tool.from_schema`` hands the model ``spec.parameters`` verbatim and calls ``spec.handler``
    with the model's arguments as keywords; Pydantic AI does not validate them against a schema of
    its own. The name is core's qualified ``spec.name``, **not** the bare method name: Pydantic AI
    merges every toolset into one flat set of names for the model and refuses to run the turn at all
    if two collide (``UserError: FunctionToolset defines a tool whose name conflicts with existing
    tool from FunctionToolset``), so two producers each exposing e.g. ``list_events`` would take
    down the whole agent.
    """
    handler = spec.handler

    async def call(ctx: RunContext[Any], **arguments: Any) -> Any:
        # The SDK knows which call this is; code the tool runs (a sub-agent naming the call that
        # delegated to it, ADR 0244) can read it as `rb2.current_tool_call_id()`.
        with tool_call_scope(ctx.tool_call_id):
            return await handler(**arguments)

    return Tool.from_schema(
        call, name=spec.name, description=spec.description, json_schema=spec.parameters, takes_ctx=True
    )


def _toolset(specs: Sequence[ToolSpec]) -> FunctionToolset[Any]:
    return FunctionToolset([render_tool(spec) for spec in specs])


def build_tools() -> list[FunctionToolset]:
    """This turn's capability tools as toolsets, ready for ``Agent.run_stream_events(..., toolsets=...)``.

    Catalog-free: reads the ambient ``rb2.current_capabilities()``; ``[]`` when the turn has no
    tools or outside a served turn (pass ``toolsets=build_tools() or None``). One toolset carries
    the whole set — a toolset *groups* tools but does not namespace them, so grouping by producer
    would buy nothing. Each tool is rendered by :func:`render_tool`, the same as :class:`RagbitsTools`.
    """
    specs = current_capabilities().tools
    if not specs:
        return []
    return [_toolset(specs)]


def _turn_toolset(ctx: RunContext[Any]) -> FunctionToolset[Any] | None:  # noqa: ARG001 — DynamicToolset's signature
    specs = current_capabilities().tools
    return _toolset(specs) if specs else None


@dataclass
class RagbitsTools(AbstractCapability[AgentDepsT]):
    """The current turn's Ragbits tools, as a Pydantic AI capability: ``Agent(..., capabilities=[RagbitsTools()])``.

    For an agent built once and run per turn. Its toolset is a ``DynamicToolset`` that reads
    ``rb2.current_capabilities().tools`` when each run starts (``per_run_step=False``: a turn's
    tools do not change between its model requests) and renders them as :func:`build_tools` does.
    A run outside a served turn has no Ragbits tools. Use it *or* ``toolsets=build_tools()`` on one
    run, not both — the two would offer the same names twice.
    """

    @classmethod
    def get_serialization_name(cls) -> str | None:
        return None  # built in code; an agent spec has no Ragbits turn to read

    def get_toolset(self) -> AbstractToolset[AgentDepsT] | None:
        return DynamicToolset(_turn_toolset, per_run_step=False, id="ragbits-turn-tools")


def build_context(placement: Placement | None = None) -> str:
    """This turn's context blocks rendered as prose — ``"system"``, ``"turn"``, or both (system first).

    For an agent function to splice into its instructions or ahead of the user message. Empty
    string when there is nothing to say.
    """
    capability = current_capabilities()
    if placement is not None:
        return capability.render(placement)
    return "\n\n".join(text for text in (capability.render("system"), capability.render("turn")) if text)
