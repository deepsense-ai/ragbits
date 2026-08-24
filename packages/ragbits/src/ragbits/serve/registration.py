"""In-code agent registration: the ``init_agent`` decorator and the adapter-package glue.

This is how an application hands its own agent to the serving layer:

    import rb2

    @rb2.init_agent(name="flight_search")
    async def flight_search(user_input, agui_history, agent_history, user_context, settings):
        async with my_agent.run_stream_events(user_input, message_history=agent_history) as events:
            async for event in events:
                yield event

    rb2.run()

The registered function yields **framework-native** events (for Pydantic AI: what
``Agent.run_stream_events`` yields, terminated by ``AgentRunResultEvent``). Everything
framework-specific — translating those events to AG-UI, deserializing the stored agent memory into
``agent_history``, capturing the new memory and usage after the run — lives in a separate adapter
package (``rb2-adapters-pydantic`` etc.), resolved here by the registration's ``framework``.
Core therefore never imports an SDK; it only carries the registry and this contract:

    user_input     str                       newest user message text from the run input
    agui_history   list[ag_ui Message]       the frontend's replayed AG-UI conversation, verbatim
    agent_history  framework-native memory   e.g. Pydantic AI ``list[ModelMessage]`` ([] on turn one)
    user_context   UserContext               tenant/conversation/run ids + raw forwardedProps +
                                              ``annotations`` (this turn's ``before``-phase labels)
    settings       dict                      user settings sent by the UI (forwardedProps), {} if none
"""

from __future__ import annotations

import importlib.metadata
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

from ag_ui.core import RunAgentInput

from .agents.base import AgentAdapter, TurnContext

AgentFunction = Callable[..., AsyncIterator[Any]]


@dataclass
class UserContext:
    """Who and where a run is for — the request-scoped identity handed to agent functions.

    ``user_id``/``email``/``groups`` come from the authenticated ``Principal`` (Task 0002) — never
    from client-supplied ``forwardedProps``, which stays available for genuinely app-level settings.

    ``annotations`` holds this turn's ``before``-phase write-time labels (name -> list of closed-set
    labels), classified by the framework before the agent runs, so an agent can act on them without
    re-classifying. Empty when no ``before`` annotators are configured. Content-free by construction
    (only labels, never text) — the same privacy contract as stored annotations.
    """

    tenant_id: str
    conversation_id: str
    run_id: str | None = None
    user_id: str | None = None
    email: str | None = None
    groups: list[str] = field(default_factory=list)
    forwarded_props: dict[str, Any] = field(default_factory=dict)
    annotations: dict[str, list[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class AgentRegistration:
    """One ``init_agent`` call: the function plus which adapter package can serve it."""

    name: str
    framework: str
    fn: AgentFunction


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
) -> Any:
    """Register an agent function under ``name`` (default: the function's name).

    Usable bare (``@init_agent``) or with arguments (``@init_agent(name=..., framework=...)``).
    The name is what conversations pin to and what ``forwardedProps.agent`` selects; with a single
    registered agent it is also the server's default.
    """

    def register(func: AgentFunction) -> AgentFunction:
        agent_name = name or func.__name__
        if agent_name in _registry:
            raise ValueError(f"agent {agent_name!r} is already registered")
        _registry[agent_name] = AgentRegistration(name=agent_name, framework=framework, fn=func)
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


def installed_frameworks() -> list[str]:
    """Every framework id an installed distribution declares — what :func:`adapter_module` can serve.

    Reads distribution *metadata* only and imports no adapter, so it is safe to call from a server
    that deliberately keeps SDKs out of its import graph — including on the failure path below.
    """
    return sorted({ep.name for ep in importlib.metadata.entry_points(group=ADAPTER_GROUP)})


def adapter_module(framework: str) -> Any:
    """Resolve a framework id to its adapter module via the ``rb2.adapters`` entry-point group.

    Declaring that entry point is the *only* way to make a framework servable: core carries no
    framework list and no import path to guess from. There used to be a second way — importing
    ``rb2.adapters.<framework>`` as a namespace package, from before the entry-point contract —
    but nothing has ever shipped that shape, and all it did was report "No module named
    'rb2.adapters'" as the cause of a framework id that was simply misspelled.

    The failure names what *is* installed, because the id is usually a typo rather than a missing
    distribution, and the caller cannot see the entry-point table from where they registered.
    """
    for ep in importlib.metadata.entry_points(group=ADAPTER_GROUP, name=framework):
        return ep.load()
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
    # Expose only the labels of each `before`-phase result — never the payload/text — so the agent
    # gets a content-free {name: [labels]} view (an AppliedAnnotation carries `.labels`).
    annotations = {name: list(applied.labels) for name, applied in (ctx.before_annotations or {}).items()}
    return UserContext(
        tenant_id=ctx.tenant_id,
        conversation_id=ctx.conversation_id,
        run_id=run_input.run_id,
        user_id=principal.user_id if principal else None,
        email=principal.email if principal else None,
        groups=list(principal.groups) if principal else [],
        forwarded_props=forwarded,
        annotations=annotations,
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
