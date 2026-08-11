"""Render a turn's resolved connections as an in-process Claude MCP server — the SDK edge.

Claude's *only* mechanism for a Python-defined tool is an in-process MCP server, so this edge is a
little larger than the Pydantic/OpenAI one-liner: it wraps each :class:`ToolSpec` as an ``@tool`` and
assembles one server per turn, closing over that turn's freshly-resolved credential. Everything
SDK-agnostic (grant lookup, token refresh, per-connection isolation, tool discovery + the JSON-Schema
that ``@tool`` requires) still lives in ``rb2.connections.tools`` and is shared with the
Pydantic and OpenAI adapters — this file only does the MCP-wrapping Claude alone needs.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

from claude_agent_sdk import McpSdkServerConfig, SdkMcpTool, create_sdk_mcp_server, tool
from rb2.connections import ToolSpec, resolve_connected_tools

if TYPE_CHECKING:
    from rb2.serve.registration import UserContext

logger = logging.getLogger(__name__)

# The name the in-process MCP server is registered under. Public because ``adapter.py`` must key
# ``mcp_servers`` with the *same* string the allow-list entries below are built from
# (``mcp__{SERVER_NAME}__{tool}``) — two literals would silently drift, leaving the tools attached but
# not permitted, which only shows up under a stricter ``permission_mode``.
SERVER_NAME = "connections"


def _as_sdk_tool(spec: ToolSpec) -> tuple[SdkMcpTool, str]:
    """Wrap one ``ToolSpec`` as a Claude SDK tool plus its ``allowed_tools`` identifier.

    Claude's handler receives a single ``args`` dict and must return the content-block shape, so we
    unpack ``args`` as kwargs into the already-authenticated bound method and wrap its return in a
    text block (non-strings are JSON-encoded). The tool takes core's connection-qualified
    ``spec.name``, so several connections can share this one server without colliding, and
    ``spec.parameters`` — a full JSON Schema (``{"type": "object", "properties": ...}``) — is passed
    straight through, which the SDK accepts verbatim as the tool's input schema.
    """
    tool_name = spec.name

    async def _run(args: dict) -> dict:
        # The model controls args: a hallucinated/malformed call (wrong or missing kwargs) or an
        # unhandled error inside the tool must come back as a tool error the model can react to, never
        # an exception that breaks the Claude turn. Pydantic AI / OpenAI get this from their SDKs; the
        # raw MCP handler does not, so we convert it here (matching the SDK's ``is_error`` pattern).
        try:
            result = await spec.handler(**args)
        except Exception as exc:
            logger.exception("Connection tool %s failed", tool_name)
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


async def build_connection_tools(
    catalog: Any, user_context: UserContext | None
) -> tuple[McpSdkServerConfig | None, list[str]]:
    """Build one in-process MCP server for every connection with a usable credential this turn.

    Returns ``(server, allowed_tool_names)`` — or ``(None, [])`` when nothing is connected, so the
    adapter can skip wiring ``mcp_servers`` entirely. Built per turn so each tool closes over that
    turn's freshly-resolved credential; construction is just in-process object assembly (no process,
    no startup), so the per-turn cost is negligible.
    """
    resolved = await resolve_connected_tools(catalog, user_context)
    sdk_tools: list[SdkMcpTool] = []
    allowed: list[str] = []
    for connected in resolved:
        for spec in connected.specs:
            sdk_tool, allowed_name = _as_sdk_tool(spec)
            sdk_tools.append(sdk_tool)
            allowed.append(allowed_name)
    if not sdk_tools:
        return None, []
    logger.info("Attaching %d connection tool(s) to the Claude turn: %s", len(allowed), allowed)
    return create_sdk_mcp_server(name=SERVER_NAME, version="1.0.0", tools=sdk_tools), allowed
