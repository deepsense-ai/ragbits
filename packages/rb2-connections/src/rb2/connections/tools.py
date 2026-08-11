"""Resolve a turn's connections to SDK-neutral tool descriptors — the SDK-agnostic 90%.

An app declares connections and their tool classes on the extension's catalog object
(``connections().add(...)`` + ``.tools(...)``). This module is the single place that, for one
turn's identity, asks each
declared connection's resolver for a usable credential — generically, through the
``CredentialResolver``/``Connectable`` protocols, never assuming OAuth2 or any particular provider —
instantiates the tool class with it, and describes each public async method as a neutral
:class:`ToolSpec` (a :class:`ToolDescriptor` — name, description, JSON-Schema params — plus the bound
async handler).

The credential never leaves this function: it is baked into the instance *before* any adapter sees
it, so the per-SDK edges (``rb2.adapters.*.connected_tools``) only ever re-shape an
already-authenticated method into their SDK's native tool — they never touch auth. That split is why
a tool class written once runs on every SDK: discovery and schema extraction happen exactly here, in
core, and each adapter renders the same :class:`ToolSpec` list its own way.

**Core owns the whole tool contract, and validates it.** What a tool is *called* (a
connection-qualified name, so two connections can't collide), what its arguments *are* (JSON Schema),
and which methods *count* are decided here — never re-derived at an edge, because every adapter that
re-derived any part of it got a different answer and shipped a different bug. Since none of that needs
a credential, :func:`describe_tools` runs against the plain class, which lets the extension's
boot-time ``configure`` reject a broken tool class at **boot** instead of mid-turn (see
:func:`validation_errors`).

No SDK import lives here (only ``rb2.auth`` + stdlib), which is the whole point — this is the
code all three adapters share.
"""

from __future__ import annotations

import inspect
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, get_args, get_origin, get_type_hints

from .base import Connectable
from .store import ConnectionGrantStore

if TYPE_CHECKING:
    from rb2.serve.registration import UserContext

logger = logging.getLogger(__name__)

# The tightest limit across the SDKs we serve: OpenAI hard-caps a function name at 64 chars and
# allows only [a-zA-Z0-9_-]. A name core hands out must be legal everywhere, so this is the bar.
_MAX_TOOL_NAME = 64
_TOOL_NAME_RE = re.compile(rf"^[a-zA-Z0-9_-]{{1,{_MAX_TOOL_NAME}}}$")


class UnsupportedAnnotation(TypeError):
    """A tool method's parameter cannot be expressed as JSON Schema.

    Raised only while *describing* a class (boot time, or a per-turn rebuild), never while running a
    tool. Guessing instead — the old behaviour, which mapped everything unknown to ``"string"`` — told
    the model to send a string where the handler wanted a ``dict``, so the call failed inside the tool
    with a confusing error rather than here with an actionable one.
    """


@dataclass(frozen=True)
class ToolDescriptor:
    """What a tool *is*, derived from the class alone — no credential, so no handler yet.

    ``name`` is the **connection-qualified** name every SDK shows the model
    (``{connection_id}__{method_name}``). It is qualified here, in core, rather than at each edge:
    method names are unique only *within* a tool class, and an adapter that flattens two connections
    into one namespace either collides silently (OpenAI: the model reaches the wrong provider) or
    refuses to run at all (Pydantic AI raises ``UserError`` and kills the turn). Baking the qualified
    name in here means an adapter *cannot* forget to namespace.

    ``method_name`` is the bare Python method, kept for logs and error messages. ``parameters`` is
    JSON Schema derived from the signature; adapters that infer schemas natively (Pydantic AI, OpenAI)
    ignore it, adapters that require an explicit one (Claude) read it.
    """

    name: str
    method_name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class ToolSpec(ToolDescriptor):
    """A described tool bound to an authenticated instance — what an adapter actually renders.

    ``handler`` is the bound async method with the credential already closed over; calling it just
    runs the tool. It is non-optional on purpose: a spec only exists once a credential resolved, so an
    edge never has to wonder whether it has something callable.
    """

    handler: Callable[..., Awaitable[Any]]


@dataclass(frozen=True)
class ConnectedTool:
    """Every tool one connection contributes for this turn, already authenticated."""

    connection_id: str
    specs: list[ToolSpec]


def describe_tools(cls: type, connection_id: str) -> list[ToolDescriptor]:
    """Describe a tool class's tools — name, description, JSON Schema — without a credential.

    Public async methods become tools (``_``-prefixed skipped). A credential is only needed to *bind*
    a handler, not to describe one, which is what lets the extension validate a tool class
    at boot; :func:`resolve_connected_tools` calls this too and then attaches the bound handlers.

    Members are read off the **class**, not an instance: ``inspect.getmembers`` calls ``getattr`` on
    everything it walks, so walking an instance *evaluates every property* — a lazy HTTP client would
    be built on every turn, and a property that raises would take down discovery for the whole class.
    On the class, a property is just a ``property`` object and is never called.

    Raises :class:`UnsupportedAnnotation` if a parameter cannot be typed.
    """
    described: list[ToolDescriptor] = []
    for method_name, func in inspect.getmembers(cls, predicate=inspect.iscoroutinefunction):
        if method_name.startswith("_"):
            continue
        doc = inspect.getdoc(func) or ""
        described.append(
            ToolDescriptor(
                name=f"{connection_id}__{method_name}",
                method_name=method_name,
                description=doc.split("\n\n", 1)[0].strip(),
                parameters=_json_schema_for(func, owner=f"{cls.__name__}.{method_name}", doc=doc),
            )
        )
    return described


def _tool_candidates(cls: type) -> list[str]:
    """Public routines that *look* like tools — used to report the ones that can't be."""
    return [name for name, _ in inspect.getmembers(cls, predicate=inspect.isroutine) if not name.startswith("_")]


def validation_errors(connection_tool_classes: Mapping[str, type]) -> list[str]:
    """Every reason these tool classes could not be served, as human-readable lines.

    Called by the extension's boot-time ``configure`` so an app with a broken tool class fails at
    **boot**, naming the
    method and the parameter — rather than at the first turn that touches it, where the same mistake
    surfaces as a model-side error, a 400 from the provider, or (worst) a tool the model was never
    offered and nobody noticed. Returns *all* problems at once so one restart shows the whole list.

    What is checked is what actually breaks:

    * the **constructor** can take the credential (``cls(credential)`` is the whole contract, and a
      class that can't be built that way is skipped silently on every turn),
    * every tool can **reach** that credential — a ``@staticmethod``/``@classmethod`` is bound to the
      class, never the instance, so it can never see ``self._token``,
    * every tool's **name** is legal for the strictest SDK we serve, and unique across connections,
    * every parameter can be expressed as JSON Schema *that all three adapters accept*.
    """
    errors: list[str] = []
    seen: dict[str, str] = {}  # tool name -> the connection that claimed it
    for connection_id, cls in sorted(connection_tool_classes.items()):
        errors.extend(f"connection {connection_id!r}: {problem}" for problem in _class_problems(cls))
        _warn_about_skipped(cls)
        try:
            described = describe_tools(cls, connection_id)
        except UnsupportedAnnotation as exc:
            errors.append(f"connection {connection_id!r}: {exc}")
            continue
        if not described:
            errors.append(
                f"connection {connection_id!r}: {cls.__name__} exposes no tools (a tool is a public `async def` method)"
            )
        for tool in described:
            if not _TOOL_NAME_RE.match(tool.name):
                errors.append(
                    f"connection {connection_id!r}: tool name {tool.name!r} "
                    f"({len(tool.name)} chars) is not a legal tool name — it must match "
                    f"[a-zA-Z0-9_-] and be at most {_MAX_TOOL_NAME} characters. Shorten the "
                    "connection id or the method name."
                )
            if (owner := seen.get(tool.name)) is not None:
                errors.append(f"tool name {tool.name!r} is claimed by both {owner!r} and {connection_id!r}")
            seen[tool.name] = connection_id
    return errors


def _class_problems(cls: type) -> list[str]:
    """Everything wrong with a tool *class* itself, independent of any one method's schema."""
    problems: list[str] = []

    # `cls(credential)` is the entire constructor contract. A class that can't be called that way fails
    # inside `resolve_connected_tools`' try/except, so the connection is dropped on every turn with only
    # a log line — the exact silent failure this gate exists to convert into a startup error.
    try:
        signature = inspect.signature(cls)
    except (TypeError, ValueError):  # a class whose __init__ can't be introspected
        signature = None
    if signature is not None:
        try:
            signature.bind("credential")
        except TypeError as exc:
            problems.append(
                f"{cls.__name__}{signature} cannot be constructed as {cls.__name__}(credential) ({exc}) — "
                "a tool class takes exactly one positional argument: the credential its resolver produced"
            )

    # A @staticmethod/@classmethod is bound to the class, never the instance, so it cannot reach the
    # credential `__init__` closed over. It would be published to the model and be structurally unable
    # to do its job — always an author bug, so it is an error rather than a warning.
    for method_name in _tool_candidates(cls):
        static = inspect.getattr_static(cls, method_name, None)
        if isinstance(static, staticmethod | classmethod):
            kind = "a @staticmethod" if isinstance(static, staticmethod) else "a @classmethod"
            problems.append(
                f"{cls.__name__}.{method_name} is {kind}, so it can never reach the credential passed to "
                "__init__ — make it an instance method, or prefix it with an underscore so it is not a tool"
            )
    return problems


def _warn_about_skipped(cls: type) -> None:
    """Name every public method that looks like a tool but isn't one.

    Only ``async def`` methods become tools. A plain ``def`` helper, or an ``async def`` that ``yield``s
    (an async *generator*, which is not a coroutine function), simply doesn't surface — the author sees
    no tool and no error. A warning, not an error: a public sync helper on a tool class is legitimate.

    Fired from :func:`validation_errors`, i.e. **once at boot** — not from :func:`describe_tools`, which
    runs per connection per turn and would repeat this for every user, forever.
    """
    described = {name for name, _ in inspect.getmembers(cls, predicate=inspect.iscoroutinefunction)}
    for method_name in _tool_candidates(cls):
        if method_name in described or isinstance(
            inspect.getattr_static(cls, method_name, None), staticmethod | classmethod
        ):
            continue  # a tool, or already a hard error above
        member = getattr(cls, method_name, None)
        kind = "an async generator" if inspect.isasyncgenfunction(member) else "not `async def`"
        logger.warning(
            "%s.%s is not exposed as a tool (it is %s — only public `async def` methods are). "
            "Prefix it with an underscore to silence this.",
            cls.__name__,
            method_name,
            kind,
        )


async def resolve_connected_tools(catalog: Any, user_context: UserContext | None) -> list[ConnectedTool]:
    """Resolve every currently-usable connection for this identity into neutral tool descriptors.

    ``catalog`` is anything with ``connections()``, ``connection_tool_classes()`` and
    ``database()`` (the app's :class:`rb2.db.Database`, for the grant store) — in
    practice the :class:`~rb2.connections.ConnectionsExtension` the app declared its
    connections on. For each registered class: ask that connection's
    resolver for a credential (fetching its stored grant first, only when the resolver is
    ``Connectable`` — a non-interactive resolver like a static API key has no grant row to fetch),
    instantiate the class with it, and bind its described tools to that instance. A resolver reporting
    ``None`` — not connected, or a revoked/unrefreshable grant — is silently skipped, so one broken or
    absent connection never breaks an otherwise-fine turn. Returns ``[]`` when there is no identity or
    no registered classes.

    The credential is never returned — it lives only for the duration of ``cls(credential)`` and is
    then closed over inside each spec's ``handler``.
    """
    classes = catalog.connection_tool_classes()
    if user_context is None or not classes:
        return []

    declared = catalog.connections()
    resolved: list[ConnectedTool] = []
    # The grant store rides the catalog's own Database handle (captured from ``app.state.db`` by
    # the extension lifespan) — no per-turn connection to open; the store's coroutines run their
    # transactions on a worker thread themselves.
    store = ConnectionGrantStore(catalog.database())
    for connection_id, cls in classes.items():
        spec = declared.get(connection_id)
        if spec is None:
            # Normally caught by the extension's cross-check at build time, but this
            # function is independently callable — a missing catalog entry must be skipped like
            # any other broken connection, never crash the whole turn.
            logger.error("Connection %s has tools registered but was never declared via add(...)", connection_id)
            continue
        # Everything a third-party resolver or tool class can do lives inside this try —
        # `scope_key_for` included. It is a protocol method like any other, so a bug in one
        # connection's resolver must not take down the tools of every *other* connection.
        try:
            scope_key = spec.resolver.scope_key_for(
                user_id=user_context.user_id or "", tenant_id=user_context.tenant_id
            )
            if not scope_key:
                # An unidentified caller is not a scope. Coercing a missing user_id to "" would
                # make it a real, valid lookup key — and any grant ever written under an empty
                # scope would then be handed to whoever showed up without an identity.
                logger.warning(
                    "Skipping connection %s — no scope_key for this identity (user_id=%r, tenant_id=%r)",
                    connection_id,
                    user_context.user_id,
                    user_context.tenant_id,
                )
                continue
            grant = await store.get_grant(scope_key, connection_id) if isinstance(spec.resolver, Connectable) else None
            credential = await spec.resolver.resolve(
                grant, store=store, scope_key=scope_key, connection_id=connection_id
            )
            if credential is None:
                logger.info("Skipping connection %s for %s — not connected or unavailable", connection_id, scope_key)
                continue
            instance = cls(credential)
            specs = [
                ToolSpec(
                    name=tool.name,
                    method_name=tool.method_name,
                    description=tool.description,
                    parameters=tool.parameters,
                    handler=getattr(instance, tool.method_name),
                )
                for tool in describe_tools(cls, connection_id)
            ]
        except Exception:
            logger.exception("Skipping connection %s — building its tools failed", connection_id)
            continue
        if specs:
            resolved.append(ConnectedTool(connection_id=connection_id, specs=specs))
    return resolved


_PRIMITIVES: dict[Any, str] = {str: "string", int: "integer", float: "number", bool: "boolean"}


def _arg_docs(doc: str) -> dict[str, str]:
    """Per-parameter descriptions from a Google-style ``Args:`` section.

    Pydantic AI and OpenAI both harvest these (via ``griffe``) and hand them to the model; Claude reads
    core's schema verbatim, so without this the *same tool class* gives Claude's model materially less
    to work with — every "ask the user if this is unclear" hint the author wrote would be invisible to
    exactly one of the three SDKs. Parsed here rather than pulling in ``griffe``, which would put a
    docstring parser into the deliberately dependency-free core.

    Continuation lines (an indented line under a parameter) are folded into that parameter's text.
    """
    lines = doc.splitlines()
    try:
        start = next(i for i, line in enumerate(lines) if line.strip().rstrip(":").lower() in ("args", "arguments"))
    except StopIteration:
        return {}

    args: dict[str, str] = {}
    current: str | None = None
    for line in lines[start + 1 :]:
        stripped = line.strip()
        if not stripped:
            continue
        if not line[0].isspace():
            break  # dedented back to the docstring body: the Args block is over
        match = re.match(r"^(\w+)\s*(?:\([^)]*\))?\s*:\s*(.*)$", stripped)
        if match and (current is None or not line.startswith((" " * 8, "\t\t"))):
            current = match.group(1)
            args[current] = match.group(2).strip()
        elif current is not None:
            args[current] = f"{args[current]} {stripped}".strip()
    return args


def _json_schema_for(func: Callable[..., Any], *, owner: str, doc: str = "") -> dict[str, Any]:
    """Derive a JSON-Schema object for a tool method's arguments.

    Supports primitives, ``list``/``tuple`` (with an ``items`` type), ``Literal`` (as an enum), and
    ``Optional``/``X | None``. Anything else — a pydantic model, a ``dict``, an unannotated parameter —
    raises :class:`UnsupportedAnnotation` rather than being guessed at.

    Claude is the only *consumer* (Pydantic AI and OpenAI infer their own from the handler), but this is
    validated for *every* adapter, and the accepted set is the **intersection** of what all three can
    serve — not the union. A schema core is happy with but one SDK rejects at run time is exactly the
    failure this boot-time gate exists to prevent, and it is the reason ``dict`` is not on the list
    above (see :func:`_json_schema_for_annotation`).
    """
    # ``get_type_hints`` resolves stringized annotations (``from __future__ import annotations`` /
    # PEP 563), which the tool class almost certainly uses — reading ``param.annotation`` raw would
    # hand back the *string* "int" and collapse every param to "string".
    try:
        hints = get_type_hints(func)
    except Exception as exc:  # an unimportable forward ref, a broken module namespace
        raise UnsupportedAnnotation(f"{owner}: could not resolve type hints ({exc})") from exc

    arg_docs = _arg_docs(doc)
    props: dict[str, Any] = {}
    required: list[str] = []
    for pname, param in inspect.signature(func).parameters.items():
        if pname == "self" or param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue  # `self` is bound away at call time; *args/**kwargs have no single JSON type
        if pname not in hints:
            raise UnsupportedAnnotation(
                f"{owner}: parameter {pname!r} has no type annotation — annotate it so the tool's "
                "schema can be derived (or make the method private with a leading underscore)"
            )
        schema = _json_schema_for_annotation(hints[pname], owner=owner, pname=pname)
        if description := arg_docs.get(pname):
            schema["description"] = description
        if param.default is inspect.Parameter.empty:
            required.append(pname)
        elif param.default is not None:
            schema["default"] = param.default
        props[pname] = schema
    return {"type": "object", "properties": props, "required": required}


def _json_schema_for_annotation(annotation: Any, *, owner: str, pname: str) -> dict[str, Any]:
    """One parameter's annotation -> its JSON Schema. Raises on anything it cannot express."""
    origin = get_origin(annotation)
    args = get_args(annotation)

    # Optional[X] / X | None -> X (its absence is already expressed by `required`).
    if origin is not None and type(None) in args:
        rest = [a for a in args if a is not type(None)]
        if len(rest) != 1:
            raise UnsupportedAnnotation(
                f"{owner}: parameter {pname!r} is a union of several types, which has no single JSON-Schema type"
            )
        return _json_schema_for_annotation(rest[0], owner=owner, pname=pname)

    if origin is Literal:
        # A Literal's members must share one JSON type for the enum to be well formed.
        types = {_PRIMITIVES.get(type(arg)) for arg in args}
        if len(types) != 1 or None in types:
            raise UnsupportedAnnotation(f"{owner}: parameter {pname!r} is a Literal of mixed or non-primitive values")
        return {"type": types.pop(), "enum": list(args)}

    if annotation in _PRIMITIVES:
        return {"type": _PRIMITIVES[annotation]}

    if annotation in (list, tuple) or origin in (list, tuple, Sequence):
        if not args:
            raise UnsupportedAnnotation(
                f"{owner}: parameter {pname!r} is a bare {annotation!r} — parameterize it (e.g. list[str]) "
                "so the model knows what the elements are"
            )
        return {"type": "array", "items": _json_schema_for_annotation(args[0], owner=owner, pname=pname)}

    if annotation is dict or origin in (dict, Mapping):
        # Core could describe this ({"type": "object"}) — but the OpenAI adapter cannot *serve* it. Its
        # `function_tool` runs in strict mode, which requires `additionalProperties: false` on every
        # object, and the schema the SDK infers for a `dict` doesn't set one:
        #     UserError: additionalProperties should not be set for object types
        # The adapter builds its schema from the handler, not from this one, so core cannot fix it by
        # emitting something better. What core accepts must therefore be the *intersection* of what the
        # adapters accept — otherwise a class passes this gate and then dies on one SDK at run time,
        # which is precisely the failure the gate exists to prevent.
        raise UnsupportedAnnotation(
            f"{owner}: parameter {pname!r} is a dict, which the OpenAI adapter cannot serve (its strict "
            "mode rejects an object schema without `additionalProperties: false`). Take the fields as "
            "separate parameters, or a JSON string the tool parses itself."
        )

    raise UnsupportedAnnotation(
        f"{owner}: parameter {pname!r} has type {annotation!r}, which cannot be expressed as JSON Schema "
        "that every adapter can serve. Use a primitive, list[...], Literal[...], or an optional of one "
        "of those."
    )
