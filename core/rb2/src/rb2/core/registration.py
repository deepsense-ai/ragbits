"""App-owned agent registration and adapter-package glue.

This is how an application hands its own agent to the serving layer:

    import rb2

    app = rb2.create_app()

    @app.agent(name="flight_search")
    async def flight_search(user_input, agui_history, agent_history, user_context, settings):
        async with my_agent.run_stream_events(user_input, message_history=agent_history) as events:
            async for event in events:
                yield event

    app.run()

The registered function yields **framework-native** events (for Pydantic AI: what
``Agent.run_stream_events`` yields, terminated by ``AgentRunResultEvent``). Everything
framework-specific — translating those events to AG-UI, deserializing the stored agent memory into
``agent_history``, capturing the new memory and usage after the run — lives in a separate adapter
package (``rb2-adapters-pydantic`` etc.), resolved here by the registration's ``framework``.
Core therefore never imports an SDK; it only carries the registry and this contract:

    user_input     str                       newest user message text from the run input
    agui_history   list[ag_ui Message]       the frontend's replayed AG-UI conversation, verbatim
    agent_history  framework-native memory   e.g. Pydantic AI ``list[ModelMessage]`` ([] on turn one)
    user_context   UserContext               tenant/conversation/run ids, the channel, raw forwardedProps
    settings       dict                      user settings sent by the UI (forwardedProps), {} if none

An agent may serve one channel differently from the rest: a second registration under
the same name with ``channel=`` adds a handler that serves only the turns that channel admits, and
the agent's first registration serves every other channel::

    app.agent(name="travel", handler=travel)
    app.agent(name="travel", channel="slack", handler=travel_in_slack)
"""

from __future__ import annotations

import importlib.metadata
import inspect
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from ag_ui.core import (
    AudioInputContent,
    BaseEvent,
    DocumentInputContent,
    ImageInputContent,
    RunAgentInput,
    VideoInputContent,
)

from .adapter import AgentAdapter, TurnContext, memory_policy_of
from .artifacts import attachment_parts
from .discovery import unique_entry_points
from .events import is_resume
from .extension import ExtensionRoster, RestPlacement, roster_from, validate_extension_id
from .scopes import scopes_of


class AgentFunction(Protocol):
    """The five named inputs passed by function adapters."""

    def __call__(
        self,
        *,
        user_input: str,
        agui_history: list[Any],
        agent_history: Any,
        user_context: UserContext,
        settings: dict[str, Any],
    ) -> AsyncIterator[Any]: ...


_AGENT_ARGUMENTS = {key: None for key in inspect.signature(AgentFunction.__call__).parameters if key != "self"}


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


def validate_adapter_names(adapters: Mapping[str, AgentAdapter]) -> None:
    """Both first contact and continuation must resolve to the same adapter."""
    for name, adapter in adapters.items():
        _validate_name(name)
        sdk = adapter_name(adapter)
        if name != sdk:
            raise ValueError(f"agent name {name!r} must match adapter.sdk {sdk!r}")


#: Entry-point group an adapter distribution declares itself under. The entry-point *name* is the
#: framework id (``pydantic_ai``, ``claude_agent``, ``openai_agents``, ...); the value is a module
#: exporting ``build_adapter`` (and optionally ``build_connection_tools``). Installing the
#: distribution is what makes the framework servable — core carries no framework list.
ADAPTER_GROUP = "rb2.adapters"


def register_agent(  # noqa: PLR0913 — the decorator's keywords, passed through from app.agent
    registry: dict[str, Registration],
    fn: AgentFunction | None = None,
    *,
    name: str | None = None,
    framework: str | None = None,
    extensions: Sequence[str] | None = None,
    rest: RestPlacement | None = None,
    channel: str | None = None,
) -> Any:
    """The shared decorator implementation; the caller owns the registry.

    ``framework`` unset is ``"pydantic_ai"`` for an agent's first registration. A ``channel``
    registration adds a handler to an agent registered before it: it takes the agent's
    framework and roster, so it refuses a different ``framework`` and any roster of its own."""

    def register(func: AgentFunction) -> AgentFunction:
        agent_name = getattr(func, "__name__", type(func).__name__) if name is None else name
        _validate_name(agent_name)
        if framework is not None:
            _validate_name(framework, parameter="framework")
        if channel is not None:
            validate_extension_id(channel, parameter="channel")
        try:
            inspect.signature(func).bind(**_AGENT_ARGUMENTS)
        except (TypeError, ValueError) as exc:
            raise TypeError(
                f"agent {agent_name!r} must accept keyword arguments {', '.join(_AGENT_ARGUMENTS)}: {exc}"
            ) from exc
        if inspect.iscoroutinefunction(func) or inspect.iscoroutinefunction(getattr(func, "__call__", None)):
            raise TypeError(f"agent {agent_name!r} must return an async iterator. Yield events inside async def")
        if channel is not None:
            if rest is not None:
                raise ValueError("a channel handler takes the agent's extensions; declare rest= on the agent")
            registry[agent_name] = _with_channel_handler(
                registry.get(agent_name), agent_name, channel, func, framework=framework, roster=extensions
            )
            return func
        if agent_name in registry:
            raise ValueError(f"agent {agent_name!r} is already registered")
        registry[agent_name] = AgentRegistration(
            name=agent_name,
            framework="pydantic_ai" if framework is None else framework,
            fn=func,
            roster=roster_from(extensions, "after" if rest is None else rest),
        )
        return func

    return register(fn) if fn is not None else register


def _with_channel_handler(  # noqa: PLR0913
    registration: Registration | None,
    name: str,
    channel: str,
    func: AgentFunction,
    *,
    framework: str | None,
    roster: Sequence[str] | None,
) -> AgentRegistration:
    """``registration`` with ``func`` serving ``channel``'s turns — or why it cannot."""
    if registration is None:
        raise ValueError(
            f"agent {name!r} has no handler to add a {channel!r} one to — "
            f"register it first: app.agent(name={name!r}, handler=...)"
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
    return replace(registration, channel_handlers={**registration.channel_handlers, channel: func})


def installed_frameworks() -> list[str]:
    """Every framework id an installed distribution declares — what :func:`adapter_module` can serve.

    Reads distribution *metadata* only and imports no adapter, so it is safe to call from a server
    that deliberately keeps SDKs out of its import graph — including on the failure path below.
    """
    return sorted({ep.name for ep in importlib.metadata.entry_points(group=ADAPTER_GROUP)})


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
    try:
        matches = unique_entry_points(ADAPTER_GROUP, name=framework)
    except ValueError as exc:
        raise ImportError(f"framework {framework!r} is declared by more than one adapter distribution: {exc}") from exc
    if matches:
        return matches[0].load()
    installed = ", ".join(installed_frameworks())
    raise ImportError(
        f"no adapter for framework {framework!r}: install a distribution that declares the "
        f'[project.entry-points."{ADAPTER_GROUP}"] {framework} entry point '
        f"(e.g. rb2-adapters-{framework.split('_')[0]}); installed: {installed or 'none'}"
    )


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
        for channel, adapter in by_channel.items():
            validate_channel_adapter(default, channel, adapter)
        self.default = default
        self.by_channel = dict(by_channel)
        self.sdk = default.sdk
        self.framework = getattr(default, "framework", None)
        self.memory_policy = memory_policy_of(default)
        self.single_use_resumes = getattr(default, "single_use_resumes", False)

    def adapter_for(self, channel_id: str | None) -> AgentAdapter:
        """The adapter serving ``channel_id``'s turns: its own, else the agent's default."""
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
