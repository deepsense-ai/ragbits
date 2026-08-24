"""Render a turn's capability tools as an in-process Claude MCP server — the SDK edge.

Claude's *only* mechanism for a Python-defined tool is an in-process MCP server, so this edge is a
little larger than the Pydantic/OpenAI one-liner: it wraps each :class:`ToolSpec` as an ``@tool`` and
assembles one server per turn, closing over whatever each spec's handler closed over (a freshly
resolved credential, typically). Everything SDK-agnostic — which tools the turn has at all, their
names and the JSON Schema ``@tool`` requires — is the capability set core resolved
(``TurnContext.capabilities`` / ``rb2.current_capabilities()``, @nb/adr/0042); this file only does
the MCP-wrapping Claude alone needs.
"""

from __future__ import annotations

import json
import logging

from claude_agent_sdk import McpSdkServerConfig, SdkMcpTool, create_sdk_mcp_server, tool
from rb2.core.capability import Capability, Placement, current_capabilities
from rb2.core.tools import ToolSpec

logger = logging.getLogger(__name__)

# The name the in-process MCP server is registered under. Public because ``adapter.py`` must key
# ``mcp_servers`` with the *same* string the allow-list entries below are built from
# (``mcp__{SERVER_NAME}__{tool}``) — two literals would silently drift, leaving the tools attached but
# not permitted, which only shows up under a stricter ``permission_mode``.
SERVER_NAME = "capabilities"


def _as_sdk_tool(spec: ToolSpec) -> tuple[SdkMcpTool, str]:
    """Wrap one ``ToolSpec`` as a Claude SDK tool plus its ``allowed_tools`` identifier.

    Claude's handler receives a single ``args`` dict and must return the content-block shape, so we
    unpack ``args`` as kwargs into the bound handler and wrap its return in a text block (non-strings
    are JSON-encoded). The tool takes core's qualified ``spec.name``, so several producers can share
    this one server without colliding, and ``spec.parameters`` — a full JSON Schema
    (``{"type": "object", "properties": ...}``) — is passed straight through, which the SDK accepts
    verbatim as the tool's input schema.
    """
    tool_name = spec.name
    # `raw_handler` is None for a spec its producer built by hand rather than through core's `bind`.
    # Falling back to the guarded `handler` keeps such a spec working — it just answers a failure
    # with core's error string instead of reaching the `except` below, so the model loses `is_error`
    # and gains a sentence. Never a hard failure.
    handler = spec.raw_handler or spec.handler

    async def _run(args: dict) -> dict:
        # The model controls args: a hallucinated/malformed call (wrong or missing kwargs) or an
        # unhandled error inside the tool must come back as a tool error the model can react to, never
        # an exception that breaks the Claude turn.
        #
        # **`raw_handler`, deliberately, not `handler`.** Core's `guarded` already turns a raising
        # tool into a plain error *string*, which is the right default for the SDKs that would
        # otherwise tear the turn down — but it would also mean nothing ever reaches the `except`
        # below, and Claude would lose the one thing it has that the others don't: `is_error`, a flag
        # the model reads rather than a sentence it has to interpret. Taking the raw handler is what
        # makes this block live code; it owes the same guarantees `guarded` gives, and honours them
        # below (nothing propagates, only the exception type is surfaced).
        try:
            result = await handler(**args)
        except Exception as exc:
            logger.exception("Tool %s failed", tool_name)
            # The tool result rides back into the model context and the visible TOOL_CALL_RESULT, so
            # surface only the exception *type* — a raw str(exc) from e.g. httpx can embed the upstream
            # URL (query params, sometimes keys). The full exception is in the log above.
            return {
                "content": [{"type": "text", "text": f"Tool {tool_name} failed: {type(exc).__name__}"}],
                "is_error": True,
            }
        text = result if isinstance(result, str) else json.dumps(result, default=str)
        return {"content": [{"type": "text", "text": text}]}

    sdk_tool = tool(tool_name, spec.description, spec.parameters)(_run)
    return sdk_tool, f"mcp__{SERVER_NAME}__{tool_name}"


def build_tools(capability: Capability | None = None) -> tuple[McpSdkServerConfig | None, list[str]]:
    """One in-process MCP server for every tool in this turn's capability set.

    Returns ``(server, allowed_tool_names)`` — or ``(None, [])`` when the turn has no tools, so the
    adapter can skip wiring ``mcp_servers`` entirely. Catalog-free: with no argument it reads the
    ambient ``rb2.current_capabilities()``; the class adapter passes ``ctx.capabilities``
    explicitly. Built per turn so each tool closes over that turn's state; construction is just
    in-process object assembly (no process, no startup), so the per-turn cost is negligible.
    """
    specs = (capability if capability is not None else current_capabilities()).tools
    sdk_tools: list[SdkMcpTool] = []
    allowed: list[str] = []
    for spec in specs:
        sdk_tool, allowed_name = _as_sdk_tool(spec)
        sdk_tools.append(sdk_tool)
        allowed.append(allowed_name)
    if not sdk_tools:
        return None, []
    logger.info("Attaching %d capability tool(s) to the Claude turn: %s", len(allowed), allowed)
    return create_sdk_mcp_server(name=SERVER_NAME, version="1.0.0", tools=sdk_tools), allowed


def build_context(placement: Placement | None = None) -> str:
    """This turn's context blocks rendered as prose — ``"system"``, ``"turn"``, or both (system first).

    Catalog-free like :func:`build_tools`; reads the ambient capability set. Empty string when
    there is nothing to say, so a caller can test it before splicing.
    """
    capability = current_capabilities()
    if placement is not None:
        return capability.render(placement)
    return "\n\n".join(text for text in (capability.render("system"), capability.render("turn")) if text)
