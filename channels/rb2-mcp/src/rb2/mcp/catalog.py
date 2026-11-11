"""What an MCP channel exposes: the application's tools and resources, per caller (ADR 0265).

A tool is the application's own — a function, or a :func:`rb2.declare_tool` declaration — and runs
through the declaration exactly as it does for an agent and for the console: its input model validates
the arguments, its result is credential-screened (ADR 0057), a failure reaches the caller as the
exception's type only. The channel adds one thing an agent's roster does not need: **who is calling**.
A tool whose annotations name a ``scope`` (ADR 0241) is listed and callable only for a caller holding it,
and a parameter typed :class:`~rb2.ext.Principal` is filled with the caller and never shown to the
client.
"""

from __future__ import annotations

import inspect
import json
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, get_type_hints

from pydantic import ValidationError
from pydantic_core import to_jsonable_python
from rb2.ext import Principal
from rb2.ext.tools import ToolDeclaration, declare_tool

logger = logging.getLogger(__name__)

#: What ``bind`` answers for a declaration and a caller: the handler that runs it for them (their
#: identity and the application's clients closed over), or ``None`` when it is not theirs to run.
Binder = Callable[[ToolDeclaration, Principal], Callable[..., Any] | None | Awaitable[Callable[..., Any] | None]]

#: What a resource reads: its content, or a function of the caller (sync or async) answering it.
ResourceContent = str | bytes | Callable[..., Any]


class ToolRefused(Exception):
    """A call the caller may not make — an unknown tool, a scope they do not hold, a binder's ``None``.
    Said to the client as the same sentence whichever it was, so a caller learns nothing about tools
    it cannot see."""


@dataclass(frozen=True)
class McpResource:
    """One resource the channel serves (MCP ``resources/list`` and ``resources/read``).

    ``read`` is the content itself, or a function answering it — taking the calling
    :class:`~rb2.ext.Principal` when it has a parameter, sync or async. Text is served as text,
    ``bytes`` as a blob. ``scope`` hides the resource from a caller who does not hold it."""

    uri: str
    name: str
    read: ResourceContent
    description: str | None = None
    title: str | None = None
    mime_type: str | None = None
    scope: str | None = None

    async def content(self, principal: Principal) -> str | bytes:
        if isinstance(self.read, (str, bytes)):
            return self.read
        takes_caller = bool(inspect.signature(self.read).parameters)
        value = self.read(principal) if takes_caller else self.read()
        if inspect.isawaitable(value):
            value = await value
        if not isinstance(value, (str, bytes)):
            value = json.dumps(to_jsonable_python(value))
        return value


@dataclass(frozen=True)
class _Tool:
    declaration: ToolDeclaration
    #: The function itself, when the tool was handed in as one; ``None`` for a declaration ``bind`` runs.
    handler: Callable[..., Any] | None = None
    #: The hidden parameter the caller is passed as, when the function has one.
    principal_parameter: str | None = None


@dataclass
class Catalog:
    """The tools and resources one channel serves, keyed by name and URI."""

    tools: dict[str, _Tool] = field(default_factory=dict)
    resources: dict[str, McpResource] = field(default_factory=dict)
    bind: Binder | None = None

    @classmethod
    def build(
        cls,
        tools: Iterable[ToolDeclaration | Callable[..., Any]],
        resources: Iterable[McpResource],
        bind: Binder | None,
    ) -> Catalog:
        catalog = cls(bind=bind)
        for tool in tools:
            entry = _entry(tool)
            name = entry.declaration.name
            if name in catalog.tools:
                raise ValueError(f"mcp(): tool {name!r} is listed twice")
            if entry.handler is None and bind is None:
                raise ValueError(
                    f"mcp(): tool {name!r} is a declaration, so the channel needs `bind` to run it — or pass "
                    "the function itself"
                )
            catalog.tools[name] = entry
        for resource in resources:
            if not isinstance(resource, McpResource):
                raise TypeError(f"mcp(): resources are McpResource, got {type(resource).__name__}")
            if resource.uri in catalog.resources:
                raise ValueError(f"mcp(): resource {resource.uri!r} is listed twice")
            catalog.resources[resource.uri] = resource
        return catalog

    # --- what a caller sees -----------------------------------------------------------------------

    def visible_tools(self, held: frozenset[str]) -> list[ToolDeclaration]:
        return [
            entry.declaration for entry in self.tools.values() if _admits(entry.declaration.annotations.scope, held)
        ]

    def visible_resources(self, held: frozenset[str]) -> list[McpResource]:
        return [resource for resource in self.resources.values() if _admits(resource.scope, held)]

    def resource(self, uri: str, held: frozenset[str]) -> McpResource | None:
        found = self.resources.get(uri)
        return found if found is not None and _admits(found.scope, held) else None

    # --- calling ------------------------------------------------------------------------------------

    async def call(self, name: str, arguments: Mapping[str, Any], principal: Principal, held: frozenset[str]) -> Any:
        """Run ``name`` for ``principal``: its argument check, its screen, its own result — or
        :class:`ToolRefused`. A failure inside the tool propagates for the caller to report."""
        entry = self.tools.get(name)
        if entry is None or not _admits(entry.declaration.annotations.scope, held):
            raise ToolRefused(f"No tool {name!r} is available to you.")
        handler = await self._handler(entry, principal)
        if handler is None:
            raise ToolRefused(f"No tool {name!r} is available to you.")
        spec = entry.declaration.bind(handler)
        assert spec.raw_handler is not None
        return await spec.raw_handler(**dict(arguments))

    async def _handler(self, entry: _Tool, principal: Principal) -> Callable[..., Any] | None:
        if entry.handler is not None:
            if entry.principal_parameter is None:
                return entry.handler
            return _with_caller(entry.handler, entry.principal_parameter, principal)
        assert self.bind is not None
        bound = self.bind(entry.declaration, principal)
        if inspect.isawaitable(bound):
            bound = await bound
        return bound


def _admits(scope: str | None, held: frozenset[str]) -> bool:
    return scope is None or scope in held


def _entry(tool: ToolDeclaration | Callable[..., Any]) -> _Tool:
    if isinstance(tool, ToolDeclaration):
        return _Tool(tool)
    if not callable(tool):
        raise TypeError(f"mcp(): a tool is a function or a rb2.declare_tool declaration, got {tool!r}")
    name = getattr(tool, "__name__", None)
    if not isinstance(name, str):
        raise TypeError(f"mcp(): {tool!r} has no name; declare it with rb2.declare_tool(..., name=...)")
    caller = _principal_parameter(tool)
    declaration = declare_tool(tool, name=name, hidden_parameters=(caller,) if caller else ())
    return _Tool(declaration, handler=tool, principal_parameter=caller)


def _principal_parameter(func: Callable[..., Any]) -> str | None:
    """The parameter typed :class:`Principal`, which the channel fills with the caller."""
    try:
        hints = get_type_hints(func)
    except Exception:  # an unresolvable hint is declare_tool's to report, with a better message
        return None
    named = [key for key, hint in hints.items() if key != "return" and hint is Principal]
    if len(named) > 1:
        raise TypeError(f"mcp(): {getattr(func, '__name__', func)!r} takes the caller twice ({', '.join(named)})")
    return named[0] if named else None


def _with_caller(func: Callable[..., Any], parameter: str, principal: Principal) -> Callable[..., Any]:
    if inspect.iscoroutinefunction(func):

        async def run_async(**arguments: Any) -> Any:
            return await func(**arguments, **{parameter: principal})

        return run_async

    def run(**arguments: Any) -> Any:
        return func(**arguments, **{parameter: principal})

    return run


# --- what a call answers -----------------------------------------------------------------------------


def failure_text(name: str, exc: Exception) -> str:
    """A tool failure as the caller is told it — the argument errors for a bad call (never the input),
    the exception's type for anything else, as core's guard words it for a model (ADR 0242)."""
    if isinstance(exc, ValidationError) and exc.title == f"{name}Input":
        errors = exc.errors(include_url=False, include_input=False, include_context=False)
        listed = "; ".join(f"{'.'.join(map(str, error['loc'])) or 'arguments'}: {error['msg']}" for error in errors)
        return f"Tool {name} was called with invalid arguments: {listed}"
    return f"Tool {name} failed: {type(exc).__name__}"


def output_schema(declaration: ToolDeclaration) -> tuple[dict[str, Any] | None, bool]:
    """The ``outputSchema`` MCP is told, and whether a result is wrapped as ``{"result": …}`` to fit it:
    MCP's structured content is always an object, so any other declared output is wrapped."""
    schema = declaration.output_schema
    if schema is None:
        return None, False
    if schema.get("type") == "object":
        return schema, False
    defs = schema.pop("$defs", None) if isinstance(schema, dict) else None
    wrapped: dict[str, Any] = {"type": "object", "properties": {"result": schema}, "required": ["result"]}
    if defs:
        wrapped["$defs"] = defs
    return wrapped, True


def result_parts(value: Any, *, wrapped: bool, structured: bool) -> tuple[str, dict[str, Any] | None]:
    """A tool's result as MCP text, and as structured content where the tool declared an output."""
    if isinstance(value, str) and not structured:
        return value, None
    jsonable = to_jsonable_python(value, fallback=str)
    text = value if isinstance(value, str) else json.dumps(jsonable, ensure_ascii=False)
    if not structured:
        return text, None
    if wrapped:
        return text, {"result": jsonable}
    return text, jsonable if isinstance(jsonable, dict) else {"result": jsonable}


def tool_names(declarations: Sequence[ToolDeclaration]) -> list[str]:
    return [declaration.name for declaration in declarations]
