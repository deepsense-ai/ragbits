"""The application object: ``rb2.create_app()`` — agents plus the channels users reach them by.

This is the primary way to build a ragbits server. The app owns its own agent registry (no
process-global state), its channels and the application-wide policies every turn is
judged by — uploads, the epilogue. A channel is only there when the app adds it: the web channel
(``rb2.web``: the chat SPA and ``/api/config``) is one channel among others, and its dist and the
UI payload it serves are its own configuration, not the app's. ``POST /agui`` is not a channel's —
every app serves it — and an app with no channel at all serves a welcome screen at ``/``. (Which
frontend plugins are enabled is not configured here — it is derived from the installed extensions
that ship UI; see ``rb2.core.extension``.)

    import rb2
    from pydantic_ai import Agent

    app = rb2.create_app()
    agent = Agent("test")
    app.add_agent(agent, name="flight_search")

    app.add_channel(
        rb2.WebChannel()
        .set_welcome(title="Where to next?", message="Ask about flights and fares.")
        .set_conversation_starters(["Find me a flight to Tokyo", "Plan a weekend in Rome"])
        .set_themes(["deepsense", "deepsense-dark", "deepsense-system", "default"], default="deepsense")
    )

    app.run()
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal, TypeVar, overload

from fastapi import APIRouter, FastAPI
from pydantic import BaseModel

from rb2.core.adapter import AgentAdapter
from rb2.core.after_reply import AfterReplyProducer
from rb2.core.app_config import AppConfig
from rb2.core.artifacts import UploadLimits
from rb2.core.background import BackgroundTask, BackgroundTasks, TaskWork
from rb2.core.epilogue import DEFAULT_EPILOGUE_BUDGET_S, EpilogueProducer
from rb2.core.extension import (
    Extension,
    ExtensionRoster,
    ExtensionSource,
    RestPlacement,
    Roster,
    as_extension,
    load_channel,
    resolve_roster,
    roster_from,
    validate_extension_id,
)
from rb2.core.feature_flags import refuse_unflaggable
from rb2.core.persistence import PersistencePolicy
from rb2.core.registration import (
    AdapterRegistration,
    NativeAgent,
    Registration,
    build_adapters_for,
    register_agent,
    rosters_for,
    validate_adapter,
    validate_channel_adapter,
    validate_declared_frameworks,
)
from rb2.core.subagents import SubagentDeclaration, SubagentDriver, declare_subagent
from rb2.db import Database
from rb2.history.memory_journal import PayloadCipher

# The web channel and its UI payload, defined beside it; UIConfig is re-exported here.
# Every name a public signature below uses is a runtime import, not a TYPE_CHECKING one, so
# ``typing.get_type_hints`` resolves each RagbitsApp method. None of them costs an import: the
# web channel already brings FastAPI in, and the rest are core modules the runtime loads anyway.
from rb2.web import WebChannel
from rb2.web.ui import UIConfig as UIConfig
from rb2.web.ui import display_name as display_name

from .feature_plan import FeaturePlan
from .mounts import LifespanFactory, Mount, MountRegistry, StaticSite

from .options import ServeOptions

#: Where the admin console is unless the application says otherwise: the launcher's console path,
#: relative, because the launcher serves the console and the app it proxies at its root on one
#: server — a link resolved against the app's API origin lands on the console.
DEFAULT_CONSOLE_URL = "/admin/"


@dataclass(frozen=True)
class Disabled:
    """A ``configure`` entry that turns one installed extension off — ``disable(id)`` in a list."""

    id: str


@dataclass(frozen=True)
class FeatureFlagged:
    """A ``configure`` entry that uses ``extension`` behind a runtime feature flag."""

    extension: Extension
    default: bool = True


@dataclass(frozen=True)
class InDebug:
    """A ``configure`` entry that is ``normal`` unless the app is configured in debug mode."""

    normal: Extension | Disabled | FeatureFlagged
    debug: Extension | Disabled | FeatureFlagged


#: One entry of the list :meth:`RagbitsApp.configure` takes.
FeatureEntry = Extension | ExtensionSource | Disabled | FeatureFlagged | InDebug


def disabled(extension_id: str) -> Disabled:
    """Turn the installed extension ``extension_id`` off from a ``configure`` list."""
    validate_extension_id(extension_id)
    return Disabled(extension_id)


def behind_feature_flag(extension: Extension | ExtensionSource, *, default: bool = True) -> FeatureFlagged:
    """Use ``extension`` from a ``configure`` list behind a feature flag an operator can switch from
    the launcher console at runtime; ``default`` is its state until someone does.

    Switched off, its routes answer 404, its hooks and capability sit out every turn, and
    ``/api/config`` publishes ``features[id]`` as ``{"enabled": false}``. Its schema, erase hooks,
    ``configure`` and lifespan keep running. An extension contributing ``identity``, ``access``,
    ``scope_source`` or a channel cannot be flagged — ``configure`` refuses it.
    """
    extension = as_extension(extension)
    validate_extension_id(extension.id)
    if not isinstance(default, bool):
        raise TypeError(f"feature flag {extension.id!r} default must be a boolean")
    return FeatureFlagged(extension, default)


def in_debug(
    normal: Extension | ExtensionSource | Disabled | FeatureFlagged,
    *,
    debug: Extension | ExtensionSource | Disabled | FeatureFlagged,
) -> InDebug:
    """Use ``normal``, or ``debug`` in its place when ``configure`` runs with ``debug=True``."""
    return InDebug(
        as_extension(normal) if isinstance(normal, ExtensionSource) else normal,
        as_extension(debug) if isinstance(debug, ExtensionSource) else debug,
    )


_Agent = TypeVar("_Agent", bound=Callable[..., AsyncIterator[Any]])


class RagbitsApp:
    """Agents + UI config + the server that exposes both. Build with :func:`create_app`."""

    def __init__(self, *, discover_extensions: bool = True) -> None:
        if not isinstance(discover_extensions, bool):
            raise TypeError("discover_extensions must be a boolean")
        self._discover_extensions = discover_extensions
        self._registry: dict[str, Registration] = {}
        self._build_registry: ContextVar[dict[str, Registration] | None] = ContextVar("build_registry", default=None)
        self._subagents: dict[str, SubagentDeclaration] = {}
        self._epilogue: list[EpilogueProducer] = []
        self._epilogue_classify_inline: bool = False
        self._epilogue_budget_s: float = DEFAULT_EPILOGUE_BUDGET_S
        self._uploads: bool = False
        self._upload_limits: UploadLimits | None = None
        self._console_url: str | None = DEFAULT_CONSOLE_URL
        self._conversations_withheld: bool = False
        self._channels: dict[str, WebChannel | Extension] = {}
        self._themes: dict[str, Extension] = {}
        self._console_theme: str | None = None
        self._after_reply: list[AfterReplyProducer] = []
        self._extension_overrides: dict[str, Extension] = {}
        self._disabled_extensions: set[str] = set()
        self._routers: list[tuple[Any, str]] = []
        self._mounts = MountRegistry()
        self._feature_flags: dict[str, bool] = {}
        self._background = BackgroundTasks()
        self._app_config: AppConfig | None = None

    # --- the application's own HTTP surface --------------------------------------------------

    def use_router(self, router: Any, *, prefix: str = "") -> RagbitsApp:
        """Serve an application's own ``APIRouter`` alongside ragbits's endpoints.

        The counterpart to ``Extension.routers`` (``rb2.core.extension``), for the other owner:
        an *extension* is installed and discovered, this is the application's own surface, declared
        by the application. A served app is usually more than a chat — a real ragbits v1 deployment
        carries bookmarks, scheduled tasks and a tools catalog next to it — and without this
        there is no supported way to keep them.

        Routers are included **after** every ragbits route, so a path ragbits already owns is a
        conflict rather than a silent override, and ``build_fastapi_app`` refuses to build the app
        naming it. Pass ``prefix`` to move a colliding router out of the way.

        Ragbits does not touch the routes' dependencies: whatever identity a route asked for is what
        it gets. To read ragbits's authenticated principal, depend on
        ``rb2.ext.http.get_principal`` explicitly.
        """
        self._routers.append((router, prefix))
        return self

    def routers(self) -> list[tuple[Any, str]]:
        return list(self._routers)

    # --- the application's mounts -----------------------------------------------

    def mount(
        self, path: str, app: Any, *, name: str | None = None, lifespan: LifespanFactory | bool = True
    ) -> RagbitsApp:
        """Serve a whole ASGI application under ``path`` — an MCP server, a voice bot, anything
        that is an application of its own rather than a set of routes (``use_router`` is for those).

        The framework owns the placement and the lifetime (``rb2.serve.mounts``): the mount is
        registered after every HTTP route and ahead of the SPA catch-all, the most specific path
        first, so ``app.mount("/mcp", root)`` and ``app.mount("/mcp/agents", agents)`` are both
        reachable whatever order they were declared in; ``GET /mcp`` redirects to ``/mcp/``; and
        the mounted application's own lifespan — a Starlette app's ``router.lifespan_context`` —
        is entered inside ragbits's, once the database, runtime and extensions are up, and left in
        reverse declaration order on shutdown. ``lifespan=False`` mounts without entering one;
        a callable ``lifespan(app)`` returning an async context manager replaces the derived one.

        The path must be one no route is served under — ``/api/…`` is refused at build, naming
        the route — and ``/`` is the frontend's. Declared conditionally in the main file
        (``if settings.mcp.enabled: app.mount(...)``) a mount simply is not there; nothing is
        discovered.
        """
        self._mounts.add(path, app, name=name, lifespan=lifespan)
        return self

    def mount_static(
        self, path: str, directory: str | Path, *, name: str | None = None, html: bool = True, required: bool = True
    ) -> RagbitsApp:
        """Serve a directory of built files under ``path`` — a documentation site next to the chat.

        ``html=True`` serves ``index.html`` for a directory request, the way a built MkDocs or
        Sphinx site expects. The directory is checked at boot (``fastapi()``), the same policy as
        the web channel's dist: a ``required`` site that is missing fails the boot naming the path; with
        ``required=False`` a missing directory logs a warning and the path stays unclaimed, for a
        site that exists in the image but not in every developer's checkout.
        """
        self._mounts.add_static(path, directory, name=name, html=html, required=required)
        return self

    def mounts(self) -> list[Mount | StaticSite]:
        """What was declared, in declaration order — static sites still unresolved."""
        return list(self._mounts.declared)

    # --- agents ----------------------------------------------------------------------------

    @overload
    def agent(
        self,
        fn: None = None,
        *,
        handler: Callable[..., AsyncIterator[Any]],
        name: str | None = None,
        framework: str | None = None,
        extensions: Sequence[str] | None = None,
        rest: RestPlacement | None = None,
        channel: str | None = None,
        roster: Roster | None = None,
    ) -> RagbitsApp: ...

    @overload
    def agent(
        self,
        fn: _Agent,
        *,
        handler: None = None,
        name: str | None = None,
        framework: str | None = None,
        extensions: Sequence[str] | None = None,
        rest: RestPlacement | None = None,
        channel: str | None = None,
        roster: Roster | None = None,
    ) -> _Agent: ...

    @overload
    def agent(
        self,
        fn: None = None,
        *,
        handler: None = None,
        name: str | None = None,
        framework: str | None = None,
        extensions: Sequence[str] | None = None,
        rest: RestPlacement | None = None,
        channel: str | None = None,
        roster: Roster | None = None,
    ) -> Callable[[_Agent], _Agent]: ...

    def agent(
        self,
        fn: Callable[..., AsyncIterator[Any]] | None = None,
        *,
        handler: Callable[..., AsyncIterator[Any]] | None = None,
        name: str | None = None,
        framework: str | None = None,
        extensions: Sequence[str] | None = None,
        rest: RestPlacement | None = None,
        channel: str | None = None,
        roster: Roster | None = None,
    ) -> Any:
        """Register an agent function on this app with an optional extension roster.

        Declare only the inputs you use. Ragbits supplies ``user_input``, ``agent_history``,
        ``user_context``, ``settings`` and ``agui_history`` by name. A function accepting
        ``**kwargs`` receives all five. Yield the SDK's events from an async generator or
        return an async iterator from a regular function.

        Usable bare (``@app.agent``) or with arguments (``@app.agent(name=..., framework=...)``).
        Without a decorator, ``handler=`` registers the function and returns the app, so it chains
        with the other setters::

            rb2.create_app().agent(name="travel", handler=travel).add_channel(WebChannel())

        ``channel=`` adds a handler to an agent already registered, serving only the turns that
        channel admits — its channel id, ``"web"`` for ``/agui``. The agent's first
        registration serves every other channel, and the handler shares the agent's framework,
        roster and conversations; ``user_context.channel_id`` says which channel a turn came by::

            app.agent(name="travel", handler=travel).agent(name="travel", channel="slack", handler=travel_in_slack)

        ``roster=`` declares the extension roster as one value, ``rb2.Roster.only("skills", "memory")``,
        in place of ``extensions=`` and ``rest=``; passing both is a ``TypeError``.
        """
        keywords = {
            "name": name,
            "framework": framework,
            "extensions": extensions,
            "rest": rest,
            "channel": channel,
            "roster": roster,
        }
        if handler is not None:
            if fn is not None:
                raise TypeError("agent() takes the function either positionally or as handler=, not both")
            register_agent(self._registry, handler, **keywords)
            return self
        return register_agent(self._registry, fn, **keywords)

    @overload
    def add_agent(
        self,
        agent: object,
        *,
        name: str,
        factory: None = None,
        handler: None = None,
        framework: str | None = None,
        extensions: Sequence[str] | None = None,
        rest: RestPlacement | None = None,
        channel: str | None = None,
        roster: Roster | None = None,
    ) -> RagbitsApp: ...

    @overload
    def add_agent(
        self,
        agent: None = None,
        *,
        name: str,
        factory: Callable[..., object],
        handler: None = None,
        framework: str | None = None,
        extensions: Sequence[str] | None = None,
        rest: RestPlacement | None = None,
        channel: str | None = None,
        roster: Roster | None = None,
    ) -> RagbitsApp: ...

    @overload
    def add_agent(
        self,
        agent: None = None,
        *,
        name: str,
        factory: None = None,
        handler: Callable[..., AsyncIterator[Any]],
        framework: str | None = None,
        extensions: Sequence[str] | None = None,
        rest: RestPlacement | None = None,
        channel: str | None = None,
        roster: Roster | None = None,
    ) -> RagbitsApp: ...

    def add_agent(
        self,
        agent: object | None = None,
        *,
        name: str,
        factory: Callable[..., object] | None = None,
        handler: Callable[..., AsyncIterator[Any]] | None = None,
        framework: str | None = None,
        extensions: Sequence[str] | None = None,
        rest: RestPlacement | None = None,
        channel: str | None = None,
        roster: Roster | None = None,
    ) -> RagbitsApp:
        """Serve an agent under a stable name, with the same options as ``@app.agent``.

        Pass exactly one of a reusable SDK agent, a synchronous ``factory`` called
        once per turn, or an agent function as ``handler=``. For an SDK agent or a factory the
        adapter supplies the new input and stored history and records memory and usage. A
        ``handler`` is registered exactly as ``@app.agent(name=...)`` registers it — use it when
        you need to customize the SDK call without a decorator.
        Factories may declare ``user_context`` and ``settings`` by keyword.

            app.add_agent(agent, name="helpdesk")  # framework inferred from the object
            app.add_agent(factory=build_agent, name="travel", framework="openai_agents")
            app.add_agent(handler=stream_travel, name="travel_custom")

            def build_for(settings):  # or (user_context), (user_context, settings)
                return Agent(settings.get("model", "test"))

            app.add_agent(factory=build_for, name="tuned")

        Without ``framework=``, a shared object selects the one installed adapter whose
        ``agent_runner`` accepts it; two matches raise ``ValueError``, and no match keeps the
        Pydantic AI default. A factory is never called early, so it defaults to Pydantic AI.
        ``roster=`` (``rb2.Roster.only("skills")``) replaces ``extensions=`` and ``rest=``.
        A channel override inherits its default agent's framework and extension roster.
        """
        forms = (("agent", agent), ("factory=", factory), ("handler=", handler))
        supplied = [label for label, value in forms if value is not None]
        if len(supplied) != 1:
            given = f"got {' and '.join(supplied)}" if supplied else "got none"
            raise TypeError(f"add_agent() for {name!r} takes exactly one of agent, factory= or handler=; {given}")
        register_agent(
            self._registry,
            NativeAgent(agent, factory) if handler is None else handler,
            name=name,
            framework=framework,
            extensions=extensions,
            rest=rest,
            channel=channel,
            roster=roster,
        )
        return self

    def add_adapter(
        self,
        adapter: AgentAdapter,
        *,
        extensions: Sequence[str] | None = None,
        rest: RestPlacement | None = None,
        channel: str | None = None,
        roster: Roster | None = None,
    ) -> RagbitsApp:
        """Serve a ready-made adapter alongside function agents, under its stable sdk name.

        The adapter needs an ``sdk`` name and a callable ``stream(ctx)``.
        ``roster=`` (``rb2.Roster.only("skills")``) replaces ``extensions=`` and ``rest=``.
        A channel override inherits the default's roster and must use the same SDK and memory
        format as the default.
        """
        agent_roster = resolve_roster(roster, extensions, rest)
        name = validate_adapter(adapter)
        existing = self._registry.get(name)
        if channel is None:
            if existing is not None:
                raise ValueError(f"agent {name!r} is already registered")
            self._registry[name] = AdapterRegistration(name, adapter, agent_roster)
        else:
            if not isinstance(existing, AdapterRegistration):
                raise ValueError(f"register a default adapter for {name!r} first")
            if extensions is not None or rest is not None or roster is not None:
                raise ValueError("declare extensions, rest and roster on the default adapter")
            validate_channel_adapter(existing.adapter, channel, adapter)
            if channel in existing.by_channel:
                raise ValueError(f"agent {name!r} already has a {channel!r} handler")
            self._registry[name] = replace(existing, by_channel={**existing.by_channel, channel: adapter})
        return self

    def agents(self) -> dict[str, Registration]:
        """Return the declarations, including explicit adapter overrides during server configuration."""
        effective = self._build_registry.get()
        return dict(self._registry if effective is None else effective)

    # --- sub-agents ---------------------------------------------------------------

    def subagent(
        self,
        agent: Any,
        *,
        name: str | None = None,
        description: str | None = None,
        label: str | None = None,
        input_type: type[BaseModel] | None = None,
        prompt: Callable[[Any], str] | None = None,
        framework: str | None = None,
        driver: SubagentDriver | None = None,
    ) -> SubagentDeclaration:
        """Register a sub-agent: an SDK agent another agent calls, listed in the launcher console.

        ``agent`` is the SDK's own agent object (a Pydantic AI or OpenAI Agents ``Agent``) — the
        keywords are :func:`rb2.declare_subagent`'s, and ``name`` and ``description`` are required
        for one — or a declaration already made with it. Returns the declaration: ``await
        decl.run(...)`` runs it, and ``decl.tool_spec()`` or an adapter's ``subagent_tool(decl)``
        hands it to the orchestrating agent as a tool. A second sub-agent of the same name is refused.
        """
        if isinstance(agent, SubagentDeclaration):
            if any(value is not None for value in (name, description, label, input_type, prompt, framework, driver)):
                raise TypeError("subagent() takes a declaration as it is; declare it with those options instead")
            declaration = agent
        else:
            if name is None or description is None:
                raise TypeError("subagent() needs name= and description= to declare an agent")
            declaration = declare_subagent(
                agent,
                name=name,
                description=description,
                label=label,
                input_type=input_type,
                prompt=prompt,
                framework=framework,
                driver=driver,
            )
        if declaration.name in self._subagents:
            raise ValueError(f"a sub-agent named {declaration.name!r} is already registered")
        self._subagents[declaration.name] = declaration
        return declaration

    def subagents(self) -> list[SubagentDeclaration]:
        """Every registered sub-agent, in registration order."""
        return list(self._subagents.values())

    # --- background tasks ----------------------------------------------------------

    def background(self, name: str, work: TaskWork) -> RagbitsApp:
        """Run ``work`` alongside the server without holding up its startup.

        The work starts once every extension lifespan and mount is up and is cancelled before they
        unwind, once per server run. It receives a :class:`~rb2.core.background.TaskContext`
        holding the live runtime; calling its ``ready()`` — or returning — makes the task ready,
        which whoever holds :meth:`task`'s handle can read or await::

            app.background("notion_sync", sync_notion)
            notion = app.task("notion_sync")
            ...
            await notion.wait(timeout=60)  # in a tool that cannot answer before the first sync

        A failure is logged and kept on the handle; it never stops the server.
        """
        self._background.add(name, work)
        return self

    def task(self, name: str) -> BackgroundTask:
        """The handle of the background task declared under ``name``.

        Raises:
            KeyError: No task was declared under ``name``.
        """
        return self._background[name]

    def tasks(self) -> dict[str, BackgroundTask]:
        return dict(self._background)

    # --- channels -----------------------------------------------------------------

    def add_channel(self, channel: WebChannel | Extension | str) -> RagbitsApp:
        """Serve one more way for a user to reach the agents: a **channel**.

        ``channel`` is the web channel's configuration (:class:`rb2.web.WebChannel` — the host
        app, its dist and the UI payload it serves), or any :class:`Extension` that contributes a
        ``channel`` part: a socket-mode chat bot, an MCP surface, an inbound webhook. It is
        installed under its extension id. Nothing is on by default: an app that adds no channel
        serves the AG-UI endpoint and the HTTP API, plus a welcome screen at ``/``. Returns the
        app, so channels join the chain::

            app = (
                rb2.create_app()
                .agent(name="travel", handler=travel)
                .add_channel(WebChannel().set_frontend(dist).set_title("Travel"))
                .add_channel(chat_bot_channel(token=token))
            )

        ``channel`` may also be an installed channel's id: ``add_channel("slack")`` adds
        that channel as its ``rb2.channels`` entry point builds it, configured from the
        environment.

        One channel per id: adding a second under an id already added is refused — configure the
        first through :meth:`channel` instead. A :class:`WebChannel` stays live after it is added:
        a setter called on it later is what the server serves.
        """
        from rb2.web import WebChannel

        if isinstance(channel, str):
            channel = load_channel(channel)

        if isinstance(channel, WebChannel):
            extension = channel.extension()
        elif isinstance(channel, Extension):
            if channel.channel is None:
                raise ValueError(f"extension {channel.id!r} contributes no channel; install it with use()")
            extension = channel
        else:
            raise TypeError(f"add_channel() takes a WebChannel or a serve Extension, got {type(channel).__name__}")
        validate_extension_id(extension.id)
        if extension.id in self._channels:
            raise ValueError(
                f"a channel {extension.id!r} was already added to this app; "
                f"configure it with app.channel({extension.id!r})"
            )
        self._register_extension(extension, channel=channel)
        return self

    @overload
    def channel(self, channel_id: Literal["web"]) -> WebChannel: ...

    @overload
    def channel(self, channel_id: str) -> WebChannel | Extension: ...

    def channel(self, channel_id: str) -> WebChannel | Extension:
        """The channel this app added under ``channel_id`` — to read it back or configure it in
        place: ``app.channel("web").set_title("Travel")``.

        Only what was added answers (``add_channel``, or ``use`` of an extension with a channel
        part); otherwise ``KeyError``, naming ``add_channel``. The web channel is no exception:
        it is not on by default.
        """
        from rb2.web import WEB_CHANNEL_ID, WebChannel

        found = self._channels.get(channel_id)
        if found is None:
            added = ", ".join(sorted(self._channels)) or "none"
            hint = "app.add_channel(WebChannel()...)" if channel_id == WEB_CHANNEL_ID else "app.add_channel(...)"
            raise KeyError(f"no channel {channel_id!r} was added to this app (added: {added}); add it with {hint}")
        if channel_id == WEB_CHANNEL_ID and not isinstance(found, WebChannel):
            raise TypeError(
                "the web channel was installed as a bare Extension (use(...)); "
                "add a WebChannel instead to configure it through the app"
            )
        return found

    def channels(self) -> dict[str, WebChannel | Extension]:
        """The channels added to this app by id, in the order they were added."""
        return dict(self._channels)

    # --- uploads: the application's, judged on every channel's turns ------

    def set_uploads(
        self,
        enabled: bool = True,
        *,
        max_bytes: int | None = None,
        max_count: int | None = None,
        max_total_bytes: int | None = None,
        allowed_mime_types: Sequence[str] | None = None,
    ) -> RagbitsApp:
        """Whether the application takes uploaded files, and under which limits.

        Off by default. Application-wide, not a channel's: the request gate judges every turn
        against these caps whichever channel or client started it, and each channel publishes them its own
        way — the web channel reports ``supports_upload: true`` in ``GET /api/config`` and its
        composer shows the attach button; uploaded files ride the trailing user message as native
        AG-UI multimodal content.

        The keyword arguments are the application's attachment caps: the request gate
        refuses what exceeds them and ``ui.upload_limits`` publishes them so the composer refuses
        the same thing first. Omitted limits keep their previous values. Use reset_upload_limits() to restore
        core defaults. A bare call keeps existing limits, so an adapter that merely turns uploads on
        (``serve_chat_interface``) never resets what the application configured.
        """
        if not isinstance(enabled, bool):
            raise TypeError("set_uploads() enabled must be a boolean")
        if isinstance(allowed_mime_types, str):
            raise ValueError("upload limit allowed_mime_types must be a sequence of types, not one string")
        if any(value is not None for value in (max_bytes, max_count, max_total_bytes, allowed_mime_types)):
            previous = self._upload_limits or UploadLimits()
            self._upload_limits = UploadLimits(
                max_bytes=previous.max_bytes if max_bytes is None else max_bytes,
                max_count=previous.max_count if max_count is None else max_count,
                max_total_bytes=previous.max_total_bytes if max_total_bytes is None else max_total_bytes,
                allowed_mime_types=tuple(allowed_mime_types)
                if allowed_mime_types is not None
                else previous.allowed_mime_types,
            )
        self._uploads = enabled
        return self

    def reset_upload_limits(self) -> RagbitsApp:
        """Restore all default attachment limits without changing whether uploads are enabled."""
        self._upload_limits = None
        return self

    def uploads_enabled(self) -> bool:
        """Whether ``set_uploads`` turned uploads on."""
        return self._uploads

    def upload_limits(self) -> UploadLimits | None:
        """The caps ``set_uploads`` named; ``None`` leaves core's defaults to the gate."""
        return self._upload_limits

    # --- themes ------------------------------------------------------------------

    def add_theme(self, theme: Extension | str) -> RagbitsApp:
        """Make one more look wearable: a **theme**.

        ``theme`` is an installed theme's id — ``add_theme("ocean")`` builds it from its
        ``rb2.themes`` entry point — or a theme extension configured in code,
        ``add_theme(Extension("acme", theme=Theme(light=Palette(accent="#e4002b"))))``. Adding it
        serves its stylesheet; naming it is what puts it on screen — in the web channel's switcher
        (``set_themes(["acme", "acme-dark", "acme-system"])``) and, through the web channel's default
        or :meth:`set_console_theme`, in the admin console. Returns the app.
        """
        if isinstance(theme, str):
            from rb2.core.theme import load_theme

            theme = load_theme(theme)
        if not isinstance(theme, Extension) or theme.theme is None:
            raise TypeError("add_theme() takes an installed theme's id or an Extension with a theme part")
        validate_extension_id(theme.id)
        if theme.id in self._themes:
            raise ValueError(f"a theme {theme.id!r} was already added to this app")
        self._register_extension(theme)
        return self

    def themes(self) -> dict[str, Extension]:
        """Every theme this app added, by id."""
        return dict(self._themes)

    def set_console_theme(self, name: str | None) -> RagbitsApp:
        """Which theme the admin console wears for this project: an added theme's name,
        with the switcher's suffixes — ``"acme"``, ``"acme-dark"``, ``"acme-system"`` (follows the
        operator's OS). Unset, the console wears the web channel's default theme when that is an
        added one, and its own look otherwise; ``None`` restores that."""
        if name is not None:
            from rb2.core.theme import split_theme_name

            base, _ = split_theme_name(name)
            if base not in self._themes:
                added = ", ".join(sorted(self._themes)) or "none"
                raise ValueError(f"no theme {base!r} was added to this app (added: {added}); add it with add_theme()")
        self._console_theme = name
        return self

    def console_theme(self) -> str | None:
        """The theme name the console wears: :meth:`set_console_theme`'s, else the web channel's
        default theme. Whether that names an added theme is settled against the served set."""
        if self._console_theme is not None:
            return self._console_theme
        from rb2.web import WebChannel

        web = self._channels.get("web")
        return web.ui.default_theme if isinstance(web, WebChannel) else None

    # --- the admin console: the launcher's, linked from a channel ---------

    def set_console_url(self, url: str | None) -> RagbitsApp:
        """Where the deployment's admin console lives, for a channel to link to.

        The application's, not a channel's: the console is the launcher's, a surface of its own
        beside every channel, served by the same launcher at ``/admin/`` next to the app at ``/``.
        That is the default (:data:`DEFAULT_CONSOLE_URL`), relative so it holds behind any public
        URL; set an absolute URL only for a console served somewhere else. The web channel
        publishes it as ``/api/config["ui"]["console_url"]`` (the widget's *Admin console*
        workspace entry, offered only to a signed-in user the permissions extension reports as
        holding the admin scope).

        ``None`` publishes no link. Never read from the environment.
        """
        self._console_url = url or None
        return self

    def console_url(self) -> str | None:
        """What ``set_console_url`` named, :data:`DEFAULT_CONSOLE_URL` unless it was called;
        ``None`` when the application turned the link off."""
        return self._console_url

    def withhold_conversations(self) -> RagbitsApp:
        """Keep conversation content from the launcher console, for good.

        The host then serves the launcher no transcript, blob, conversation index — a shared
        location's included — or history-table row: those routes are not mounted, so they answer
        404 whatever token arrives. Analytics, reports, users and capabilities are still served.
        ``GET /api/console/feature-config`` publishes ``"console": {"conversations": "withheld"}``.

        There is no argument and no way back: nothing in the console or the environment can turn
        it off. Declare it to the launcher too (``[project] withhold_conversations = true``) so the
        console stops offering the permission to read conversations.
        """
        self._conversations_withheld = True
        return self

    def conversations_withheld(self) -> bool:
        """Whether :meth:`withhold_conversations` was called."""
        return self._conversations_withheld

    # --- epilogue ----------------------------------------------------------------------------

    def set_epilogue(
        self,
        *producers: EpilogueProducer,
        classify_inline: bool = False,
        budget_s: float = DEFAULT_EPILOGUE_BUDGET_S,
    ) -> RagbitsApp:
        """Post-turn follow-up event producers (see ``rb2.core.epilogue``).

        Once a turn commits, each producer is awaited with the finished turn's ``Epilogue`` and the
        AG-UI events it returns are appended to the same response stream, after the reply (e.g.
        ``annotations_card`` renders the write-time labels as a card). Opt-in: registering none leaves
        the persist path unchanged.

        ``classify_inline`` (default ``False``) tells the annotations extension where its after-phase
        classification runs. Leave it ``False`` and annotation stays on the off-path background task,
        so registering a follow-up that does not read labels costs nothing extra;
        ``Epilogue.annotations`` is then ``{}``. Set it ``True`` when a producer *renders* this turn's
        labels (``annotations_card``, a topic-shift notice): annotation runs inline (still
        cancellable) so its labels are on the ``Epilogue`` before the stream closes — at the cost of
        holding the response open for the classifier's latency.

        ``budget_s`` (default :data:`DEFAULT_EPILOGUE_BUDGET_S`) bounds the whole post-commit
        follow-up (the after-commit hooks, including any inline classify, plus all producers);
        whatever is unfinished when it elapses is dropped and the stream closes, so a slow producer
        can never hold the response open indefinitely.
        """
        self._epilogue = list(producers)
        self._epilogue_classify_inline = classify_inline
        self._epilogue_budget_s = budget_s
        return self

    def set_after_reply(self, *producers: AfterReplyProducer) -> RagbitsApp:
        """Producers of events a turn adds once its reply is complete (see ``rb2.core.after_reply``).

        Each is awaited with the completed reply as soon as the run ends, *beside* the turn's
        commit rather than after it, and the events it returns go on the still-open stream —
        suggested replies being the use it was made for. They are the turn's optional
        part: the writer's next message, or leaving, stops them. They share the epilogue budget.
        """
        self._after_reply = list(producers)
        return self

    # --- serve extensions --------------------------------------------------------------------

    def use(self, extension: Extension | ExtensionSource) -> RagbitsApp:
        """Replace one extension by id. Use :meth:`configure` for several entries at once.

        ``extension`` is an :class:`~rb2.core.extension.Extension` or an
        :class:`~rb2.core.extension.ExtensionSource` (a catalog such as ``connections()``), whose
        extension is produced here. It beats the entry-point default with the same id.
        """
        if not isinstance(extension, (Extension, ExtensionSource)):
            raise TypeError(f"use() takes a serve Extension or ExtensionSource, got {type(extension).__name__}")
        resolved = as_extension(extension)
        validate_extension_id(resolved.id)
        self._register_extension(resolved)
        return self

    def _register_extension(self, extension: Extension, *, channel: WebChannel | Extension | None = None) -> None:
        """Keep both lookups in sync when a later declaration replaces an extension."""
        self._extension_overrides[extension.id] = extension
        if extension.channel is None:
            self._channels.pop(extension.id, None)
        else:
            self._channels[extension.id] = extension if channel is None else channel
        if extension.theme is None:
            self._themes.pop(extension.id, None)
        else:
            self._themes[extension.id] = extension

    def disable(self, extension_id: str) -> RagbitsApp:
        """Turn one installed extension off for this app (see also ``RAGBITS_DISABLE_EXTENSIONS``,
        a comma-separated env list — the launcher's knob for the same thing)."""
        validate_extension_id(extension_id)
        self._disabled_extensions.add(extension_id)
        return self

    def configure(self, features: Iterable[FeatureEntry], *, debug: bool = False) -> RagbitsApp:
        """Apply a batch of feature declarations. An invalid entry leaves the app unchanged.

            app.configure(
                [
                    search(),
                    analytics() if settings.analytics else disabled("analytics"),
                    in_debug(google_sign_in(), debug=developer_sign_in()),
                ],
                debug=args.debug,
            )

        An :func:`in_debug` entry resolves to its ``debug`` side when ``debug`` is true and to its
        ``normal`` side otherwise; a :func:`disabled` entry turns that extension off; a
        :func:`behind_feature_flag` entry uses the extension and records its flag and default.
        """
        if not isinstance(debug, bool):
            raise TypeError("configure() debug must be a boolean")
        if isinstance(features, (str, bytes)) or not isinstance(features, Iterable):
            raise TypeError("features must be an iterable of feature entries")

        # Exhaust the iterable and resolve each source once before changing any registry.
        prepared: list[Extension | Disabled | FeatureFlagged] = []
        for index, entry in enumerate(features):
            chosen = (entry.debug if debug else entry.normal) if isinstance(entry, InDebug) else entry
            try:
                if isinstance(chosen, Disabled):
                    validate_extension_id(chosen.id)
                elif isinstance(chosen, FeatureFlagged):
                    validate_extension_id(chosen.extension.id)
                    refuse_unflaggable(chosen.extension)
                else:
                    chosen = as_extension(chosen)
                    validate_extension_id(chosen.id)
            except TypeError as exc:
                raise TypeError(f"features[{index}]: {exc}") from exc
            except ValueError as exc:
                raise ValueError(f"features[{index}]: {exc}") from exc
            prepared.append(chosen)

        for item in prepared:
            if isinstance(item, Disabled):
                self._disabled_extensions.add(item.id)
            elif isinstance(item, FeatureFlagged):
                self._register_extension(item.extension)
                self._feature_flags[item.extension.id] = item.default
            else:
                self._register_extension(item)
        return self

    def feature_flags(self) -> dict[str, bool]:
        """``{extension id: default}`` for every extension this app put behind a feature flag."""
        return dict(self._feature_flags)

    # --- the app config ----------------------------------------------------------------------

    def set_app_config(self, config: AppConfig) -> RagbitsApp:
        """Serve the project's app config: its editable fields become the console's App
        config page, and the fields it binds to ragbits's own settings are what ragbits reads for them.

            class Config(rb2.AppConfig):
                welcome_title: Annotated[str, rb2.Editable()] = "Hi there"

            config = Config()
            app.set_app_config(config)

        The values are the config's from the moment it is built; the server loads the console's
        values over them when it starts, and keeps them current while it runs.
        """
        if not isinstance(config, AppConfig):
            raise TypeError(f"set_app_config() takes a rb2.AppConfig instance, got {type(config).__name__}")
        from .app_config import app_config_extension

        self._app_config = config
        return self.use(app_config_extension(config))

    def app_config(self) -> AppConfig | None:
        """The app config :meth:`set_app_config` was given, or ``None``."""
        return self._app_config

    def _resolve_extensions(self) -> dict[str, Extension]:
        from .configuration import resolve_extensions

        return resolve_extensions(
            overrides=self._extension_overrides,
            disabled=self._disabled_extensions,
            discover=self._discover_extensions,
        )

    def inspect_features(self, frontend_manifest: str | Path | None = None) -> FeaturePlan:
        """Resolve and validate features without opening resources; optionally verify their UI bundle.

        Each function agent's framework must be declared by an installed adapter distribution. The
        check reads package metadata only, so no adapter module, SDK agent or factory is created.
        """
        from .configuration import ApplicationConfig

        config = ApplicationConfig.resolve(
            application=self, extensions=None, adapters=None, erase_usage="tombstone", classify_inline=False
        )
        # After configure hooks, which may declare agents of their own.
        validate_declared_frameworks(self.agents())
        runtime = config.build_runtime(self, rosters=rosters_for(self.agents()))
        return FeaturePlan.resolve(
            self, config.extensions, payloads=runtime.feature_config(), frontend_manifest=frontend_manifest
        )

    # --- serving ---------------------------------------------------------------------------

    def fastapi(
        self,
        *,
        adapters: dict[str, AgentAdapter] | None = None,
        db: Database | None = None,
        erase_usage: Literal["tombstone", "delete"] | None = None,
        memory_cipher: PayloadCipher | None = None,
        epilogue: list[EpilogueProducer] | None = None,
        classify_inline: bool | None = None,
        epilogue_budget_s: float | None = None,
        after_reply: list[AfterReplyProducer] | None = None,
        extensions: dict[str, Extension] | None = None,
        extra_routers: list[tuple[APIRouter, str]] | None = None,
        rosters: Mapping[str, ExtensionRoster] | None = None,
        cors_origins: Sequence[str] | None = None,
        db_factory: Callable[[], Database] | None = None,
        persistence_policy: PersistencePolicy | None = None,
        defer_title: bool | None = None,
        mounts: Sequence[Mount] | None = None,
        options: ServeOptions | None = None,
    ) -> FastAPI:
        """Build the HTTP host with explicit, statically checked options.

        An explicit adapter overrides the corresponding registration without building it.
        Other agents keep their registration order. An empty adapter map suppresses all agents.
        Optional routers, mounts, rosters and epilogue settings default to this application's
        declarations. An explicit empty collection replaces them. The database opens only at
        lifespan entry; passing both an open database and a factory is rejected at build time.
        Sign-in remains an identity extension configured through ``use()``.
        An omitted ``defer_title`` defers the first-turn title exactly when ``persistence_policy``
        is passed; an explicit ``True`` or ``False`` is kept as given.

        ``options`` carries the serving settings shared with :meth:`run` (``rb2.ServeOptions``).
        The direct keywords ``erase_usage``, ``cors_origins``, ``persistence_policy``,
        ``defer_title`` and ``memory_cipher`` take precedence over the same field on ``options``;
        left at ``None`` they defer to it. A setting set in neither keeps the server default.
        """
        from .app import build_fastapi_app
        from .options import resolve_serve_options

        if db is not None and db_factory is not None:
            raise ValueError("Pass either db or db_factory, not both")
        serving = resolve_serve_options(
            options,
            {
                "erase_usage": erase_usage,
                "cors_origins": cors_origins,
                "persistence_policy": persistence_policy,
                "defer_title": defer_title,
                "memory_cipher": memory_cipher,
            },
        )
        registry = dict(self._registry)
        if adapters is not None:
            if not adapters:
                registry.clear()
            for name, adapter in adapters.items():
                previous = registry.get(name)
                registry[name] = AdapterRegistration(name, adapter, previous.roster if previous else roster_from())
        # Let synchronous configure hooks see the effective agents on the original app.
        token = self._build_registry.set(registry)
        try:
            return build_fastapi_app(
                adapters=build_adapters_for(registry),
                rosters=rosters_for(registry) if rosters is None else rosters,
                db=db,
                db_factory=db_factory,
                extensions=extensions,
                extra_routers=list(self._routers) if extra_routers is None else extra_routers,
                mounts=self._mounts.resolve() if mounts is None else mounts,
                epilogue=list(self._epilogue) if epilogue is None else epilogue,
                classify_inline=self._epilogue_classify_inline if classify_inline is None else classify_inline,
                epilogue_budget_s=self._epilogue_budget_s if epilogue_budget_s is None else epilogue_budget_s,
                after_reply=list(self._after_reply) if after_reply is None else after_reply,
                **serving,
                _application=self,
            )
        finally:
            self._build_registry.reset(token)

    def run(
        self,
        host: str | None = None,
        port: int | None = None,
        uds: str | None = None,
        *,
        options: ServeOptions | None = None,
    ) -> None:
        """Serve with uvicorn — the ``app.run()`` entry point. Binds a unix socket instead of
        host/port when ``uds`` is passed or the launcher hands one down via ``AGUI_UDS``.

        ``options`` (``rb2.ServeOptions``) is passed to :meth:`fastapi` unchanged; its unset
        fields keep the server defaults.

            app.run(options=rb2.ServeOptions(erase_usage="delete"))
        """
        import uvicorn

        from rb2.core.config import serve_bind_kwargs, serve_shutdown_kwargs

        from .options import resolve_serve_options

        # Reject a wrong options object before binding a socket.
        resolve_serve_options(options, {})
        bind: dict[str, Any] = serve_bind_kwargs(host, port, uds)
        uvicorn.run(self.fastapi(options=options), **bind, **serve_shutdown_kwargs())


def create_app(*, discover_extensions: bool = True) -> RagbitsApp:
    """Build a :class:`RagbitsApp` — no agents and no channels until the main file adds them.

    By default every installed ``rb2.extensions`` factory runs at build and the app's declarations
    replace or disable entries by id. ``discover_extensions=False`` makes the extension set
    deterministic: only what the app declares (``use``, ``configure``, ``add_channel``,
    ``add_theme``, ``set_app_config``) is built, and no undeclared factory is loaded or called.
    ``disable()`` and ``RAGBITS_DISABLE_EXTENSIONS`` still remove declared ids, and
    ``fastapi(extensions=...)`` still pins an exact set either way.
    """
    return RagbitsApp(discover_extensions=discover_extensions)
