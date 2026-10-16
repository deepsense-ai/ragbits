"""An application's declared tools in the launcher console (ADR 0169): listed, and called by an operator.

The application hands :func:`tool_console` a :class:`ToolCatalog`. The console reaches it through
two launcher-only routes, relayed by the launcher under the operator's console permissions:

    GET  /api/console/tools               every declared tool: name, schemas, title, group, confirm.
    POST /api/console/tools/{name}/call   ``{"arguments": {...}, "invoked_by": str?}`` — call one.

``invoked_by`` is stamped by the launcher from the operator's session, never by the browser; the
token check is what makes it trustworthy here. The catalog binds the tool for that operator, so a
tool acting on a user's behalf acts on the operator's.

A call runs the bound spec's ``raw_handler``: arguments are validated by the declaration's input
model and the result is credential-screened (:func:`rb2.core.tools.screened`). Invalid arguments
answer ``422``; a tool that raises answers ``200`` with ``ok: false`` and the exception, screened
too — the operator is debugging the tool, and the console is where its failure is meant to show.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from rb2.core.extension import Extension
from rb2.core.redaction import redact_value
from rb2.core.tool_declaration import ToolDeclaration
from rb2.core.tools import ToolSpec

from .launcher import launcher_only

logger = logging.getLogger(__name__)

EXTENSION_ID = "tool_console"
PREFIX = "/api/console/tools"

#: Launcher token scopes: listing the tools, and calling one (``tools.read`` / ``tools.run``).
SCOPE_TOOLS_READ = "tools-read"
SCOPE_TOOLS_RUN = "tools-run"

#: Turns any tool result into JSON; what it cannot encode is shown by its ``repr``.
_JSON: TypeAdapter[Any] = TypeAdapter(Any)

#: The largest call body read, in bytes. The launcher enforces the same bound before relaying.
BODY_MAX = 256 * 1024


@dataclass(frozen=True)
class ConsoleTool:
    """One declared tool as the console lists it."""

    declaration: ToolDeclaration
    #: A human name; the console falls back to the declaration's name.
    title: str | None = None
    #: The heading the console lists the tool under.
    group: str | None = None
    #: The tool acts on the world (sends, writes, buys): the console asks the operator before calling.
    confirm: bool = False

    def wire(self) -> dict[str, Any]:
        declaration = self.declaration
        return {
            "name": declaration.name,
            "title": self.title or declaration.name,
            "description": declaration.description,
            "group": self.group,
            "confirm": self.confirm,
            "input_schema": declaration.parameters,
            "output_schema": declaration.output_schema,
        }


@runtime_checkable
class ToolCatalog(Protocol):
    """The application's side: which tools exist, and each one bound for an operator."""

    async def tools(self) -> Sequence[ConsoleTool]:
        """Every tool the console lists, in display order."""
        ...

    async def bind(self, name: str, operator: str | None) -> ToolSpec | None:
        """The tool ``name`` bound for ``operator`` (the launcher's console subject), or ``None`` if unknown."""
        ...


class ToolCall(BaseModel):
    arguments: dict[str, Any] = Field(default_factory=dict)
    invoked_by: str | None = Field(default=None, max_length=320)


def _errors(exc: ValidationError) -> list[dict[str, Any]]:
    """Validation errors without the rejected input."""
    return [
        {"loc": list(error["loc"]), "msg": error["msg"], "type": error["type"]}
        for error in exc.errors(include_url=False, include_input=False, include_context=False)
    ]


async def _bounded_body(request: Request) -> bytes | None:
    """The request body, or ``None`` when it is larger than ``BODY_MAX`` bytes."""
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > BODY_MAX):
        return None
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > BODY_MAX:
            return None
        body += chunk
    return bytes(body)


def _no_store(content: Any, status_code: int = 200) -> JSONResponse:
    """Tool results can carry user data; never cache them."""
    return JSONResponse(content, status_code=status_code, headers={"Cache-Control": "no-store"})


def tool_console_router(catalog: ToolCatalog) -> APIRouter:
    """The console's list and call routes, launcher-only."""
    router = APIRouter(prefix=PREFIX, tags=["console"])

    @router.get("", dependencies=[Depends(launcher_only(SCOPE_TOOLS_READ))])
    async def list_tools() -> JSONResponse:
        return _no_store({"tools": [tool.wire() for tool in await catalog.tools()]})

    @router.post("/{name}/call", dependencies=[Depends(launcher_only(SCOPE_TOOLS_RUN))])
    async def call_tool(name: str, request: Request) -> JSONResponse:
        body = await _bounded_body(request)
        if body is None:
            return _no_store({"detail": f"Request body exceeds {BODY_MAX} bytes"}, 413)
        try:
            call = ToolCall.model_validate_json(body or b"{}")
        except ValidationError as exc:
            return _no_store({"detail": _errors(exc)}, 422)
        spec = await catalog.bind(name, call.invoked_by)
        if spec is None:
            raise HTTPException(status_code=404, detail="no such tool")
        handler = spec.raw_handler or spec.handler
        logger.info("Console call of tool %s by %s", name, call.invoked_by or "an unnamed operator")
        started = time.perf_counter()
        try:
            result = await handler(**call.arguments)
        except ValidationError as exc:
            # The declaration's input model is named after the tool; anything else is the tool's own failure.
            if exc.title != f"{spec.name}Input":
                return _failed(spec.name, exc, started)
            return _no_store({"detail": _errors(exc)}, 422)
        except Exception as exc:
            return _failed(spec.name, exc, started)
        return _no_store(
            {
                "name": spec.name,
                "ok": True,
                "result": _JSON.dump_python(result, mode="json", fallback=repr),
                "elapsed_ms": _ms(started),
            }
        )

    return router


def _failed(name: str, exc: Exception, started: float) -> JSONResponse:
    logger.warning("Console call of tool %s failed", name, exc_info=exc)
    message, _ = redact_value(str(exc))
    error = {"type": type(exc).__name__, "message": message}
    return _no_store({"name": name, "ok": False, "error": error, "elapsed_ms": _ms(started)})


def _ms(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)


def tool_console(catalog: ToolCatalog) -> Extension:
    """The extension serving ``catalog`` to the launcher console. Hand it to ``RagbitsApp.configure``."""
    return Extension(id=EXTENSION_ID, routers=[tool_console_router(catalog)])
