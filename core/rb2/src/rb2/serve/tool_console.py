"""An application's declared tools in the launcher console: listed, and called by an operator.

The application hands :func:`tool_console` a :class:`ToolCatalog`, and every configured extension
may hand it one more (``Extension.console_tools``); the console lists them as one. It
reaches them through two launcher-only routes, relayed by the launcher under the operator's console
permissions:

    GET  /api/console/tools               every declared tool: name, schemas, title, group, confirm,
                                          and the tool annotations (read-only, destructive, scope).
    POST /api/console/tools/{name}/call   ``{"arguments": {...}, "invoked_by": str?}`` — call one.

``invoked_by`` is stamped by the launcher from the operator's session, never by the browser; the
token check is what makes it trustworthy here. The catalog binds the tool for that operator, so a
tool acting on a user's behalf acts on the operator's.

A call runs the bound spec's ``raw_handler``: arguments are validated by the declaration's input
model and the result is credential-screened (:func:`rb2.core.tools.screened`). Invalid arguments
answer ``422``; a tool that raises answers ``200`` with ``ok: false`` and the exception, screened
too — the operator is debugging the tool, and the console is where its failure is meant to show.

At server start the console runs the schema gate (``rb2.validate_declarations``) over
every catalog it can reach — the application's and each configured extension's, flagged off or
not — and refuses to start with every problem listed (:func:`check_catalogs`).
"""

from __future__ import annotations

import inspect
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from rb2.core.extension import Extension, Server, ServerContext
from rb2.core.redaction import redact_value
from rb2.core.tool_declaration import ToolDeclaration, declare_tool
from rb2.core.tool_schema import validate_declarations
from rb2.core.tools import ToolDescriptor, ToolSpec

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
    """One declared tool as the console lists it.

    ``title``, ``group`` and ``confirm`` override what the declaration's tool annotations say;
    left unset, the console reads them from there.
    """

    #: Usually a :class:`ToolDeclaration`; any described tool lists, though only a declaration's
    #: input model refuses invalid arguments with a ``422`` before the tool runs.
    declaration: ToolDescriptor
    #: A human name; else the annotations' title, else the declaration's name.
    title: str | None = None
    #: The heading the console lists the tool under; else the annotations' group.
    group: str | None = None
    #: The tool acts on the world (sends, writes, buys): the console asks the operator before calling.
    #: Else whether the annotations claim it ``destructive``.
    confirm: bool | None = None

    def wire(self) -> dict[str, Any]:
        declaration = self.declaration
        annotations = declaration.annotations
        return {
            "name": declaration.name,
            "title": self.title or annotations.title or declaration.name,
            "description": declaration.description,
            "group": self.group or annotations.group,
            "confirm": self.confirm if self.confirm is not None else annotations.destructive is True,
            "read_only": annotations.read_only,
            "destructive": annotations.destructive,
            "scope": annotations.scope,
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


#: What :class:`DeclaredToolCatalog` asks the application for: the handler that runs ``declaration``
#: for ``operator`` (dependencies and trusted context closed over), or ``None`` to refuse. May be async.
Binder = Callable[[ToolDeclaration, str | None], Callable[..., Any] | None | Awaitable[Callable[..., Any] | None]]


class DeclaredToolCatalog:
    """The common :class:`ToolCatalog`: a fixed list of declarations, bound by one function.

    ``tools`` are declarations (listed from their own annotations) or :class:`ConsoleTool` s (for
    an override); ``bind(declaration, operator)`` returns the handler that runs it for that operator,
    which the catalog binds through the declaration (``ToolDeclaration.bind``)::

        catalog = rb2.DeclaredToolCatalog(
            [search_declaration, send_declaration],
            lambda declaration, operator: partial(HANDLERS[declaration.name], operator=operator),
        )

    Handlers with nothing hidden to supply use :meth:`from_handlers` instead.
    """

    def __init__(self, tools: Iterable[ToolDeclaration | ConsoleTool], bind: Binder) -> None:
        listed = [tool if isinstance(tool, ConsoleTool) else ConsoleTool(tool) for tool in tools]
        declarations: dict[str, ToolDeclaration] = {}
        for tool in listed:
            declaration = tool.declaration
            if not isinstance(declaration, ToolDeclaration):
                raise TypeError(f"{declaration.name}: DeclaredToolCatalog takes declarations (rb2.declare_tool)")
            if declaration.name in declarations:
                raise ValueError(f"tool {declaration.name!r} is listed twice")
            declarations[declaration.name] = declaration
        self._tools = tuple(listed)
        self._declarations = declarations
        self._bind = bind

    @classmethod
    def from_handlers(
        cls, handlers: Iterable[Callable[..., Any]] | Mapping[str, Callable[..., Any]]
    ) -> DeclaredToolCatalog:
        """A catalog of simple handlers that need nothing from the application to run.

        Each handler is declared with :func:`rb2.declare_tool` under its own function name; a
        mapping lists them under explicit aliases instead (``{"orders__find": find_order}``). Every
        argument is the model's or operator's to fill, so the handler runs as is for any operator.
        A handler that needs a trusted value — a client, the caller, an unbound ``self`` — belongs in
        the constructor with ``hidden_parameters`` and a binder that supplies it. Only the handlers
        given are listed. The whole list is declared before the catalog exists, so an invalid
        handler leaves nothing half-built::

            catalog = rb2.DeclaredToolCatalog.from_handlers([find_order, list_orders])
        """
        if isinstance(handlers, str | bytes) or callable(handlers) or not isinstance(handlers, Iterable):
            raise TypeError("DeclaredToolCatalog.from_handlers takes a collection of handlers, even for one")
        named = list(handlers.items()) if isinstance(handlers, Mapping) else [(None, handler) for handler in handlers]
        declared: list[ToolDeclaration] = []
        runs: dict[str, Callable[..., Any]] = {}
        for name, handler in named:
            if isinstance(handler, ToolDeclaration) or not callable(handler):
                raise TypeError(
                    f"DeclaredToolCatalog.from_handlers takes functions, got {handler!r}; "
                    "list declarations with DeclaredToolCatalog(tools, bind)"
                )
            if "self" in inspect.signature(handler).parameters:
                raise TypeError(
                    f"{getattr(handler, '__qualname__', handler)!r} needs its owner bound; "
                    "use DeclaredToolCatalog(tools, bind) or pass a bound method"
                )
            declaration = declare_tool(handler, name=name)
            if declaration.name in runs:
                raise ValueError(f"tool {declaration.name!r} is listed twice")
            declared.append(declaration)
            runs[declaration.name] = handler
        return cls(declared, lambda declaration, operator: runs[declaration.name])

    async def tools(self) -> Sequence[ConsoleTool]:
        return self._tools

    @property
    def declarations(self) -> Sequence[ToolDeclaration]:
        """The fixed declarations this catalog lists, in display order."""
        return tuple(self._declarations.values())

    async def bind(self, name: str, operator: str | None) -> ToolSpec | None:
        declaration = self._declarations.get(name)
        if declaration is None:
            return None
        handler = self._bind(declaration, operator)
        if inspect.isawaitable(handler):
            handler = await handler
        return None if handler is None else declaration.bind(handler)


class _MergedCatalog:
    """The application's catalog, then each extension's in id order; the first to list a name owns it."""

    def __init__(self, catalogs: Sequence[tuple[str, ToolCatalog]]) -> None:
        self._catalogs = catalogs

    async def _listed(self) -> list[tuple[ConsoleTool, ToolCatalog]]:
        listed: list[tuple[ConsoleTool, ToolCatalog]] = []
        seen: dict[str, str] = {}
        for owner, catalog in self._catalogs:
            for tool in await catalog.tools():
                name = tool.declaration.name
                if name in seen:
                    logger.warning("Console tool %s of %s is shadowed by %s's", name, owner, seen[name])
                    continue
                seen[name] = owner
                listed.append((tool, catalog))
        return listed

    async def tools(self) -> Sequence[ConsoleTool]:
        return [tool for tool, _ in await self._listed()]

    async def bind(self, name: str, operator: str | None) -> ToolSpec | None:
        for tool, catalog in await self._listed():
            if tool.declaration.name == name:
                return await catalog.bind(name, operator)
        return None


async def _catalog_for(request: Request, catalog: ToolCatalog | None, include_extensions: bool) -> _MergedCatalog:
    """This request's catalogs: the application's, then every configured extension's that is on."""
    catalogs: list[tuple[str, ToolCatalog]] = [] if catalog is None else [("the application", catalog)]
    if include_extensions:
        state = request.app.state
        runtime = getattr(state, "runtime", None)
        for extension in (getattr(state, "extensions", None) or {}).values():
            contributed = extension.console_tools
            if contributed is None:
                continue
            # A feature flag switched off hides the extension's tools with the rest of it.
            if runtime is not None and not await runtime.feature_enabled(extension.id):
                continue
            catalogs.append((f"extension {extension.id!r}", contributed))
    return _MergedCatalog(catalogs)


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


def tool_console_router(catalog: ToolCatalog | None = None, *, include_extensions: bool = True) -> APIRouter:
    """The console's list and call routes, launcher-only."""
    router = APIRouter(prefix=PREFIX, tags=["console"])

    @router.get("", dependencies=[Depends(launcher_only(SCOPE_TOOLS_READ))])
    async def list_tools(request: Request) -> JSONResponse:
        merged = await _catalog_for(request, catalog, include_extensions)
        return _no_store({"tools": [tool.wire() for tool in await merged.tools()]})

    @router.post("/{name}/call", dependencies=[Depends(launcher_only(SCOPE_TOOLS_RUN))])
    async def call_tool(name: str, request: Request) -> JSONResponse:
        body = await _bounded_body(request)
        if body is None:
            return _no_store({"detail": f"Request body exceeds {BODY_MAX} bytes"}, 413)
        try:
            call = ToolCall.model_validate_json(body or b"{}")
        except ValidationError as exc:
            return _no_store({"detail": _errors(exc)}, 422)
        merged = await _catalog_for(request, catalog, include_extensions)
        spec = await merged.bind(name, call.invoked_by)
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


async def _listed_descriptors(catalog: ToolCatalog) -> list[ToolDescriptor]:
    """What ``catalog`` lists: a :class:`DeclaredToolCatalog`'s fixed list, else one ``tools()`` call."""
    if isinstance(catalog, DeclaredToolCatalog):
        return list(catalog.declarations)
    return [tool.declaration for tool in await catalog.tools()]


async def check_catalogs(
    catalog: ToolCatalog | None, extensions: Mapping[str, Extension], *, include_extensions: bool = True
) -> list[str]:
    """Every reason a tool these catalogs list could not be served on every adapter.

    The application's catalog and, with ``include_extensions``, every configured extension's —
    whether or not a feature flag has it off now, since a flag can turn it on without a restart.
    Each catalog is checked on its own: a name one catalog shadows in another is the console's
    precedence rule, not a problem. A catalog other than a :class:`DeclaredToolCatalog`
    is asked for its ``tools()`` once; it takes no request, so it can answer at start.
    """
    catalogs: list[tuple[str, ToolCatalog]] = [] if catalog is None else [("the application", catalog)]
    if include_extensions:
        catalogs.extend(
            (f"extension {extension.id!r}", extension.console_tools)
            for extension in extensions.values()
            if extension.console_tools is not None
        )
    problems: list[str] = []
    for owner, listed in catalogs:
        problems.extend(f"{owner}: {problem}" for problem in validate_declarations(await _listed_descriptors(listed)))
    return problems


def tool_console(catalog: ToolCatalog | None = None, *, include_extensions: bool = True) -> Extension:
    """The extension serving ``catalog`` to the launcher console. Hand it to ``RagbitsApp.configure``.

    With ``include_extensions`` (the default) the console also lists the tools every configured
    extension contributes (``Extension.console_tools``), after the application's; a name
    the application lists is the application's. ``tool_console()`` alone lists only those.

    At server start it runs :func:`check_catalogs` and refuses to start, listing every problem,
    when a listed tool takes a schema some adapter cannot serve.
    """

    @asynccontextmanager
    async def lifespan(ctx: ServerContext) -> AsyncIterator[None]:
        problems = await check_catalogs(catalog, ctx.runtime.extensions, include_extensions=include_extensions)
        if problems:
            listed = "\n  - ".join(problems)
            raise RuntimeError(f"the console's tools cannot be served on every adapter:\n  - {listed}")
        yield

    return Extension(
        EXTENSION_ID,
        server=Server(routers=[tool_console_router(catalog, include_extensions=include_extensions)], lifespan=lifespan),
    )
