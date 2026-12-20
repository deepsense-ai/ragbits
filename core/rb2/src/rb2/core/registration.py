"""App-owned agent registration and adapter-package glue.

This is how an application hands its own agent to the serving layer:

    import rb2
    from pydantic_ai import Agent
    from rb2.adapters.pydantic import stream_run

    app = rb2.create_app()
    my_agent = Agent("test")

    @app.agent
    def flight_search(user_input, agent_history):
        return stream_run(my_agent.run_stream_events(user_input, message_history=agent_history))

    app.run()

The registered function yields **framework-native** events (for Pydantic AI: what
``Agent.run_stream_events`` yields, terminated by ``AgentRunResultEvent``). Everything
framework-specific — translating those events to AG-UI, deserializing the stored agent memory into
``agent_history``, capturing the new memory and usage after the run — lives in a separate adapter
package (``rb2-adapters-pydantic`` etc.), resolved here by the registration's ``framework``.
Core never imports an SDK. Adapters supply these keywords and a handler declares the ones it uses:

    user_input     str                       newest user message text from the run input
    agui_history   list[ag_ui Message]       the frontend's replayed AG-UI conversation, verbatim
    agent_history  framework-native memory   e.g. Pydantic AI ``list[ModelMessage]`` ([] on turn one)
    user_context   UserContext               tenant/conversation/run ids, the channel, raw forwardedProps
    settings       dict                      saved settings with per-turn overrides, {} if none
                   or a pydantic model        when the handler annotates ``settings: Model`` (opt-in)

An agent may serve one channel differently from the rest: a second registration under
the same name with ``channel=`` adds a handler that serves only the turns that channel admits, and
the agent's first registration serves every other channel::

    app.agent(name="travel", handler=travel)
    app.agent(name="travel", channel="slack", handler=travel_in_slack)
"""

from __future__ import annotations

import importlib.metadata
import inspect
import logging
import re
import types
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable, Collection, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from functools import cache, update_wrapper
from typing import Any, Generic, Protocol, TypeVar, Union, get_args, get_origin

from ag_ui.core import (
    AudioInputContent,
    BaseEvent,
    DocumentInputContent,
    ImageInputContent,
    RunAgentInput,
    VideoInputContent,
)
from pydantic import BaseModel, RootModel, ValidationError

from .adapter import AgentAdapter, TurnContext, attachment_kinds_of, memory_policy_of, normalize_attachment_kinds
from .artifacts import attachment_parts
from .discovery import unique_entry_points
from .events import is_resume, last_user_message
from .extension import ExtensionRoster, RestPlacement, resolve_roster, validate_extension_id
from .scopes import scopes_of

logger = logging.getLogger("serve")


class AgentFunction(Protocol):
    """The adapter side of the contract. Registration handles shorter application signatures."""

    def __call__(
        self,
        *,
        user_input: str,
        agui_history: list[Any],
        agent_history: Any,
        user_context: UserContext,
        settings: dict[str, Any],
    ) -> AsyncIterator[Any]: ...


#: Where NativeAgent.bind leaves its runner's ``attachment_kinds`` on the handler it returns, for
#: :attr:`FunctionAdapter.attachment_kinds` to read. Private: an application's own function
#: declares nothing and keeps accepting every kind.
_ATTACHMENT_KINDS_ATTR = "_attachment_kinds"

_AGENT_ARGUMENTS = tuple(key for key in inspect.signature(AgentFunction.__call__).parameters if key != "self")
#: The turn inputs an ``add_agent`` factory may declare by keyword. Both come from the admitted turn.
_FACTORY_ARGUMENTS = ("user_context", "settings")
_Handler = Callable[..., AsyncIterator[Any]]


def _declared_inputs(signature: inspect.Signature, names: tuple[str, ...]) -> tuple[str, ...]:
    """The ``names`` that the callable takes by keyword, all of them with ``**kwargs``, in ``names`` order.

    Raises ``TypeError`` or ``ValueError`` when the callable cannot be called with exactly those keywords.
    """
    params = signature.parameters
    accepts_all = any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values())
    inputs = tuple(key for key in names if accepts_all or key in params)
    signature.bind(**dict.fromkeys(inputs))
    return inputs


class _SelectedInputs:
    """Expose the adapter contract while keeping the original handler available to inspection.

    ``settings_model`` is the pydantic model a handler annotated ``settings`` with, if any: the
    adapter still passes the published dict, and this wrapper hands the handler a validated model.
    """

    def __init__(
        self,
        handler: _Handler,
        inputs: tuple[str, ...],
        settings_model: type[BaseModel] | None = None,
        name: str = "",
    ) -> None:
        update_wrapper(self, handler, updated=())
        self.handler = handler
        self.inputs = inputs
        # A native agent's runner declaration rides the handler (NativeAgent.bind); keep it visible.
        self._attachment_kinds = getattr(handler, _ATTACHMENT_KINDS_ATTR, None)
        self.settings_model = settings_model
        self.name = name

    def __call__(self, **kwargs: Any) -> AsyncIterator[Any]:
        selected = {key: kwargs[key] for key in self.inputs}
        if self.settings_model is not None and "settings" in selected:
            selected["settings"] = typed_settings(self.settings_model, selected["settings"], agent=self.name)
        return self.handler(**selected)


def _settings_model(handler: _Handler, param: inspect.Parameter | None, name: str = "") -> type[BaseModel] | None:
    """The pydantic model class ``settings`` is annotated with, or ``None`` for the dict contract.

    Only a concrete ``BaseModel`` subclass opts in, alone or as ``Model | None``. A string
    annotation (``from __future__ import annotations``) is evaluated alone, in the handler's module
    and closure, so another parameter annotated with a ``TYPE_CHECKING``-only import cannot break
    registration. An annotation that does not resolve keeps the dict, as it did before typed
    settings existed, and says so in a warning: otherwise a model defined inside a function would
    silently reach the handler as a dict.
    """
    if param is None:
        return None
    annotation = param.annotation
    if isinstance(annotation, str):
        target = inspect.unwrap(handler)
        if not hasattr(target, "__globals__"):
            target = getattr(type(target), "__call__", target)
        namespace = {**getattr(target, "__globals__", {}), **_closure_names(target)}
        try:
            annotation = eval(annotation, namespace)  # noqa: S307 — the app's own annotation, as get_type_hints does
        except Exception:  # noqa: BLE001 — an unresolvable annotation keeps the dict contract
            where = f"agent {name!r}: " if name else ""
            logger.warning(
                "%ssettings annotation %r does not resolve where the handler is defined, so the handler "
                "receives the settings dict. Define the model at module level to receive it validated.",
                where,
                param.annotation,
            )
            return None
    if get_origin(annotation) in (Union, types.UnionType):
        members = [arg for arg in get_args(annotation) if arg is not type(None)]
        annotation = members[0] if len(members) == 1 else None
    if (
        isinstance(annotation, type)
        and issubclass(annotation, BaseModel)
        and annotation is not BaseModel
        and not issubclass(annotation, RootModel)
    ):
        return annotation
    return None


def _closure_names(function: Any) -> dict[str, Any]:
    """The variables ``function`` closes over, for resolving its string annotations."""
    try:
        return dict(inspect.getclosurevars(function).nonlocals)
    except (TypeError, ValueError):
        return {}


_ModelT = TypeVar("_ModelT", bound=BaseModel)


def typed_settings(model: type[_ModelT], values: Any, *, agent: str = "") -> _ModelT:
    """This turn's settings dict validated as ``model``, dropping only the fields it refuses.

    The values reaching a handler were already checked field by field against the declared form,
    but a model can be stricter than its JSON Schema (a validator, a pattern, ``extra="forbid"``),
    and without the settings extension they are the client's raw values. Refusing the whole turn
    over one stale or unexpected value would be the all-or-nothing behavior the extension avoids, so
    each refused field is dropped and its model default applies. A field that is required and
    still missing cannot be filled, and raises ``ValueError`` naming the agent.
    """
    if isinstance(values, model):
        return values
    data = dict(values) if isinstance(values, Mapping) else {}
    while True:
        try:
            return model.model_validate(data)
        except ValidationError as exc:
            refused = {err["loc"][0] for err in exc.errors() if err["loc"] and err["loc"][0] in data}
            if not refused:
                where = f"agent {agent!r}: " if agent else ""
                raise ValueError(
                    f"{where}settings cannot be read as {model.__name__}; give every field a default "
                    f"so a person who saved nothing still has settings. {exc}"
                ) from exc
            data = {key: value for key, value in data.items() if key not in refused}


def _agent_function(handler: _Handler, name: str) -> AgentFunction:
    """Check the signature once and keep the five-keyword call stable for every adapter."""
    if isinstance(handler, _SelectedInputs):
        return handler
    try:
        signature = inspect.signature(handler)
        inputs = _declared_inputs(signature, _AGENT_ARGUMENTS)
    except (TypeError, ValueError) as exc:
        raise TypeError(
            f"agent {name!r}: {exc}. Declare the inputs you use by keyword: {', '.join(_AGENT_ARGUMENTS)}"
        ) from exc

    for target in (handler, getattr(handler, "__call__", None)):
        if inspect.iscoroutinefunction(target) or inspect.isgeneratorfunction(target):
            raise TypeError(f"agent {name!r} must return an async iterator. Yield events inside async def")
    settings_model = _settings_model(handler, signature.parameters.get("settings"), name)
    if inputs == _AGENT_ARGUMENTS and settings_model is None:
        return handler
    return _SelectedInputs(handler, inputs, settings_model, name)


@dataclass
class UserContext:
    """Who and where a run is for — the request-scoped identity handed to agent functions.

    ``user_id``/``email``/``groups``/``roles`` come from the authenticated ``Principal``
    — never from client-supplied ``forwardedProps``, which stays available for genuinely app-level
    settings.

    ``groups`` and ``roles`` differ in who gets to write them, and an agent deciding anything should
    read ``roles``: ``groups`` carries the identity provider's names, which whoever
    administers that IdP chooses, while ``roles`` carries only what this project's own administrator
    assigned in the access panel. Roles also still appear *within* ``groups``, unchanged, because
    that is where they have always arrived.

    What extensions hand the model this turn — tool specs and context blocks, the ``before``-phase
    annotation labels among them — is not here: it is ``rb2.current_capabilities()``,
    the same set every adapter reads off ``TurnContext.capabilities``.
    """

    tenant_id: str
    conversation_id: str
    run_id: str | None = None
    user_id: str | None = None
    email: str | None = None
    groups: list[str] = field(default_factory=list)
    #: Administrator-assigned, project-local — the half of the identity a gate may trust.
    roles: list[str] = field(default_factory=list)
    #: What those roles and this user's own grants actually let them reach, as the permissions
    #: extension resolved it for this turn. A gate reads this: ``roles`` is the
    #: operator's vocabulary and says nothing on its own, while a scope is the name of a gate in
    #: code. Empty when nothing published any — an agent without the extension in its roster, and
    #: the reason a gate reading it withholds rather than allows.
    scopes: list[str] = field(default_factory=list)
    forwarded_props: dict[str, Any] = field(default_factory=dict)
    #: Which channel admitted this turn — the channel's extension id, ``"web"`` for a turn over
    #: ``/agui`` (``TurnContext.channel_id``). ``None`` only on a context built by hand.
    channel_id: str | None = None
    #: ``"person"``, or ``"service_account"`` when the turn runs as a location's service account:
    #: ``user_id`` is then that account, everyone there reads the reply, and ``speaker`` says who wrote.
    principal_kind: str = "person"
    #: Who spoke this turn when that is not ``user_id`` — ``{provider, subject, name?}``.
    #: For addressing the person; never grounds for an access decision.
    speaker: dict[str, str] | None = None

    #: Launcher console access, resolved for the current project and request.
    console_permissions: list[str] = field(default_factory=list)
    console_denies: list[str] = field(default_factory=list)
    console_role: str | None = None

    #: Files on the new user message, in order. Resumes never duplicate a prior upload.
    attachments: tuple[ImageInputContent | AudioInputContent | VideoInputContent | DocumentInputContent, ...] = field(
        default=(), repr=False
    )

    def has_console_permission(self, permission: str) -> bool:
        from .console_permissions import permits

        return permits(self.console_permissions, self.console_denies, permission)


_AgentT = TypeVar("_AgentT")


@dataclass(frozen=True)
class AgentRunner(Generic[_AgentT]):
    """An adapter package's optional ``agent_runner`` for ``app.add_agent``.

    ``run`` receives the SDK object, new text, decoded SDK history and caller context.
    It returns the same native stream as an agent function. Require a factory for
    SDKs that keep mutable conversation state on the agent itself.

    ``attachment_kinds`` names the attachment kinds ``run`` hands the SDK (see
    ``AgentAdapter``). It applies to agents registered with ``app.add_agent`` only: a function
    registered with ``app.agent`` reads ``user_context.attachments`` itself and keeps accepting
    every kind. ``None``, the default, declares nothing.

    ``agent_type`` also lets ``add_agent`` infer the framework of a shared object registered
    without ``framework=``: see :func:`infer_framework`.
    """

    agent_type: type[_AgentT]
    run: Callable[[_AgentT, str, Any, UserContext], AsyncIterator[Any]]
    factory_required: bool = False
    validate: Callable[[_AgentT], None] | None = None
    attachment_kinds: Collection[str] | None = None

    def __post_init__(self) -> None:
        kinds = normalize_attachment_kinds(self.attachment_kinds, owner=f"AgentRunner({self.agent_type.__name__})")
        object.__setattr__(self, "attachment_kinds", kinds)


@dataclass(frozen=True)
class NativeAgent:
    """An app's choice of a shared SDK object or a new one per turn.

    A factory declares by keyword the turn inputs it uses, ``user_context`` and ``settings``, or
    none. A factory accepting ``**kwargs`` receives both.
    """

    agent: object | None
    factory: Callable[..., object] | None

    def bind(self, name: str, framework: str) -> _Handler:
        if (self.agent is None) == (self.factory is None):
            raise TypeError(f"agent {name!r}: pass exactly one of agent or factory=")
        try:
            runner = getattr(adapter_module(framework), "agent_runner", None)
        except ImportError as exc:
            raise ImportError(f"agent {name!r}: {exc}") from exc
        if runner is None:
            raise ValueError(
                f"agent {name!r}: {framework!r} does not support add_agent(). "
                "Use app.add_adapter() or an agent function supported by that SDK."
            )
        if not isinstance(runner, AgentRunner):
            raise TypeError(f"agent {name!r}: {framework!r} must export an AgentRunner as agent_runner")

        def checked(value: object) -> Any:
            if not isinstance(value, runner.agent_type):
                if inspect.iscoroutine(value):
                    value.close()
                supplied = "factory returned" if self.factory is not None else "got"
                expected = runner.agent_type
                raise TypeError(
                    f"agent {name!r} ({framework}) expects {expected.__module__}.{expected.__name__}, "
                    f"{supplied} {type(value).__module__}.{type(value).__name__}. Check framework= and factory=."
                )
            if runner.validate is not None:
                try:
                    runner.validate(value)
                except TypeError as exc:
                    raise TypeError(f"agent {name!r} ({framework}): {exc}") from exc
                except ValueError as exc:
                    raise ValueError(f"agent {name!r} ({framework}): {exc}") from exc
            return value

        factory = self.factory
        if factory is None:
            if runner.factory_required:
                raise TypeError(f"agent {name!r}: {framework!r} needs a fresh agent per turn. Pass factory=...")
            checked(self.agent)
            inputs: tuple[str, ...] = ()
        else:
            inputs = _factory_inputs(factory, name)

        def handle_turn(
            user_input: str, agent_history: Any, user_context: UserContext, settings: dict[str, Any]
        ) -> AsyncIterator[Any]:
            if factory is None:
                agent = self.agent
            else:
                # Called afresh every turn with that turn's inputs; nothing is cached across turns.
                available = {"user_context": user_context, "settings": settings}
                agent = checked(factory(**{key: available[key] for key in inputs}))
            return runner.run(agent, user_input, agent_history, user_context)

        setattr(handle_turn, _ATTACHMENT_KINDS_ATTR, runner.attachment_kinds)
        return handle_turn


def infer_framework(agent: object, name: str) -> str | None:
    """The one installed framework whose ``agent_runner`` accepts ``agent``, or ``None``.

    Only adapters whose distribution is, or directly requires, a distribution that provides a
    module in ``type(agent)``'s MRO are loaded, so registering a Pydantic AI agent does not load
    the OpenAI or Claude adapter. The runner's ``agent_type`` then decides. An adapter that cannot be
    loaded here cannot serve the agent either, and is skipped. ``None`` leaves the caller's
    default in place, so an object no runner accepts fails exactly as it did before inference.

    Raises:
        ValueError: More than one framework accepts ``agent``. The choice also names the
            conversations' memory format, so it is never guessed.
    """
    matches = []
    for framework in _frameworks_for_type(type(agent)):
        try:
            runner = getattr(adapter_module(framework), "agent_runner", None)
        except Exception:  # an adapter whose SDK is broken here cannot be the one wanted
            continue
        if isinstance(runner, AgentRunner) and isinstance(agent, runner.agent_type):
            matches.append(framework)
    if len(matches) > 1:
        raise ValueError(
            f"agent {name!r}: a {type(agent).__module__}.{type(agent).__name__} is accepted by more than one "
            f"framework ({', '.join(matches)}). Pass framework= to choose one."
        )
    return matches[0] if matches else None


@cache
def _distribution_roots(name: str) -> frozenset[str]:
    """Read only adapter dependencies, including wheels without top_level.txt on Python 3.10."""
    try:
        dist = importlib.metadata.distribution(name)
    except importlib.metadata.PackageNotFoundError:
        return frozenset()  # an optional dependency
    declared = dist.read_text("top_level.txt")
    if declared:
        return frozenset(declared.split())
    return frozenset(path.parts[0].removesuffix(".py") for path in dist.files or () if path.parts)


def _frameworks_for_type(cls: type) -> list[str]:
    """Framework ids whose adapter distribution metadata relates to the SDK that defines ``cls``.

    Reads distribution metadata only. An entry point without distribution metadata stays a
    candidate, so the runner type still decides for it.
    """
    roots = {(getattr(klass, "__module__", None) or "").partition(".")[0] for klass in inspect.getmro(cls)}
    roots.difference_update({"", "builtins"})
    if not roots:
        return []
    frameworks = set()
    for entry_point in importlib.metadata.entry_points(group=ADAPTER_GROUP):
        dist = getattr(entry_point, "dist", None)
        if dist is None:
            frameworks.add(entry_point.name)
            continue
        related = {dist.name}
        for requirement in dist.requires or ():
            match = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", requirement)
            if match:
                related.add(match.group())
        if any(roots & _distribution_roots(name) for name in related):
            frameworks.add(entry_point.name)
    return sorted(frameworks)


def _factory_inputs(factory: Callable[..., object], name: str) -> tuple[str, ...]:
    """Check the call shape and return the turn inputs it declares, without constructing an agent."""
    for fn in (factory, getattr(factory, "__call__", None)):
        if inspect.iscoroutinefunction(fn) or inspect.isasyncgenfunction(fn) or inspect.isgeneratorfunction(fn):
            raise TypeError(f"agent {name!r}: factory must return an SDK object synchronously")
    try:
        return _declared_inputs(inspect.signature(factory), _FACTORY_ARGUMENTS)
    except (TypeError, ValueError) as exc:
        raise TypeError(
            f"agent {name!r}: factory must be callable without arguments or with the keywords it declares "
            f"from {', '.join(_FACTORY_ARGUMENTS)}: {exc}"
        ) from exc


@dataclass(frozen=True)
class AgentRegistration:
    """One agent of an app: the function, which adapter package can serve it, and the agent's
    extension roster — which installed extensions are in *this* agent's agent space and
    in what order. An undeclared roster is every installed extension, alphabetically.

    ``channel_handlers`` are the functions that serve one channel's turns instead of ``fn``, keyed
    by channel id; ``fn`` serves every channel without one."""

    name: str
    framework: str
    fn: AgentFunction
    roster: ExtensionRoster = field(default_factory=ExtensionRoster)
    channel_handlers: Mapping[str, AgentFunction] = field(default_factory=dict)

    def for_channel(self, channel_id: str) -> AgentRegistration:
        """This agent as served on ``channel_id`` alone: that channel's handler as ``fn``."""
        return replace(self, fn=self.channel_handlers[channel_id], channel_handlers={})


@dataclass(frozen=True)
class AdapterRegistration:
    """A ready-made adapter registered under its persistent agent name (adapter.sdk)."""

    name: str
    adapter: AgentAdapter
    roster: ExtensionRoster = field(default_factory=ExtensionRoster)
    by_channel: Mapping[str, AgentAdapter] = field(default_factory=dict)

    @property
    def framework(self) -> str | None:
        """SDK id when the adapter declares it independently of the serving name."""
        return getattr(self.adapter, "framework", None)


Registration = AgentRegistration | AdapterRegistration


def validate_reserved_names(names: Iterable[str], reserved_sdks: Iterable[str]) -> None:
    """Reject read-only conversation types even when inspection has only agent declarations."""
    reserved = sorted(set(names).intersection(reserved_sdks))
    if reserved:
        raise ValueError(
            f"agent name {', '.join(map(repr, reserved))} is reserved by an installed extension for "
            "conversations no agent may continue"
        )


def _validate_name(name: str, *, parameter: str = "agent name") -> None:
    if not isinstance(name, str):
        raise TypeError(f"{parameter} must be a string, got {type(name).__name__}")
    if not name.strip():
        raise ValueError(f"{parameter} must be nonempty")


def adapter_name(adapter: AgentAdapter) -> str:
    """Read the persistent name for both explicit maps and fluent registration."""
    try:
        name = adapter.sdk
    except AttributeError as exc:
        raise TypeError("expected an adapter with an adapter.sdk name") from exc
    _validate_name(name, parameter="adapter.sdk")
    return name


def validate_adapter(adapter: AgentAdapter) -> str:
    """Check the structural ``AgentAdapter`` shape before serving it, and return its name.

    Only ``sdk`` and a callable ``stream`` are required, so third-party classes that do not inherit
    from any ragbits base still pass. Nothing is called: the stream is checked, not started.
    """
    name = adapter_name(adapter)
    stream = getattr(adapter, "stream", None)
    if not callable(stream):
        found = "no stream" if stream is None else f"stream of type {type(stream).__name__}"
        raise TypeError(f"adapter {name!r} must define a callable stream(ctx), found {found}")
    if isinstance(adapter, type) and inspect.isfunction(stream):
        raise TypeError(f"adapter {name!r} is the class {adapter.__qualname__}; pass an instance")
    return name


def validate_adapter_names(adapters: Mapping[str, AgentAdapter]) -> None:
    """Both first contact and continuation must resolve to the same adapter, which must be servable."""
    for name, adapter in adapters.items():
        _validate_name(name)
        sdk = validate_adapter(adapter)
        if name != sdk:
            raise ValueError(f"agent name {name!r} must match adapter.sdk {sdk!r}")
        attachment_kinds_of(adapter)  # a malformed declaration fails here, not on the first upload


#: Entry-point group an adapter distribution declares itself under. The entry-point *name* is the
#: framework id (``pydantic_ai``, ``claude_agent``, ``openai_agents``, ...); the value is a module
#: exporting ``build_adapter`` (and optionally ``agent_runner`` or ``build_connection_tools``). Installing the
#: distribution is what makes the framework servable — core carries no framework list.
ADAPTER_GROUP = "rb2.adapters"


def register_agent(  # noqa: PLR0913 — the decorator's keywords, passed through from app.agent
    registry: dict[str, Registration],
    fn: _Handler | NativeAgent | None = None,
    *,
    name: str | None = None,
    framework: str | None = None,
    extensions: Sequence[str] | None = None,
    rest: RestPlacement | None = None,
    channel: str | None = None,
    roster: ExtensionRoster | None = None,
) -> Any:
    """The shared decorator implementation; the caller owns the registry.

    ``framework`` unset is ``"pydantic_ai"`` for an agent's first registration, except that a
    shared SDK object exactly one installed ``agent_runner`` accepts selects that framework
    (:func:`infer_framework`). A factory is never called to find out, and a function always takes
    the default. A ``channel`` registration adds a handler to an agent registered before it: it
    takes the agent's framework and roster, so it refuses a different ``framework`` and any roster
    of its own."""
    agent_roster = resolve_roster(roster, extensions, rest)

    def register(func: _Handler | NativeAgent) -> _Handler | NativeAgent:
        agent_name = getattr(func, "__name__", type(func).__name__) if name is None else name
        if isinstance(func, NativeAgent) and name is None:
            raise TypeError("add_agent() requires an agent name")
        _validate_name(agent_name)
        if framework is not None:
            _validate_name(framework, parameter="framework")
        if channel is not None:
            validate_extension_id(channel, parameter="channel")

        def handler(framework_id: str) -> AgentFunction:
            fn = func.bind(agent_name, framework_id) if isinstance(func, NativeAgent) else func
            return _agent_function(fn, agent_name)

        if channel is not None:
            if rest is not None:
                raise ValueError("a channel handler takes the agent's extensions; declare rest= on the agent")
            if roster is not None:
                raise ValueError("a channel handler takes the agent's roster; declare roster= on the agent")
            registry[agent_name] = _with_channel_handler(
                registry.get(agent_name), agent_name, channel, handler, framework=framework, roster=extensions
            )
            return func
        if agent_name in registry:
            raise ValueError(f"agent {agent_name!r} is already registered")
        framework_id = framework
        if framework_id is None and isinstance(func, NativeAgent) and func.factory is None and func.agent is not None:
            framework_id = infer_framework(func.agent, agent_name)
        if framework_id is None:
            framework_id = "pydantic_ai"
        registry[agent_name] = AgentRegistration(
            name=agent_name,
            framework=framework_id,
            fn=handler(framework_id),
            roster=agent_roster,
        )
        return func

    return register(fn) if fn is not None else register


def _with_channel_handler(  # noqa: PLR0913
    registration: Registration | None,
    name: str,
    channel: str,
    handler: Callable[[str], AgentFunction],
    *,
    framework: str | None,
    roster: Sequence[str] | None,
) -> AgentRegistration:
    """Bind the channel's handler to the default registration's framework and roster."""
    if registration is None:
        raise ValueError(
            f"agent {name!r} has no handler to add a {channel!r} one to — "
            f"register it first with app.add_agent(..., name={name!r}) or @app.agent(name={name!r})"
        )
    if isinstance(registration, AdapterRegistration):
        raise ValueError(f"agent {name!r} uses a class adapter; use add_adapter(..., channel=...)")
    if framework is not None and framework != registration.framework:
        raise ValueError(
            f"agent {name!r} is served by framework {registration.framework!r}; "
            f"its {channel!r} handler cannot use {framework!r}"
        )
    if roster is not None:
        raise ValueError(f"agent {name!r}: a channel handler takes the agent's extensions; declare them on the agent")
    if channel in registration.channel_handlers:
        raise ValueError(f"agent {name!r} already has a {channel!r} handler")
    return replace(
        registration, channel_handlers={**registration.channel_handlers, channel: handler(registration.framework)}
    )


def installed_frameworks() -> list[str]:
    """Every framework id an installed distribution declares — what :func:`adapter_module` can serve.

    Reads distribution *metadata* only and imports no adapter, so it is safe to call from a server
    that deliberately keeps SDKs out of its import graph — including on the failure path below.
    """
    return sorted({ep.name for ep in importlib.metadata.entry_points(group=ADAPTER_GROUP)})


def validate_declared_frameworks(registry: Mapping[str, Registration]) -> None:
    """Check that every function agent's framework resolves to one adapter distribution.

    Reads entry-point metadata only: no adapter module is imported and no SDK agent or factory is
    built, so inspection reports a misspelled or missing framework with the same message a build
    would, without the build's side effects. Ready-made adapters need no framework entry point.
    """
    for name, registration in registry.items():
        if isinstance(registration, AgentRegistration):
            try:
                _framework_entry_point(registration.framework)
            except ImportError as exc:
                raise ImportError(f"agent {name!r}: {exc}") from exc


def _framework_entry_point(framework: str) -> importlib.metadata.EntryPoint:
    """The one entry point declaring ``framework``, without loading it."""
    try:
        matches = unique_entry_points(ADAPTER_GROUP, name=framework)
    except ValueError as exc:
        raise ImportError(f"framework {framework!r} is declared by more than one adapter distribution: {exc}") from exc
    if matches:
        return matches[0]
    installed = ", ".join(installed_frameworks())
    raise ImportError(
        f"no adapter for framework {framework!r}: install a distribution that declares the "
        f'[project.entry-points."{ADAPTER_GROUP}"] {framework} entry point '
        f"(e.g. rb2-adapters-{framework.split('_')[0]}); installed: {installed or 'none'}"
    )


def rosters_for(registry: dict[str, Registration]) -> dict[str, ExtensionRoster]:
    """``{agent name: roster}`` — what the runtime resolves each agent's agent space from."""
    return {name: registration.roster for name, registration in registry.items()}


def adapter_module(framework: str) -> Any:
    """Resolve a framework id to its adapter module via the ``rb2.adapters`` entry-point group.

    Declaring that entry point is the *only* way to make a framework servable: core carries no
    framework list and no import path to guess from. There used to be a second way — importing
    ``rb2.adapters.<framework>`` as a namespace package, from before the entry-point contract —
    but nothing has ever shipped that shape, and all it did was report "No module named
    'rb2.adapters'" as the cause of a framework id that was simply misspelled.

    The failure names what *is* installed, because the id is usually a typo rather than a missing
    distribution, and the caller cannot see the entry-point table from where they registered.

    Two distributions declaring the *same* id is refused rather than resolved. Entry-point order
    follows metadata scan order, so taking the first would take an arbitrary one, and the symptom —
    the wrong adapter serving an agent — surfaces nowhere near the cause. Duplicates naming the same
    target are not a conflict: one distribution discovered twice (an editable install shadowing a
    regular one) is a messy venv, not an ambiguous one.
    """
    return _framework_entry_point(framework).load()


def build_adapters_for(registry: dict[str, Registration]) -> dict[str, AgentAdapter]:
    """Resolve each registration through its framework's adapter package — one adapter per
    handler, behind a :class:`ChannelRoutedAdapter` when the agent has channel handlers."""
    adapters: dict[str, AgentAdapter] = {}
    for name, registration in registry.items():
        if isinstance(registration, AdapterRegistration):
            adapters[name] = (
                ChannelRoutedAdapter(registration.adapter, dict(registration.by_channel))
                if registration.by_channel
                else registration.adapter
            )
            continue
        try:
            module = adapter_module(registration.framework)
        except ImportError as exc:
            raise ImportError(f"agent {name!r}: {exc}") from exc
        adapter = module.build_adapter(registration)
        if registration.channel_handlers:
            adapter = ChannelRoutedAdapter(
                default=adapter,
                by_channel={
                    channel: module.build_adapter(registration.for_channel(channel))
                    for channel in registration.channel_handlers
                },
            )
        adapters[name] = adapter
    validate_adapter_names(adapters)
    return adapters


def validate_channel_adapter(default: AgentAdapter, channel: str, adapter: AgentAdapter) -> None:
    """Check shared conversation routing both at declaration and after SDK construction."""
    validate_extension_id(channel, parameter="channel")
    validate_adapter_names({default.sdk: adapter})
    if getattr(default, "framework", None) != getattr(adapter, "framework", None):
        raise ValueError(f"channel {channel!r} must share the default adapter's framework")
    if memory_policy_of(adapter) != memory_policy_of(default):
        raise ValueError(f"channel {channel!r} must share the default adapter's memory policy")


class ChannelRoutedAdapter:
    """One agent's adapters, picked per turn by the channel that admitted it.

    Every adapter is built by the agent's one framework, so they share the ``sdk`` a conversation
    pins to and the memory policy its stored memory was written under — a conversation that moves
    between channels keeps its memory, and only the function serving each turn changes."""

    def __init__(self, default: AgentAdapter, by_channel: Mapping[str, AgentAdapter]) -> None:
        attachment_kinds_of(default)  # each channel's own adapter is checked below
        for channel, adapter in by_channel.items():
            validate_channel_adapter(default, channel, adapter)
        self.default = default
        self.by_channel = dict(by_channel)
        self.sdk = default.sdk
        self.framework = getattr(default, "framework", None)
        self.memory_policy = memory_policy_of(default)
        self.single_use_resumes = getattr(default, "single_use_resumes", False)

    def adapter_for(self, channel_id: str | None) -> AgentAdapter:
        """The adapter serving ``channel_id``'s turns: its own, else the agent's default.

        Read per turn for the adapter-level declarations that may differ by channel, such as
        ``attachment_kinds``: a channel's own handler can accept what the default one cannot."""
        return self.by_channel.get(channel_id, self.default) if channel_id is not None else self.default

    def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]:
        return self.adapter_for(ctx.channel_id).stream(ctx)


# --- helpers for adapter packages: derive the function's arguments from a turn -------------------


def user_context_from(ctx: TurnContext) -> UserContext:
    run_input = ctx.run_input
    forwarded = run_input.forwarded_props if isinstance(run_input.forwarded_props, dict) else {}
    principal = ctx.principal
    return UserContext(
        tenant_id=ctx.tenant_id,
        conversation_id=ctx.conversation_id,
        run_id=run_input.run_id,
        channel_id=ctx.channel_id,
        user_id=principal.user_id if principal else None,
        email=principal.email if principal else None,
        groups=list(principal.groups) if principal else [],
        roles=list(principal.roles) if principal else [],
        console_permissions=list(principal.console_permissions) if principal else [],
        console_denies=list(principal.console_denies) if principal else [],
        console_role=principal.console_role if principal else None,
        # Off the turn's own slot rather than the principal: a scope is resolved per turn by the
        # extension that owns the catalog, and core only carries the answer to whoever gates on it.
        scopes=sorted(scopes_of(ctx) or ()),
        forwarded_props=forwarded,
        attachments=() if is_resume(run_input) else tuple(attachment_parts(run_input)),
        principal_kind=principal.kind if principal else "person",
        speaker=ctx.speaker.as_record() if ctx.speaker is not None else None,
    )


def user_settings(run_input: RunAgentInput) -> dict:
    """The UI's user-settings payload, if the client forwarded one (``forwardedProps``)."""
    forwarded = run_input.forwarded_props if isinstance(run_input.forwarded_props, dict) else {}
    settings = forwarded.get("user_settings") or forwarded.get("settings")
    return settings if isinstance(settings, dict) else {}


#: Where the ``rb2-settings`` extension leaves the caller's stored answers (its ``before_turn``
#: hook, under the documented ``ctx.extras[<extension id>]`` convention). Named here rather than
#: there so the two halves of the contract cannot drift, and so this module reads a constant rather
#: than a loose string.
SETTINGS_EXTRA_KEY = "settings"

#: The connection catalog feature key, shared by its storage and channel consumers without
#: making the channel-neutral grant store import the web channel.
CONNECTIONS_FEATURE_KEY = "connections"


def settings_for(ctx: TurnContext) -> dict:
    """This turn's user settings: what the user saved, overlaid with anything the client sent.

    The merge itself belongs to the ``rb2-settings`` extension, not here, because only that side
    holds the declared form — and both halves have to be validated against it. Core cannot import an
    optional extension to do that, so this reads what the extension published and nothing more. The
    precedence is unchanged and still the contract: stored values are the base (they apply to an API
    caller that sends none, which a browser panel could never do for them), and a forwarded value
    wins for the run that carries it (a v1-shaped client round-trips settings per request).

    The fallback is deliberately *raw*: with no settings extension installed there is no declared
    form to validate against, so passing the client's values through unchanged is the honest answer
    and matches what v1 itself did. The runtime seeds an empty result for an installed extension,
    so a skipped or failed hook never exposes raw input.
    """
    published = ctx.extras.get(SETTINGS_EXTRA_KEY)
    if isinstance(published, dict):
        values = published.get("values")
        return values if isinstance(values, dict) else {}
    return user_settings(ctx.run_input)


@dataclass
class FunctionAdapter(ABC):
    """Optional base for SDK adapters serving agent functions, registered or supplied directly.

    Implement ``stream(ctx)`` to decode SDK memory, translate ``self.agent_stream(...)`` events
    and record the result. The public ``AgentAdapter`` protocol also accepts independent classes.
    """

    fn: Callable[..., AsyncIterator[Any]]
    sdk: str

    def __post_init__(self) -> None:
        self.fn = _agent_function(self.fn, self.sdk)

    @property
    def attachment_kinds(self) -> frozenset[str] | None:
        """The served function's attachment kinds: its ``AgentRunner``'s for an agent registered
        with ``app.add_agent``, ``None`` (any kind) for an application's own function.

        A subclass whose stream refuses some kind whatever the function does declares a class
        attribute of the same name instead, which takes precedence over this property.
        """
        return getattr(self.fn, _ATTACHMENT_KINDS_ATTR, None)

    @abstractmethod
    def stream(self, ctx: TurnContext) -> AsyncIterator[BaseEvent]: ...

    @asynccontextmanager
    async def agent_stream(
        self, ctx: TurnContext, *, agent_history: Any, user_input: str | None = None
    ) -> AsyncIterator[AsyncIterator[Any]]:
        """Run a registered function with the SDK's decoded memory and this turn's inputs.

        Pass ``user_input`` only when the SDK needs to override the new message, for example on
        a confirmation resume. An explicit empty string stays empty. Enter with ``async with``
        so the handler finishes cleanup before the turn ends, even on cancellation.
        """
        if user_input is None:
            user = last_user_message(ctx.run_input)
            user_input = user[1] if user else ""
        events = self.fn(
            user_input=user_input,
            agui_history=list(ctx.run_input.messages or []),
            agent_history=agent_history,
            user_context=user_context_from(ctx),
            settings=settings_for(ctx),
        )
        if not isinstance(events, AsyncIterator):
            if inspect.iscoroutine(events):
                events.close()
            raise TypeError(f"agent {self.sdk!r} must return an async iterator, got {type(events).__name__}")
        try:
            yield events
        finally:
            close = getattr(events, "aclose", None)
            if close is not None:
                await close()
