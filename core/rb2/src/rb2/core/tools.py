"""The tool contract every agent-space producer shares — SDK-neutral tool specs (ADR 0038).

A tool an extension hands the model is, for core, three facts plus a callable: what it is
*called*, what its arguments *are* (JSON Schema), what it *does* (its description), and the bound
async ``handler`` that runs it. :class:`ToolSpec` is that shape; :func:`describe_tools` derives the
first three from a plain Python class (every public ``async def`` method is a tool), and
:func:`validation_errors` checks a set of such classes at **boot** so a broken tool class fails the
server start rather than a user's turn.

Promoted here from ``rb2.connections.tools`` — connections were the first producer, and the
SDK-agnostic 90% (discovery, naming, schema extraction, the guarded handler) never depended on a
credential. It lives in core so that a second producer (a calendar extension, a knowledge base) does
not copy it, and so every adapter package renders the *same* spec its own way: Claude's in-process
MCP server, an OpenAI ``function_tool``, a Pydantic AI ``FunctionToolset``, a ragbits v1 ``Tool``.
Adapters read specs off :class:`~rb2.core.capability.Capability`; they never re-derive any part
of the contract, because every adapter that re-derived any part of it got a different answer and
shipped a different bug.

Names are **qualified** here, not at the edges: a producer describes its class under a
``qualifier`` (a connection id, an extension id) and every tool becomes ``{qualifier}__{method}``,
so two producers exposing ``list_events`` cannot collide into one tool for the model. An adapter
that flattens every spec into one namespace — all four do — therefore cannot forget to namespace.

No SDK, no framework and no extension import lives here — stdlib, plus core's own
:mod:`rb2.core.redaction` and the deepest settings layer (:mod:`rb2.config`) that decides
whether its screen is on. That is the point: this is the code every producer and every adapter
share.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, get_args, get_origin, get_type_hints

from rb2.config import tool_result_screen_enabled

from .redaction import exceeds_inline_limit, redact_value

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

    For connection-class discovery, ``name`` is the **qualified** name every SDK shows the model
    (``{qualifier}__{method_name}``,
    the qualifier being the producer's own key — a connection id, an extension id). It is qualified
    here, in core, rather than at each edge: method names are unique only *within* a tool class, and
    an adapter that flattens two producers into one namespace either collides silently (OpenAI: the
    model reaches the wrong provider) or refuses to run at all (Pydantic AI raises ``UserError`` and
    kills the turn). Baking the qualified name in here means an adapter *cannot* forget to namespace.

    The obligation runs the other way too: **an adapter may not re-namespace on the wire.** Whatever
    an SDK needs to call the tool internally, the name reaching the event log is this one, so a
    consumer keyed on a tool name — the frontend's plan-tool fold, analytics, a channel's allowlist —
    matches on every adapter or on none. Claude is the case that proves it: its tools ride an
    in-process MCP server and the SDK reports them as ``mcp__{server}__{tool}``, so its mapper strips
    that prefix back off (``rb2.adapters.claude.connected_tools.wire_name``). See
    ``tests/test_tool_name_parity_across_adapters.py``, which checks the adapters against each other
    rather than each against itself — the only way this class of drift shows up.

    ``method_name`` is the bare Python method, kept for logs and error messages. ``parameters`` is
    JSON Schema derived from the signature; adapters that infer schemas natively (Pydantic AI, OpenAI)
    ignore it, adapters that require an explicit one (Claude) read it.
    """

    # Explicit application definitions may keep an existing unique wire name. Their
    # producer owns collision checks, just as connection producers own qualifiers.
    name: str
    method_name: str
    description: str
    parameters: dict[str, Any]
    output_schema: dict[str, Any] | None = field(default=None, kw_only=True)
    """Successful return schema, when declared; None means unspecified, not JSON null."""


@dataclass(frozen=True)
class ToolSpec(ToolDescriptor):
    """A described tool bound to an authenticated instance — what an adapter actually renders.

    ``handler`` is the bound async method with the credential already closed over; calling it just
    runs the tool. It is non-optional on purpose: a spec only exists once a credential resolved, so an
    edge never has to wonder whether it has something callable.

    It is also **guarded** (:func:`guarded`): a tool that raises returns a short error string naming
    the exception type instead of propagating, so one failing tool call cannot take down the turn on
    the SDKs whose own machinery would let it. **This is the one to use** unless an edge has a
    specific reason not to; the safe behaviour is the default precisely because two of four edges
    already proved that a boundary each edge must remember gets forgotten.

    ``raw_handler`` is the same bound method *unguarded*, for an edge that renders a tool failure in
    its SDK's own shape and would otherwise never see one — Claude's ``is_error`` content block is
    the only such case today. Taking it means taking on the try/except and the sanitization that come
    with it: only the exception **type** may reach the model (see :func:`guarded` for why), and
    nothing may propagate into the turn. It is raw with respect to *errors* only — it is still
    screened for credentials (:func:`screened`), because that is not an edge's decision to make.

    It defaults to ``None`` because a producer may build a spec by hand (a single async function,
    no class) and never bind a raw form. :func:`bind` — the one place core builds one from a
    described class — always sets it, so ``None`` means "someone else built this spec"; an edge
    wanting the raw form must fall back to ``handler``, which is strictly safer (it degrades to a
    guarded error string rather than an unhandled raise).
    """

    handler: Callable[..., Awaitable[Any]]
    raw_handler: Callable[..., Awaitable[Any]] | None = None


def describe_tools(cls: type, qualifier: str) -> list[ToolDescriptor]:
    r"""Describe a tool class's tools — name, description, JSON Schema — without an instance.

    Public async methods become tools (``_``-prefixed skipped), each named ``{qualifier}__{method}``.
    An instance (a credential, a client) is only needed to *bind* a handler, not to describe one,
    which is what lets a producer validate a tool class at boot; at turn time it describes again and
    :func:`bind`\ s the result to the instance it built.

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
                name=f"{qualifier}__{method_name}",
                method_name=method_name,
                description=doc.split("\n\n", 1)[0].strip(),
                parameters=_json_schema_for(func, owner=f"{cls.__name__}.{method_name}", doc=doc),
            )
        )
    return described


def _tool_candidates(cls: type) -> list[str]:
    """Public routines that *look* like tools — used to report the ones that can't be."""
    return [name for name, _ in inspect.getmembers(cls, predicate=inspect.isroutine) if not name.startswith("_")]


def validation_errors(tool_classes: Mapping[str, type], *, owner: str = "connection") -> list[str]:
    """Every reason these tool classes (keyed by their qualifier) could not be served, as lines.

    Called by a producer's boot-time ``configure`` so an app with a broken tool class fails at
    **boot**, naming the method and the parameter — rather than at the first turn that touches it,
    where the same mistake surfaces as a model-side error, a 400 from the provider, or (worst) a tool
    the model was never offered and nobody noticed. Returns *all* problems at once so one restart
    shows the whole list. ``owner`` is the producer's word for a qualifier, used in the messages.

    What is checked is what actually breaks:

    * the **constructor** can take one positional argument (``cls(credential)`` is the whole
      contract, and a class that can't be built that way is skipped silently on every turn),
    * every tool can **reach** that argument — a ``@staticmethod``/``@classmethod`` is bound to the
      class, never the instance, so it can never see ``self._token``,
    * every tool's **name** is legal for the strictest SDK we serve, and unique across qualifiers,
    * every parameter can be expressed as JSON Schema *that every adapter accepts*.
    """
    errors: list[str] = []
    seen: dict[str, str] = {}  # tool name -> the qualifier that claimed it
    for qualifier, cls in sorted(tool_classes.items()):
        errors.extend(f"{owner} {qualifier!r}: {problem}" for problem in _class_problems(cls))
        _warn_about_skipped(cls)
        try:
            described = describe_tools(cls, qualifier)
        except UnsupportedAnnotation as exc:
            errors.append(f"{owner} {qualifier!r}: {exc}")
            continue
        if not described:
            errors.append(
                f"{owner} {qualifier!r}: {cls.__name__} exposes no tools (a tool is a public `async def` method)"
            )
        for tool in described:
            if not _TOOL_NAME_RE.match(tool.name):
                errors.append(
                    f"{owner} {qualifier!r}: tool name {tool.name!r} "
                    f"({len(tool.name)} chars) is not a legal tool name — it must match "
                    f"[a-zA-Z0-9_-] and be at most {_MAX_TOOL_NAME} characters. Shorten the "
                    f"{owner} id or the method name."
                )
            if (claimed := seen.get(tool.name)) is not None:
                errors.append(f"tool name {tool.name!r} is claimed by both {claimed!r} and {qualifier!r}")
            seen[tool.name] = qualifier
    return errors


def _class_problems(cls: type) -> list[str]:
    """Everything wrong with a tool *class* itself, independent of any one method's schema."""
    problems: list[str] = []

    # `cls(credential)` is the entire constructor contract. A class that can't be called that way fails
    # inside the producer's per-turn try/except (connections' `resolve_connected_tools`), so it is
    # dropped on every turn with only a log line — the exact silent failure this gate exists to
    # convert into a startup error.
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
    runs per producer per turn and would repeat this for every user, forever.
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


def guarded(handler: Callable[..., Awaitable[Any]], *, tool_name: str) -> Callable[..., Awaitable[Any]]:
    """One tool's bound method, wrapped so its failure is a *tool* failure and not a *turn* failure.

    A tool typically talks to a third-party provider on a credential that can be revoked between
    turns, so raising is its normal bad day: a 401, an ``httpx.ConnectError``, a ``KeyError`` on a
    response shape that changed. The model can react to any of those if it is told; it cannot react
    to the run being torn down. Only two of the four SDKs we serve convert an exception into a tool
    result on their own — OpenAI's does, Claude's edge hand-rolls it, and **Pydantic AI and ragbits
    do neither** (Pydantic AI's ``FunctionToolset.call_tool`` catches only ``TimeoutError`` and asks
    tools to raise ``ModelRetry``/``ToolFailed`` deliberately; v1 invokes the tool bare). So the
    boundary lives here, at the one place a handler is bound, rather than in each edge — where two of
    four already proved it gets forgotten.

    ``functools.wraps`` is not cosmetic: the Pydantic AI and OpenAI edges infer each tool's schema
    from this object (``add_function(spec.handler)`` / ``function_tool(spec.handler)``), reading its
    name, docstring, ``inspect.signature`` and type hints. Without it both edges would see
    ``(*args, **kwargs)`` and publish a tool with no arguments.

    The ``__wrapped__`` link ``wraps`` leaves behind is what carries that: ``inspect.signature``
    follows it and reports the *original* method's signature, so the parameter hints reach both edges
    correctly even for a tool class using PEP 563 stringized annotations — those resolve against the
    tool module's globals, not this one's. (An earlier version of this function also deleted the
    ``return`` key from the copied ``__annotations__``, on the grounds that a wrapper answering a
    failure with a string must not claim the method's declared return type. It never worked:
    ``signature`` unwraps and hands back ``-> list[dict]`` regardless, so the deletion only ever hid
    the annotation from a ``get_type_hints`` call no edge makes. It is gone rather than repaired —
    neither edge reads a return type to build an *input* schema, and severing ``__wrapped__`` to
    enforce the point would cost the parameter inference above, which is the thing that actually
    matters.)

    Only the exception **type** reaches the model: the return value rides into the model context and
    the visible tool result, and an httpx message can carry the upstream URL with its query string —
    sometimes a key. The traceback goes to the log, where it belongs.

    ``Exception``, not ``BaseException``, so ``asyncio.CancelledError`` still propagates and a client
    disconnect cancels the turn as it should.

    The accepted cost: a tool can no longer raise Pydantic AI's ``ModelRetry`` to drive a retry,
    because this swallows it first. That was never portable — the same raise does nothing useful on
    the other three SDKs — so it already broke the "write it once, it runs on every SDK" promise it
    appears to serve.
    """

    @functools.wraps(handler)
    async def run(*args: Any, **kwargs: Any) -> Any:
        try:
            return await handler(*args, **kwargs)
        except Exception as exc:
            logger.exception("Tool %s failed", tool_name)
            return f"Tool {tool_name} failed: {type(exc).__name__}"

    return run


def screened(handler: Callable[..., Awaitable[Any]], *, tool_name: str) -> Callable[..., Awaitable[Any]]:
    """One tool's bound method, wrapped so a credential in its result never reaches the model (ADR 0057).

    The motivating case: a user asks for one line out of a file and the tool hands back the whole
    file, secrets included. The model did not need them, cannot unsee them, and everything
    downstream — its own reasoning, the event log, the memory that replays next turn — now carries
    them. Taking the value out *here*, before the result is a result, is the only intervention that
    costs nothing: nothing persisted is ever rewritten, so no prompt prefix changes and no provider
    cache is invalidated. Redacting storage afterwards is the strictly weaker fallback, and it is
    the event log's job (:meth:`rb2.core.store.AguiStore.append_events`), not this one's.

    It sits beside :func:`guarded`, in :func:`bind`, for the same reason that one does: a boundary
    every edge must remember is a boundary that gets forgotten. Four SDKs render these specs and
    two of them already proved the point with error handling — so the screen wraps the bound method
    *before* either handler form is built, and no adapter, present or future, can route around it.

    Fail-open, loudly. A screening bug is not a reason to fail a user's turn: the exception is
    logged with a traceback and the **unscreened** value is returned, which is the same trade the
    connections store makes when one connection fails to decode. The alternative — refusing the
    result — turns a detector bug into an outage, and this codebase already decided that question.

    The log line names the tool and the *kinds* of credential found, never the value: a warning
    that quotes the secret it just withheld has withheld nothing.

    A large result is scanned on a worker thread. Scanning is synchronous CPU work costing about a
    quarter-second per megabyte, and a tool that reads a file the caller does not control — the
    exact payload this screen exists for — can hand back tens of megabytes without anything
    pathological happening. Inline, that is a dead event loop for every other conversation on the
    server. The threshold keeps the ordinary sub-kilobyte result on the fast path, where a thread
    hop would cost more than the scan.

    The thread only pays off because the detector chunks a long string (``redaction._CHUNK``):
    ``re`` holds the GIL for the whole of one ``sub`` call, so offloading an unchunked scan just
    moves the stall to a thread that still owns the interpreter. The two together are what bound
    it.
    """

    @functools.wraps(handler)
    async def run(*args: Any, **kwargs: Any) -> Any:
        result = await handler(*args, **kwargs)
        if not tool_result_screen_enabled():
            return result
        try:
            screened_result, found = (
                await asyncio.to_thread(redact_value, result) if exceeds_inline_limit(result) else redact_value(result)
            )
        except Exception:
            logger.exception(
                "Credential screening failed for tool %s — passing its result through unscreened", tool_name
            )
            return result
        if found:
            logger.warning("Withheld %s from tool %s's result before the model saw it", ", ".join(found), tool_name)
        return screened_result

    return run


def bind(tool: ToolDescriptor, instance: Any) -> ToolSpec:
    """One described tool bound to an instance (a credential closed over), in both forms an edge may ask for.

    The same bound method twice over: once wrapped so a failure is a tool result, once bare for an
    edge that renders failures itself. Bound once and shared, so the two can never diverge into
    calling different methods.

    Both forms are built from the **screened** method (:func:`screened`), not from the raw one:
    ``raw_handler`` is raw with respect to *error handling*, which is the one thing Claude's edge
    renders itself, and never with respect to what a result may contain. An edge that took the bare
    method would leak past the screen for its SDK alone — exactly the per-adapter divergence this
    function exists to prevent.
    """
    bound = screened(getattr(instance, tool.method_name), tool_name=tool.name)
    return ToolSpec(
        name=tool.name,
        method_name=tool.method_name,
        description=tool.description,
        parameters=tool.parameters,
        output_schema=tool.output_schema,
        handler=guarded(bound, tool_name=tool.name),
        raw_handler=bound,
    )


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

    Claude and ragbits are the *consumers* (Pydantic AI and OpenAI infer their own from the handler), but this is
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
