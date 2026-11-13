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

One schema path (ADR 0242): a class's methods are declared through :func:`rb2.declare_tool`, the
same derivation an application's own tools take, and the one compatibility gate —
:func:`rb2.core.tool_schema.validate_declarations` — reads the resulting JSON Schema for both.

No SDK, no framework and no extension import lives here — stdlib and Pydantic (through
:mod:`rb2.core.tool_declaration`), plus core's own :mod:`rb2.core.redaction` and the deepest
settings layer (:mod:`rb2.config`) that decides whether its screen is on. That is the point: this
is the code every producer and every adapter share.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import copy
import functools
import inspect
import logging
import re
import weakref
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass, field, fields, replace
from typing import TYPE_CHECKING, Any, TypeVar, get_type_hints

from pydantic import ValidationError

from rb2.config import screening_failure_policy, tool_result_screen_enabled

from .redaction import SCREENING_CHECKS, SCREENING_FAILURES, exceeds_inline_limit, redact_value
from .tool_schema import MAX_TOOL_NAME as _MAX_TOOL_NAME
from .tool_schema import TOOL_NAME_RE as _TOOL_NAME_RE
from .tool_schema import schema_problems, validate_declarations

if TYPE_CHECKING:
    from .tool_declaration import ToolDeclaration

logger = logging.getLogger(__name__)

#: The id of the tool call the running code serves, as the model's stream names it (ADR 0244).
_tool_call_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("ragbits_tool_call_id", default=None)


@contextlib.contextmanager
def tool_call_scope(tool_call_id: str | None) -> Iterator[None]:
    """Run the enclosed tool code as serving the call ``tool_call_id`` (an adapter edge's job).

    A handler gets only the model's arguments; which call it answers is the SDK's to know, and only
    some SDKs tell a tool (Pydantic AI's ``RunContext.tool_call_id``, the OpenAI Agents
    ``ToolContext.tool_call_id``). An edge that knows sets it here, around the handler, so code the
    tool runs — a sub-agent naming the call that delegated to it — can read it with
    :func:`current_tool_call_id`. ``None`` leaves an outer call's id in force.
    """
    if tool_call_id is None:
        yield
        return
    token = _tool_call_id.set(tool_call_id)
    try:
        yield
    finally:
        _tool_call_id.reset(token)


def current_tool_call_id() -> str | None:
    """The id of the tool call this code runs under, when the adapter edge said; else ``None``."""
    return _tool_call_id.get()


_F = TypeVar("_F", bound=Callable[..., Any])

#: Where :func:`annotate_tool` leaves a method's tool annotations for discovery to read.
_ANNOTATIONS_ATTR = "__ragbits_tool_annotations__"


@dataclass(frozen=True)
class ToolAnnotations:
    """How a tool presents itself, and what it claims about its effects (ADR 0241).

    The vocabulary is MCP's ``ToolAnnotations`` (``title``, ``readOnlyHint``, ``destructiveHint``,
    ``idempotentHint``, ``openWorldHint``) plus two fields Ragbits's surfaces need: ``group``, the
    heading a list shows the tool under, and ``scope``, the scope (ADR 0103) its producer gates it
    on. Every field defaults to *not claimed* — ``None``, never ``False`` — so a surface can tell
    "the author said it writes nothing" from "the author said nothing" and pick its own default for
    the second (MCP assumes the worst: destructive, open-world).

    They are **claims, not enforcement**. Nothing in core checks that a ``read_only`` tool writes
    nothing; a surface uses them to present and to ask (the console confirms a ``destructive`` one),
    and an application's own policy decides what a claim is worth.
    """

    #: A human name; a surface falls back to the tool's name.
    title: str | None = None
    #: The heading a surface lists the tool under (discovery defaults it to the qualifier).
    group: str | None = None
    #: The tool does not change its environment.
    read_only: bool | None = None
    #: The tool may destroy or overwrite, or act irreversibly on the world (send, buy, delete).
    destructive: bool | None = None
    #: Calling it again with the same arguments has no further effect.
    idempotent: bool | None = None
    #: The tool reaches an open world — the web, a third party — rather than a closed domain.
    open_world: bool | None = None
    #: The scope its producer gates it on, for a surface to show; holding it is still checked there.
    scope: str | None = None

    def defaulted(self, **defaults: Any) -> ToolAnnotations:
        """These annotations, with each field still unclaimed taken from ``defaults``."""
        unknown = defaults.keys() - {f.name for f in fields(self)}
        if unknown:
            raise TypeError(f"unknown tool annotations: {sorted(unknown)}")
        return replace(self, **{key: value for key, value in defaults.items() if getattr(self, key) is None})


def annotate_tool(  # noqa: PLR0913 — one keyword per annotation
    *,
    title: str | None = None,
    group: str | None = None,
    read_only: bool | None = None,
    destructive: bool | None = None,
    idempotent: bool | None = None,
    open_world: bool | None = None,
    scope: str | None = None,
) -> Callable[[_F], _F]:
    """Give one tool method (or a function handed to ``declare_tool``) its :class:`ToolAnnotations`.

    The function is returned unchanged except for one attribute discovery reads::

        class CalendarTools:
            @rb2.annotate_tool(title="List events", read_only=True)
            async def list_events(self, day: str) -> list[dict]: ...

    :func:`describe_tools` reads it (defaulting ``group`` to the qualifier), and so does
    ``declare_tool`` when it is given no ``annotations=`` of its own.
    """
    annotations = ToolAnnotations(
        title=title,
        group=group,
        read_only=read_only,
        destructive=destructive,
        idempotent=idempotent,
        open_world=open_world,
        scope=scope,
    )

    def mark(func: _F) -> _F:
        setattr(func, _ANNOTATIONS_ATTR, annotations)
        return func

    return mark


def tool_annotations_of(func: Callable[..., Any]) -> ToolAnnotations:
    """The annotations :func:`annotate_tool` left on ``func`` (or a method it wraps), else none claimed."""
    found = getattr(func, _ANNOTATIONS_ATTR, None) or getattr(inspect.unwrap(func), _ANNOTATIONS_ATTR, None)
    return found if isinstance(found, ToolAnnotations) else ToolAnnotations()


class UnsupportedAnnotation(TypeError):
    """A tool method cannot be declared, or its schema is one some adapter cannot serve.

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
    JSON Schema derived from the signature; an adapter that infers schemas natively (OpenAI) ignores
    it, the others (Claude, Pydantic AI since ADR 0243, ragbits) read it.
    """

    # Explicit application definitions may keep an existing unique wire name. Their
    # producer owns collision checks, just as connection producers own qualifiers.
    name: str
    method_name: str
    description: str
    parameters: dict[str, Any]
    output_schema: dict[str, Any] | None = field(default=None, kw_only=True)
    """Successful return schema, when declared; None means unspecified, not JSON null."""
    annotations: ToolAnnotations = field(default_factory=ToolAnnotations, kw_only=True)
    """Presentation and effect claims (ADR 0241), carried unchanged into every bound spec."""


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

    def __post_init__(self) -> None:
        object.__setattr__(self, "handler", screened(self.handler, tool_name=self.name))
        if self.raw_handler is not None:
            object.__setattr__(self, "raw_handler", screened(self.raw_handler, tool_name=self.name))


def describe_tools(cls: type, qualifier: str) -> list[ToolDeclaration]:
    r"""Describe a tool class's tools — name, description, JSON Schema — without an instance.

    Public async methods become tools (``_``-prefixed skipped), each declared with
    :func:`rb2.declare_tool` as ``{qualifier}__{method}`` (ADR 0242) — the one schema derivation
    application tools take too, so a nested model, a union or a ``Field`` constraint means the same
    thing in both. An instance (a credential, a client) is only needed to *bind* a handler, not to
    describe one, which is what lets a producer validate a tool class at boot; at turn time it
    describes again and :func:`bind`\ s the result to the instance it built. Declaring is memoized
    per method, so that per-turn describe costs a walk of the class, not a Pydantic model per tool;
    each call hands out its own copy of every schema.

    Members are read off the **class**, not an instance: ``inspect.getmembers`` calls ``getattr`` on
    everything it walks, so walking an instance *evaluates every property* — a lazy HTTP client would
    be built on every turn, and a property that raises would take down discovery for the whole class.
    On the class, a property is just a ``property`` object and is never called.

    ``*args``/``**kwargs`` stay out of the schema, as they always have; the model never fills them.
    A described tool's ``output_schema`` is unspecified (:data:`rb2.UNSPECIFIED`, so ``None``).
    Each tool carries the :class:`ToolAnnotations` :func:`annotate_tool` put on its method, its
    ``group`` defaulting to ``qualifier`` (ADR 0241); :func:`bind` carries them into the spec.

    Raises :class:`UnsupportedAnnotation` if a method cannot be declared — a parameter without a
    type, a positional-only one, a type Pydantic cannot describe — or if its schema is one some
    adapter cannot serve (:func:`rb2.core.tool_schema.validate_declarations`).
    """
    described: list[ToolDeclaration] = []
    for method_name, func in _tool_methods(cls):
        declaration, problems = _declared_method(cls, func, qualifier=qualifier, method_name=method_name)
        if problems:
            raise UnsupportedAnnotation(f"{cls.__name__}.{method_name}: {'; '.join(problems)}")
        described.append(replace(declaration, parameters=copy.deepcopy(declaration.parameters)))
    return described


def _tool_methods(cls: type) -> list[tuple[str, Callable[..., Any]]]:
    """The class's tools: its public coroutine functions, read off the class (never an instance)."""
    return [
        (name, func)
        for name, func in inspect.getmembers(cls, predicate=inspect.iscoroutinefunction)
        if not name.startswith("_")
    ]


# function -> {(qualifier, method name): (its declaration, its schema problems)}. Keyed weakly on the
# function itself, so a class defined in a test (or a method patched onto one) is described afresh
# and nothing here outlives the class that owns it.
_DECLARED: weakref.WeakKeyDictionary[Callable[..., Any], dict[tuple[str, str], tuple[ToolDeclaration, list[str]]]] = (
    weakref.WeakKeyDictionary()
)


def _declared_method(
    cls: type, func: Callable[..., Any], *, qualifier: str, method_name: str
) -> tuple[ToolDeclaration, list[str]]:
    """One method declared as ``{qualifier}__{method_name}``, with its schema problems (memoized)."""
    key = (qualifier, method_name)
    try:
        cached = _DECLARED.get(func)
    except TypeError:  # not weak-referenceable: declare it every time
        cached = None
    if cached is not None and key in cached:
        return cached[key]

    from .tool_declaration import UNSPECIFIED, declare_tool  # tool_declaration builds on this module

    owner = f"{cls.__name__}.{method_name}"
    try:
        hints = get_type_hints(func, include_extras=True)
    except Exception as exc:  # an unimportable forward ref, a broken module namespace
        raise UnsupportedAnnotation(f"{owner}: could not resolve type hints ({exc})") from exc
    variadic: list[str] = []
    for pname, param in inspect.signature(func).parameters.items():
        if pname == "self":
            continue  # bound away at call time
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            variadic.append(pname)  # no single JSON type; never offered to the model
        elif pname not in hints:
            raise UnsupportedAnnotation(
                f"{owner}: parameter {pname!r} has no type annotation — annotate it so the tool's "
                "schema can be derived (or make the method private with a leading underscore)"
            )
    try:
        # The output is left unspecified: a connection tool's return was never part of its contract.
        # The annotations are the method's own (`annotate_tool`), grouped under the qualifier unless
        # the method names its own group.
        declaration = declare_tool(
            func,
            name=f"{qualifier}__{method_name}",
            hidden_parameters=variadic,
            output_type=UNSPECIFIED,
            annotations=tool_annotations_of(func).defaulted(group=qualifier),
        )
    except Exception as exc:  # a positional-only parameter, a type Pydantic cannot describe
        raise UnsupportedAnnotation(f"{owner}: {exc}") from exc
    # `method_name` is the attribute `bind` reads off the instance, which an aliased function's
    # `__name__` (what declare_tool records) need not be.
    declaration = replace(declaration, method_name=method_name)
    entry = (declaration, schema_problems(declaration.parameters))
    try:
        _DECLARED.setdefault(func, {})[key] = entry
    except TypeError:
        pass
    return entry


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
    * every tool can be **declared** (:func:`rb2.declare_tool`) and its schema passes the gate an
      application's declarations pass too, :func:`rb2.core.tool_schema.validate_declarations` —
      JSON Schema *that every adapter accepts* (ADR 0242).
    """
    errors: list[str] = []
    seen: dict[str, str] = {}  # tool name -> the qualifier that claimed it
    for qualifier, cls in sorted(tool_classes.items()):
        errors.extend(f"{owner} {qualifier!r}: {problem}" for problem in _class_problems(cls))
        _warn_about_skipped(cls)
        methods = _tool_methods(cls)
        if not methods:
            errors.append(
                f"{owner} {qualifier!r}: {cls.__name__} exposes no tools (a tool is a public `async def` method)"
            )
        declared: list[ToolDeclaration] = []
        for method_name, func in methods:
            name = f"{qualifier}__{method_name}"
            if (claimed := seen.get(name)) is not None:
                errors.append(f"tool name {name!r} is claimed by both {claimed!r} and {qualifier!r}")
            seen[name] = qualifier
            if not _TOOL_NAME_RE.match(name):
                errors.append(
                    f"{owner} {qualifier!r}: tool name {name!r} "
                    f"({len(name)} chars) is not a legal tool name — it must match "
                    f"[a-zA-Z0-9_-] and be at most {_MAX_TOOL_NAME} characters. Shorten the "
                    f"{owner} id or the method name."
                )
                continue
            try:
                declared.append(_declared_method(cls, func, qualifier=qualifier, method_name=method_name)[0])
            except UnsupportedAnnotation as exc:
                errors.append(f"{owner} {qualifier!r}: {exc}")
        errors.extend(f"{owner} {qualifier!r}: {problem}" for problem in validate_declarations(declared))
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

    ``functools.wraps`` is not cosmetic: the OpenAI edge infers each tool's schema from this object
    (``function_tool(spec.handler)``), reading its name, docstring, ``inspect.signature`` and type
    hints. Without it that edge would see ``(*args, **kwargs)`` and publish a tool with no arguments.
    (The Pydantic AI edge inferred the same way until ADR 0243; it now renders ``spec.parameters``.)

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

    One exception says more: a declaration's own argument check (ADR 0242). Its errors are about
    the arguments the model just sent, so it is told which ones and why — location and message,
    never the input — and can call again; anything else, raised by the tool itself, stays the type.
    """

    @functools.wraps(handler)
    async def run(*args: Any, **kwargs: Any) -> Any:
        try:
            return await handler(*args, **kwargs)
        except ValidationError as exc:
            if exc.title != f"{tool_name}Input":  # the tool's own validation, not its arguments'
                logger.exception("Tool %s failed", tool_name)
                return f"Tool {tool_name} failed: {type(exc).__name__}"
            logger.info("Tool %s was called with invalid arguments", tool_name)
            return f"Tool {tool_name} was called with invalid arguments: {_argument_errors(exc)}"
        except Exception as exc:
            logger.exception("Tool %s failed", tool_name)
            return f"Tool {tool_name} failed: {type(exc).__name__}"

    return run


def _argument_errors(exc: ValidationError) -> str:
    """A declaration's argument errors as one line, without the rejected input."""
    errors = exc.errors(include_url=False, include_input=False, include_context=False)
    return "; ".join(f"{'.'.join(map(str, error['loc'])) or 'arguments'}: {error['msg']}" for error in errors)


def screened(handler: Callable[..., Awaitable[Any]], *, tool_name: str) -> Callable[..., Awaitable[Any]]:
    """Screen a bound tool's result for known credential patterns before it reaches the model (ADR 0057).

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
    *before* either handler form is built. :class:`ToolSpec` screens a handler handed to it
    directly, so a spec built outside ``bind`` is covered too; an SDK-native tool path the screen
    cannot see is refused under the strict policy (:func:`require_screenable_path`) and runs
    unscreened only with an explicit ``fail_open`` (ADR 0278).

    Detector failures use the configured policy, strict by default. The handler has already
    run and is never retried by this wrapper. Failure logs contain neither result nor exception.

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

    if getattr(handler, "__ragbits_screened__", False):
        return handler

    @functools.wraps(handler)
    async def run(*args: Any, **kwargs: Any) -> Any:
        mode = screening_failure_policy()
        SCREENING_CHECKS.inc(policy=mode, boundary="tool")
        result = await handler(*args, **kwargs)
        if not tool_result_screen_enabled():
            return result
        try:
            screened_result, found = (
                await asyncio.to_thread(redact_value, result) if exceeds_inline_limit(result) else redact_value(result)
            )
        except Exception:
            mode = screening_failure_policy()
            SCREENING_FAILURES.inc(policy=mode, boundary="tool")
            logger.error("Credential screening failed; policy=%s", mode)
            return result if mode == "fail_open" else "Tool result unavailable: credential screening failed."
        if found:
            logger.warning("Withheld %s from tool %s's result before the model saw it", ", ".join(found), tool_name)
        return screened_result

    run.__ragbits_screened__ = True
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

    A tool :func:`describe_tools` declared binds through its declaration
    (:meth:`rb2.ToolDeclaration.bind`), so the model's arguments are validated and converted to
    the method's types — a nested model arrives as that model — before the method runs. A
    descriptor built by hand binds the method as it is.
    """
    from .tool_declaration import ToolDeclaration  # tool_declaration builds on this module

    method = getattr(instance, tool.method_name)
    if isinstance(tool, ToolDeclaration):
        return tool.bind(method)
    bound = screened(method, tool_name=tool.name)
    return ToolSpec(
        name=tool.name,
        method_name=tool.method_name,
        description=tool.description,
        parameters=tool.parameters,
        output_schema=tool.output_schema,
        annotations=tool.annotations,
        handler=guarded(bound, tool_name=tool.name),
        raw_handler=bound,
    )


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


def require_screenable_path(*, opaque: bool) -> None:
    """Refuse SDK execution paths whose results cannot pass the shared screen."""
    if opaque and screening_failure_policy() == "fail_closed":
        raise ValueError(
            "This native SDK tool path cannot be credential-screened. Use Ragbits ToolSpecs "
            "or explicitly configure RAGBITS_SCREENING_FAILURE_POLICY=fail_open."
        )
