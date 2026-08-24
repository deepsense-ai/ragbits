"""Render a turn's capability tools as a Pydantic AI toolset — the SDK edge.

Which tools the turn has at all, their names and handlers, is the capability set core resolved
(``rb2.current_capabilities()``, @nb/adr/0042) and shared with the OpenAI, Claude and ragbits
adapters. This edge only does the one Pydantic-AI-specific step: register each bound handler on a
``FunctionToolset``. Pydantic AI infers each tool's schema from the handler, so ``ToolSpec.parameters``
is unused here — but ``ToolSpec.name`` is not: see below.
"""

from __future__ import annotations

from pydantic_ai.toolsets import FunctionToolset
from rb2.core.capability import Placement, current_capabilities


def build_tools() -> list[FunctionToolset]:
    """This turn's capability tools as toolsets, ready for ``Agent.run_stream_events(..., toolsets=...)``.

    Catalog-free: reads the ambient ``rb2.current_capabilities()``; ``[]`` when the turn has no
    tools or outside a served turn (pass ``toolsets=build_tools() or None``). One toolset carries
    the whole set — a toolset *groups* tools but does not namespace them, so grouping by producer
    would buy nothing.

    Each tool is registered under core's qualified ``spec.name``, **not** its bare method name:
    Pydantic AI merges every toolset into one flat set of names for the model and refuses to run
    the turn at all if two collide (``UserError: FunctionToolset defines a tool whose name conflicts
    with existing tool from FunctionToolset``). Two producers each exposing e.g. ``list_events``
    would therefore take down the whole agent — including tools that have nothing to do with them.
    """
    specs = current_capabilities().tools
    if not specs:
        return []
    toolset: FunctionToolset = FunctionToolset()
    for spec in specs:
        # `name=` overrides only the name; the schema and description are still inferred from the
        # handler, exactly as when the tools were handed to the constructor.
        toolset.add_function(spec.handler, name=spec.name)
    return [toolset]


def build_context(placement: Placement | None = None) -> str:
    """This turn's context blocks rendered as prose — ``"system"``, ``"turn"``, or both (system first).

    For an agent function to splice into its instructions or ahead of the user message. Empty
    string when there is nothing to say.
    """
    capability = current_capabilities()
    if placement is not None:
        return capability.render(placement)
    return "\n\n".join(text for text in (capability.render("system"), capability.render("turn")) if text)
