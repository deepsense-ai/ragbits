"""Render a turn's capability tools as Pi custom tools — the SDK edge, and the bridge that runs them.

Pi has no MCP and no Python tool API: a tool is something a Pi *extension* registers inside the
``pi`` process. So the edge has two halves (ADR 0249):

- the extension, ``extension/ragbits_tools.ts``, shipped in this package and loaded with ``-e`` into
  every Pi the adapter starts. It reads the turn's **tool manifest** — :func:`tool_manifest`, written
  to a file named by ``RAGBITS_PI_TOOLS`` — and registers one Pi tool per entry, under core's qualified
  ``spec.name`` and with ``spec.parameters`` passed through as JSON Schema (Pi validates plain JSON
  Schema natively). Its ``execute`` does not run the tool: it asks the RPC client;
- :class:`ToolBridge`, here, which answers. The question arrives on Pi's stdout as an
  ``extension_ui_request`` (``method: "input"``, ``title`` :data:`CALL_TITLE`, the call as JSON in
  ``placeholder``) and the answer goes back on stdin as the ``extension_ui_response`` with the
  matching ``id`` — Pi's own extension-to-client channel, so a call needs no port, no socket and no
  credential, and only the process that started Pi can answer it.

Which tools a turn has, their names and their handlers, is the capability set core resolved
(``TurnContext.capabilities``, ADR 0038); nothing here decides that.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from rb2.core.capability import Capability, Placement, current_capabilities
from rb2.core.tools import ToolSpec

logger = logging.getLogger(__name__)

#: The ``title`` of an ``extension_ui_request`` that is a tool call rather than a dialog. Must match
#: ``CALL_TITLE`` in ``extension/ragbits_tools.ts``.
CALL_TITLE = "ragbits.tool_call"

#: The Pi extension that registers the manifest's tools. Loaded with ``pi -e <path>``.
EXTENSION_PATH = Path(__file__).resolve().parent / "extension" / "ragbits_tools.ts"

#: The environment variable the extension reads the manifest path from.
MANIFEST_ENV = "RAGBITS_PI_TOOLS"


def tool_manifest(specs: Iterable[ToolSpec]) -> list[dict[str, Any]]:
    """What the Pi extension registers: name, description and JSON-Schema parameters per tool.

    The name is core's qualified ``spec.name`` and reaches the wire unchanged — Pi reports a custom
    tool's calls under exactly the name it was registered with, so there is no transport prefix to
    strip (unlike Claude's ``mcp__{server}__``).
    """
    return [{"name": spec.name, "description": spec.description, "parameters": spec.parameters} for spec in specs]


class ToolBridge:
    """Runs the tool calls Pi forwards for one turn and shapes each answer for the extension."""

    def __init__(self, specs: Iterable[ToolSpec]) -> None:
        self._specs = {spec.name: spec for spec in specs}

    @property
    def names(self) -> list[str]:
        return list(self._specs)

    def __bool__(self) -> bool:
        return bool(self._specs)

    async def answer(self, request: dict[str, Any]) -> dict[str, Any]:
        """``{"text": ..., "isError": ...}`` for one forwarded call; never raises.

        The model controls the arguments, so a hallucinated tool, a malformed call or a tool that
        raises comes back as a failed result the model can react to — Pi marks it ``isError`` —
        never as an exception that ends the turn. **``raw_handler``, deliberately**, for the same
        reason as the Claude edge: core's guarded ``handler`` turns a failure into a plain string,
        and Pi would then report a failed call as a successful one. Taking the raw handler means
        owing what ``guarded`` gives — nothing propagates, and only the exception *type* reaches the
        model, because ``str(exc)`` can carry an upstream URL with its query string.
        """
        name = str(request.get("name") or "")
        spec = self._specs.get(name)
        if spec is None:
            return {"text": f"Tool {name} is not available in this turn", "isError": True}
        arguments = request.get("arguments")
        if not isinstance(arguments, dict):
            arguments = {}
        handler = spec.raw_handler or spec.handler
        try:
            result = await handler(**arguments)
        except Exception as exc:
            logger.exception("Tool %s failed", name)
            return {"text": f"Tool {name} failed: {type(exc).__name__}", "isError": True}
        text = result if isinstance(result, str) else json.dumps(result, default=str)
        return {"text": text, "isError": False}


def build_context(placement: Placement | None = None, capability: Capability | None = None) -> str:
    """This turn's context blocks rendered as prose — ``"system"``, ``"turn"``, or both (system first).

    Catalog-free like the other adapters' ``build_context``: with no ``capability`` it reads the
    ambient ``rb2.current_capabilities()``. Empty string when there is nothing to say.
    """
    capability = capability if capability is not None else current_capabilities()
    if placement is not None:
        return capability.render(placement)
    return "\n\n".join(text for text in (capability.render("system"), capability.render("turn")) if text)
