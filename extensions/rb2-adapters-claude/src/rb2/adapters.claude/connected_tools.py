"""Render a turn's capability tools as an in-process Claude MCP server — the SDK edge.

Claude's *only* mechanism for a Python-defined tool is an in-process MCP server, so this edge is a
little larger than the Pydantic/OpenAI one-liner: it wraps each :class:`ToolSpec` as an ``@tool`` and
assembles one server per turn, closing over whatever each spec's handler closed over (a freshly
resolved credential, typically). Everything SDK-agnostic — which tools the turn has at all, their
names and the JSON Schema ``@tool`` requires — is the capability set core resolved
(``TurnContext.capabilities`` / ``rb2.current_capabilities()``, ADR 0038); this file only does
the MCP-wrapping Claude alone needs.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence

from claude_agent_sdk import McpSdkServerConfig, SdkMcpTool, create_sdk_mcp_server, tool
from rb2.core.capability import Capability, Placement, current_capabilities
from rb2.core.tools import ToolSpec

logger = logging.getLogger(__name__)

# The name the in-process MCP server is registered under. Public because ``adapter.py`` must key
# ``mcp_servers`` with the *same* string the allow-list entries below are built from
# (``mcp__{SERVER_NAME}__{tool}``) — two literals would silently drift, leaving the tools attached but
# not permitted, which only shows up under a stricter ``permission_mode``.
SERVER_NAME = "capabilities"

#: What the SDK prefixes onto every tool this server carries. Built once, here, so the allow-list
#: entries and :func:`wire_name` cannot drift apart — the drift this module's header warns about.
TOOL_PREFIX = f"mcp__{SERVER_NAME}__"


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
    return sdk_tool, f"{TOOL_PREFIX}{tool_name}"


def wire_name(claude_tool_name: str) -> str:
    """Claude's name for a tool, as core named it — the inverse of :data:`TOOL_PREFIX`.

    Core qualifies every tool once, as ``{qualifier}__{method_name}``, precisely so that an adapter
    *cannot* forget to namespace and every SDK shows the model the same string
    (``rb2.core.tools.ToolDescriptor``). Claude is the one edge that must then carry those tools
    over a transport of its own — an in-process MCP server — and the SDK reports the calls it makes
    under ``mcp__{server}__{tool}``. That prefix is the transport, not the tool: left on, the same
    ToolSpec reaches the wire as one name on Pydantic and OpenAI and a different one here, so
    anything keyed on a tool name (the frontend's plan-tool fold, analytics, a tool-name allowlist
    in a channel) silently stops matching for Claude alone.

    Stripped here rather than at the consumer because this module owns the prefix: the constant and
    its inverse sit together, and a consumer cannot know which MCP server a name came from.

    **Only our own server's prefix is removed.** Claude's built-in tools (``WebSearch``, ``Bash``)
    carry no prefix, and a third-party MCP server a deployment attaches keeps its own — that name
    is genuinely that server's, and flattening it could collide with ours.
    """
    if claude_tool_name.startswith(TOOL_PREFIX):
        return claude_tool_name[len(TOOL_PREFIX) :]
    return claude_tool_name


def build_tools(
    capability: Capability | None = None, tools: Sequence[ToolSpec] = ()
) -> tuple[McpSdkServerConfig | None, list[str]]:
    """One in-process MCP server for the application's ``tools`` and every tool in this turn's capability set.

    Returns ``(server, allowed_tool_names)`` — or ``(None, [])`` when the turn has no tools, so the
    adapter can skip wiring ``mcp_servers`` entirely. Catalog-free: with no argument it reads the
    ambient ``rb2.current_capabilities()``; the class adapter passes ``ctx.capabilities``
    explicitly. Built per turn so each tool closes over that turn's state; construction is just
    in-process object assembly (no process, no startup), so the per-turn cost is negligible.

    ``tools`` are the ones the application hands its agent itself — a sub-agent's ``tool_spec()``
    (ADR 0250). They come first; a capability tool with the same name is refused, not shadowed.
    """
    specs = [*tools, *(capability if capability is not None else current_capabilities()).tools]
    names = [spec.name for spec in specs]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise ValueError(f"two tools of this Claude turn share a name: {', '.join(duplicates)}")
    sdk_tools: list[SdkMcpTool] = []
    allowed: list[str] = []
    for spec in specs:
        sdk_tool, allowed_name = _as_sdk_tool(spec)
        sdk_tools.append(sdk_tool)
        allowed.append(allowed_name)
    if not sdk_tools:
        return None, []
    logger.info("Attaching %d tool(s) to the Claude turn: %s", len(allowed), allowed)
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
