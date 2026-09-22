"""App-owned agent registration, adapter-package glue, and the deprecated global shim.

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
    user_context   UserContext               tenant/conversation/run ids + raw forwardedProps
    settings       dict                      user settings sent by the UI (forwardedProps), {} if none
"""

from __future__ import annotations

import importlib.metadata
import warnings
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from ag_ui.core import RunAgentInput

from .adapter import AgentAdapter, TurnContext
from .extension import ExtensionRoster, RestPlacement, roster_from
from .scopes import scopes_of

AgentFunction = Callable[..., AsyncIterator[Any]]


@dataclass
class UserContext:
    """Who and where a run is for — the request-scoped identity handed to agent functions.

    ``user_id``/``email``/``groups``/``roles`` come from the authenticated ``Principal`` (Task 0002)
    — never from client-supplied ``forwardedProps``, which stays available for genuinely app-level
    settings.

    ``groups`` and ``roles`` differ in who gets to write them, and an agent deciding anything should
    read ``roles`` (ADR 0073): ``groups`` carries the identity provider's names, which whoever
    administers that IdP chooses, while ``roles`` carries only what this project's own administrator
    assigned in the access panel. Roles also still appear *within* ``groups``, unchanged, because
    that is where they have always arrived.

    What extensions hand the model this turn — tool specs and context blocks, the ``before``-phase
    annotation labels among them — is not here: it is ``rb2.current_capabilities()``
    (ADR 0038), the same set every adapter reads off ``TurnContext.capabilities``.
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
    #: extension resolved it for this turn (ADR 0103). A gate reads this: ``roles`` is the
    #: operator's vocabulary and says nothing on its own, while a scope is the name of a gate in
    #: code. Empty when nothing published any — an agent without the extension in its roster, and
    #: the reason a gate reading it withholds rather than allows (ADR 0143).
    scopes: list[str] = field(default_factory=list)
    forwarded_props: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AgentRegistration:
    """One ``app.agent`` registration: the function, which adapter package can serve it, and the
    agent's extension roster (ADR 0038) — which installed extensions are in *this* agent's
    agent space and in what order. An undeclared roster is every installed extension,
    alphabetically."""

    name: str
    framework: str
    fn: AgentFunction
    roster: ExtensionRoster = field(default_factory=ExtensionRoster)


_registry: dict[str, AgentRegistration] = {}

#: Entry-point group an adapter distribution declares itself under. The entry-point *name* is the
#: framework id (``pydantic_ai``, ``claude_agent``, ``openai_agents``, ...); the value is a module
#: exporting ``build_adapter`` (and optionally ``build_connection_tools``). Installing the
#: distribution is what makes the framework servable — core carries no framework list.
ADAPTER_GROUP = "rb2.adapters"


def init_agent(
    fn: AgentFunction | None = None,
    *,
    name: str | None = None,
    framework: str = "pydantic_ai",
    extensions: Sequence[str] | None = None,
    rest: RestPlacement = "after",
) -> Any:
    """Deprecated process-global compatibility decorator. Register under ``name`` (default: the function's name).

    Usable bare (``@init_agent``) or with arguments (``@init_agent(name=..., framework=...)``).
    The name is what conversations pin to and what ``forwardedProps.agent`` selects; with a single
    registered agent it is also the server's default.

    ``extensions`` / ``rest`` declare the agent's **extension roster** (ADR 0038,
    :class:`~rb2.core.extension.ExtensionRoster`): the pinned ids run first, in that order, for
    every agent-space part — each ``TurnHooks`` phase and the capability merge, so the pin decides
    which extension's tool wins a name collision — and ``rest`` places every unpinned installed
    extension ``"after"`` (default) or ``"before"`` them, or ``"skip"``s them for this agent's
    turns only (their routers, channel, surfaces, config and schema stay). A pin naming an id that
    is not installed fails the boot. Declaring nothing keeps every installed extension,
    alphabetically::

        @rb2.init_agent(name="flight_search", extensions=["connections", "annotations"], rest="after")
        async def flight_search(...): ...
    """

    warnings.warn(
        "process-global init_agent() is deprecated; use app = rb2.create_app() and @app.agent instead",
        DeprecationWarning,
        stacklevel=2,
    )
    return register_agent(_registry, fn, name=name, framework=framework, extensions=extensions, rest=rest)


def register_agent(
    registry: dict[str, AgentRegistration],
    fn: AgentFunction | None = None,
    *,
    name: str | None = None,
    framework: str = "pydantic_ai",
    extensions: Sequence[str] | None = None,
    rest: RestPlacement = "after",
) -> Any:
    """The shared decorator implementation; the caller owns the registry."""

    def register(func: AgentFunction) -> AgentFunction:
        agent_name = name or getattr(func, "__name__")
        if agent_name in registry:
            raise ValueError(f"agent {agent_name!r} is already registered")
        registry[agent_name] = AgentRegistration(
            name=agent_name, framework=framework, fn=func, roster=roster_from(extensions, rest)
        )
        return func

    return register(fn) if fn is not None else register


def registered_agents() -> dict[str, AgentRegistration]:
    return dict(_registry)


def clear_registry() -> None:
    """Test hook — registrations are process-global."""
    _registry.clear()


def build_registered_adapters() -> dict[str, AgentAdapter]:
    """Resolve every global registration through its framework's adapter package."""
    return build_adapters_for(_registry)


def _entry_point_source(ep: importlib.metadata.EntryPoint) -> str:
    """``distribution (module:attr)`` for an entry point, degrading to the target alone.

    ``EntryPoint.dist`` is not guaranteed across the versions we support, hence the defensive read —
    this only ever builds an error message, so a missing distribution name must not itself raise.
    """
    dist = getattr(ep, "dist", None)
    name = getattr(dist, "name", None) if dist is not None else None
    return f"{name} ({ep.value})" if name else ep.value


def installed_frameworks() -> list[str]:
    """Every framework id an installed distribution declares — what :func:`adapter_module` can serve.

    Reads distribution *metadata* only and imports no adapter, so it is safe to call from a server
    that deliberately keeps SDKs out of its import graph — including on the failure path below.
    """
    return sorted({ep.name for ep in importlib.metadata.entry_points(group=ADAPTER_GROUP)})


def rosters_for(registry: dict[str, AgentRegistration]) -> dict[str, ExtensionRoster]:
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
    matches = list(importlib.metadata.entry_points(group=ADAPTER_GROUP, name=framework))
    if len({ep.value for ep in matches}) > 1:
        declared = ", ".join(sorted(_entry_point_source(ep) for ep in matches))
        raise ImportError(
            f"framework {framework!r} is declared by more than one adapter distribution: {declared} "
            f"— uninstall the one you do not want; refusing to pick arbitrarily"
        )
    if matches:
        return matches[0].load()
    installed = ", ".join(installed_frameworks())
    raise ImportError(
        f"no adapter for framework {framework!r}: install a distribution that declares the "
        f'[project.entry-points."{ADAPTER_GROUP}"] {framework} entry point '
        f"(e.g. rb2-adapters-{framework.split('_')[0]}); installed: {installed or 'none'}"
    )


def build_adapters_for(registry: dict[str, AgentRegistration]) -> dict[str, AgentAdapter]:
    """Resolve each registration through its framework's adapter package."""
    adapters: dict[str, AgentAdapter] = {}
    for name, registration in registry.items():
        try:
            module = adapter_module(registration.framework)
        except ImportError as exc:
            raise ImportError(f"agent {name!r}: {exc}") from exc
        adapters[name] = module.build_adapter(registration)
    return adapters


# --- helpers for adapter packages: derive the function's arguments from a turn -------------------


def user_context_from(ctx: TurnContext) -> UserContext:
    run_input = ctx.run_input
    forwarded = run_input.forwarded_props if isinstance(run_input.forwarded_props, dict) else {}
    principal = ctx.principal
    return UserContext(
        tenant_id=ctx.tenant_id,
        conversation_id=ctx.conversation_id,
        run_id=run_input.run_id,
        user_id=principal.user_id if principal else None,
        email=principal.email if principal else None,
        groups=list(principal.groups) if principal else [],
        roles=list(principal.roles) if principal else [],
        # Off the turn's own slot rather than the principal: a scope is resolved per turn by the
        # extension that owns the catalog, and core only carries the answer to whoever gates on it.
        scopes=sorted(scopes_of(ctx) or ()),
        forwarded_props=forwarded,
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
    and matches what v1 itself did. The distinction only holds because the extension's ``before_turn``
    cannot fail to publish — see ``rb2.settings._SettingsHooks.before_turn``.
    """
    published = ctx.extras.get(SETTINGS_EXTRA_KEY)
    if isinstance(published, dict):
        values = published.get("values")
        return values if isinstance(values, dict) else {}
    return user_settings(ctx.run_input)
