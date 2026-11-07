"""Which tool call an in-process MCP handler answers — the id the CLI sends and the SDK drops (ADR 0253).

The Claude Code CLI names the tool use every MCP ``tools/call`` request serves, in the request's
own ``_meta``::

    {"method": "tools/call",
     "params": {"name": "researcher", "arguments": {...},
                "_meta": {"claudecode/toolUseId": "toolu_01…", "progressToken": 2}}}

— the same ``toolu_…`` id the ``tool_use`` block carries, so the same ``toolCallId`` the mapper
streams as ``TOOL_CALL_START``. The Python SDK routes that request to an in-process
(``create_sdk_mcp_server``) server in ``Query._handle_sdk_mcp_request`` and rebuilds the MCP
``CallToolRequest`` from ``name`` and ``arguments`` alone, so a handler never sees it.

:func:`install` wraps that one method: it reads the id off the raw request and runs the original
inside :func:`rb2.core.tools.tool_call_scope`. The SDK serves every control request on its own
task and awaits the handler inside this method, so the scope covers exactly that call's handler —
parallel calls each run in their own task with their own id, and nothing is matched by arguments.
It is installed process-wide when this package is imported, sets nothing for a request without
the id, and changes no request or response. Every in-process server benefits — the capability
server the adapter builds, and one an application builds with :func:`subagent_tool`.

A patch on a private method is a seam the SDK does not promise. If an SDK release renames it,
:func:`install` logs a warning and links nothing — sub-runs go back to ``parentToolCallId: null``
— and the suite's check of the installed SDK fails rather than letting that pass silently.
"""

from __future__ import annotations

import functools
import logging
from typing import Any

from rb2.core.tools import tool_call_scope

logger = logging.getLogger(__name__)

#: Where the CLI puts the tool use id on a ``tools/call`` request's ``_meta``.
TOOL_USE_ID_META = "claudecode/toolUseId"

_INSTALLED = "__ragbits_links_tool_calls__"


def tool_use_id(message: Any) -> str | None:
    """The tool use id a raw MCP ``tools/call`` request names, else ``None``."""
    if not isinstance(message, dict) or message.get("method") != "tools/call":
        return None
    params = message.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    value = meta.get(TOOL_USE_ID_META) if isinstance(meta, dict) else None
    return value if isinstance(value, str) and value else None


def install() -> bool:
    """Wrap the SDK's in-process MCP dispatch so a handler runs in its call's ``tool_call_scope``.

    Idempotent. ``False`` (with a warning) when the installed SDK has no such method to wrap.
    """
    try:
        from claude_agent_sdk._internal.query import Query
    except ImportError:  # pragma: no cover - depends on the SDK's layout
        logger.warning("claude_agent_sdk has no _internal.query.Query; Claude tool calls will not name their id")
        return False
    original = getattr(Query, "_handle_sdk_mcp_request", None)
    if original is None:  # pragma: no cover - depends on the SDK's layout
        logger.warning(
            "claude_agent_sdk Query has no _handle_sdk_mcp_request; Claude tool calls will not name their id"
        )
        return False
    if getattr(original, _INSTALLED, False):
        return True

    @functools.wraps(original)
    async def _handle_sdk_mcp_request(self: Any, server_name: str, message: Any, *args: Any, **kwargs: Any) -> Any:
        with tool_call_scope(tool_use_id(message)):
            return await original(self, server_name, message, *args, **kwargs)

    setattr(_handle_sdk_mcp_request, _INSTALLED, True)
    setattr(Query, "_handle_sdk_mcp_request", _handle_sdk_mcp_request)
    return True


def installed() -> bool:
    """Whether the installed SDK's dispatch is wrapped (the suite pins it against an SDK upgrade)."""
    try:
        from claude_agent_sdk._internal.query import Query
    except ImportError:  # pragma: no cover
        return False
    return bool(getattr(getattr(Query, "_handle_sdk_mcp_request", None), _INSTALLED, False))


__all__ = ["TOOL_USE_ID_META", "install", "installed", "tool_use_id"]
