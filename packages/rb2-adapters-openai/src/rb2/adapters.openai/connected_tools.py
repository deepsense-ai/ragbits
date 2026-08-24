"""Render a turn's capability tools as OpenAI Agents SDK function tools — the ~3-line SDK edge.

Which tools the turn has at all, their names and handlers, is the capability set core resolved
(``rb2.current_capabilities()``, @nb/adr/0042) and shared with the Pydantic, Claude and ragbits
adapters. This edge only does the one OpenAI-specific step: wrap each bound handler as a
``function_tool``. Like Pydantic AI, the SDK infers each tool's schema from the handler (``inspect`` +
``griffe`` + pydantic), so ``ToolSpec.parameters`` is unused here.
"""

from __future__ import annotations

from agents import FunctionTool, function_tool
from rb2.core.capability import Placement, current_capabilities


def build_tools() -> list[FunctionTool]:
    """A flat list of OpenAI function tools for every tool in this turn's capability set.

    Attach in an agent function: ``Agent(..., tools=[*base_tools, *build_tools()])``. Catalog-free:
    reads the ambient ``rb2.current_capabilities()``; ``[]`` when the turn has no tools or outside
    a served turn.

    The list is flat, so each tool takes core's qualified ``spec.name`` (via ``name_override``)
    rather than the bare method name the SDK would otherwise infer — two producers exposing the
    same method name would collide into one tool, and the model would silently reach the wrong one.
    """
    return [function_tool(spec.handler, name_override=spec.name) for spec in current_capabilities().tools]


def build_context(placement: Placement | None = None) -> str:
    """This turn's context blocks rendered as prose — ``"system"``, ``"turn"``, or both (system first).

    For an agent function to splice into its instructions or ahead of the user message. Empty
    string when there is nothing to say.
    """
    capability = current_capabilities()
    if placement is not None:
        return capability.render(placement)
    return "\n\n".join(text for text in (capability.render("system"), capability.render("turn")) if text)
