"""The application object: ``rb2.create_app()`` — agents plus the UI the server tells the
frontend to render.

This is the primary way to build a ragbits server. The app owns its own agent registry (no
process-global state) and the UI configuration that the frontend reads from ``GET /api/config``:
the welcome header, the conversation starters, and which themes the theme switcher offers.
(Which frontend plugins are enabled is not configured here — it is derived from the installed
extensions that ship UI; see ``rb2.core.extension``. The UI itself is the web channel's,
``rb2.web``, which reads this app's settings at build.)

    import rb2

    app = rb2.create_app()

    @app.agent(name="flight_search")
    async def flight_search(user_input, agui_history, agent_history, user_context, settings):
        ...yield framework-native events...

    app.set_welcome(title="Where to next?", message="Ask about flights and fares.")
    app.set_conversation_starters(["Find me a flight to Tokyo", "Plan a weekend in Rome"])
    app.set_themes(["deepsense", "deepsense-dark", "deepsense-system", "default"], default="ragbits")

    app.run()
"""

from __future__ import annotations

import copy
import os
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, overload

from rb2.core.artifacts import UploadLimits
from rb2.core.config import BackgroundTask, BackgroundTasks, TaskWork
from rb2.core.epilogue import DEFAULT_EPILOGUE_BUDGET_S, EpilogueProducer
from rb2.core.extension import Extension, RestPlacement
from rb2.core.feature_flags import refuse_unflaggable
from rb2.core.registration import AgentFunction, AgentRegistration, build_adapters_for, register_agent, rosters_for

from .mounts import LifespanFactory, Mount, MountRegistry, StaticSite

if TYPE_CHECKING:
    from fastapi import APIRouter, FastAPI
    from rb2.db import Database

    from rb2.core.adapter import AgentAdapter
    from rb2.core.extension import ExtensionRoster
    from rb2.core.persistence import PersistencePolicy
    from rb2.history.memory_journal import PayloadCipher

    from .feature_plan import FeaturePlan


def display_name(registered: str | None) -> str | None:
    """A registered name as a header should read it: ``trip-concierge`` → ``Trip concierge project``.

    Applied only to the name an agent is *published under*, never to a title an app set for itself:
    a deployment that named itself has already decided how it wants to be read, and appending to
    that would be second-guessing it.

    Note for the vocabulary (``launcher/CONTEXT.md``): the glossary's word for a registered
    deployment is **agent**, and lists "project" under its _Avoid_ line. The header says "project"
    at the maintainer's request — user-facing copy, deliberately chosen — and this is the one place
    to change it if the glossary should win.
    """
    if not registered:
        return None
    words = registered.replace("_", " ").replace("-", " ").strip()
    if not words:
        return None
    return f"{words[0].upper()}{words[1:]} project"


@dataclass
class UIConfig:
    """What the frontend renders around the conversation — served verbatim as ``/api/config.ui``.

    ``conversation_starters`` left empty means the frontend keeps its own defaults (the demo
    scenario chips); ``themes`` is the switcher's cycle order and ``default_theme`` what a fresh
    browser starts on.

    The shipped set leads with ``ragbits`` (the product look) and its dark half, then keeps
    ``default`` — the protocol-console theme — as the third stop in the cycle. A name here is
    only a promise that the frontend bundle carries a matching stylesheet; the server never
    validates it beyond ``default_theme`` being one of ``themes``.
    """

    #: What the chat header calls this deployment. Left unset, the frontend shows the name the
    #: launcher publishes the agent under (``rb2.config.served_as``) — the project's own name,
    #: which is what a reader needs when one origin serves five of them. Set it to override that
    #: with a display name of the app's choosing.
    title: str | None = None
    welcome_title: str | None = None
    welcome_message: str | None = None
    conversation_starters: list[str] = field(default_factory=list)
    themes: list[str] = field(default_factory=lambda: ["deepsense", "deepsense-dark", "deepsense-system", "default"])
    default_theme: str = "deepsense"
    uploads: bool = False
    # The application's attachment caps (ADR 0102); ``None`` publishes core's defaults.
    upload_limits: UploadLimits | None = None
    # Where the deployment's admin console lives (ADR 0142). ``None`` defers to the launcher, which
    # hands a supervised project its console's URL as ``RAGBITS_CONSOLE_URL``; with neither, nothing
    # is published and the widget offers no console link.
    console_url: str | None = None

    def to_payload(self) -> dict[str, Any]:
        from rb2.config import served_as

        payload = {
            # Resolved here rather than at construction: the launcher sets `BASE_URL` in the
            # environment the app is *served* in, which an app built at import time cannot read.
            "title": self.title or display_name(served_as()),
            "welcome": {"title": self.welcome_title, "message": self.welcome_message},
            "conversation_starters": list(self.conversation_starters),
            "themes": {"available": list(self.themes), "default": self.default_theme},
            "supports_upload": self.uploads,
        }
        if self.uploads:
            payload["upload_limits"] = (self.upload_limits or UploadLimits()).to_payload()
        if console_url := self.console_url or os.getenv("RAGBITS_CONSOLE_URL", "").strip():
            payload["console_url"] = console_url
        return payload


_EXTENSION_ID = re.compile(r"[a-z][a-z0-9_]*")


@dataclass(frozen=True)
class Disabled:
    """A ``configure`` entry that turns one installed extension off — ``disable(id)`` in a list."""

    id: str


@dataclass(frozen=True)
class FeatureFlagged:
    """A ``configure`` entry that uses ``extension`` behind a runtime feature flag (ADR 0158)."""

    extension: Extension
    default: bool = True


@dataclass(frozen=True)
class InDebug:
    """A ``configure`` entry that is ``normal`` unless the app is configured in debug mode."""

    normal: Extension | Disabled | FeatureFlagged
    debug: Extension | Disabled | FeatureFlagged


#: One entry of the list :meth:`RagbitsApp.configure` takes.
FeatureEntry = Extension | Disabled | FeatureFlagged | InDebug


def disabled(extension_id: str) -> Disabled:
    """Turn the installed extension ``extension_id`` off from a ``configure`` list."""
    return Disabled(extension_id)


def behind_feature_flag(extension: Extension, *, default: bool = True) -> FeatureFlagged:
    """Use ``extension`` from a ``configure`` list behind a feature flag an operator can switch from
    the launcher console at runtime (ADR 0158); ``default`` is its state until someone does.

    Switched off, its routes answer 404, its hooks and capability sit out every turn, and
    ``/api/config`` publishes ``features[id]`` as ``{"enabled": false}``. Its schema, erase hooks,
    ``configure`` and lifespan keep running. An extension contributing ``identity``, ``access``,
    ``scope_source`` or a channel cannot be flagged — ``configure`` refuses it.
    """
    if not isinstance(extension, Extension):
        raise TypeError(f"behind_feature_flag() takes a serve Extension, got {type(extension).__name__}")
    return FeatureFlagged(extension, default)


def in_debug(normal: Extension | Disabled | FeatureFlagged, *, debug: Extension | Disabled | FeatureFlagged) -> InDebug:
    """Use ``normal``, or ``debug`` in its place when ``configure`` runs with ``debug=True``."""
    return InDebug(normal, debug)


class RagbitsApp:
    """Agents + UI config + the server that exposes both. Build with :func:`create_app`."""

    def __init__(self, ui: UIConfig | None = None) -> None:
        self.ui = ui or UIConfig()
        self._registry: dict[str, AgentRegistration] = {}
        self._epilogue: list[EpilogueProducer] = []
        self._epilogue_classify_inline: bool = False
        self._epilogue_budget_s: float = DEFAULT_EPILOGUE_BUDGET_S
        self._frontend_dir: Path | None = None
        self._extension_overrides: dict[str, Extension] = {}
        self._disabled_extensions: set[str] = set()
        self._routers: list[tuple[Any, str]] = []
        self._mounts = MountRegistry()
        self._declarations: dict[str, dict[str, Any]] = {}
        self._feature_flags: dict[str, bool] = {}
        self._background = BackgroundTasks()

    # --- the application's own HTTP surface --------------------------------------------------

    def use_router(self, router: Any, *, prefix: str = "") -> RagbitsApp:
        """Serve an application's own ``APIRouter`` alongside ragbits's endpoints.

        The counterpart to ``Extension.routers`` (``rb2.core.extension``), for the other owner:
        an *extension* is installed and discovered, this is the application's own surface, declared
        by the application. A served app is usually more than a chat — a real ragbits v1 deployment
        carries saved questions, scheduled tasks and a tools catalog next to it — and without this
        there is no supported way to keep them.

        Routers are included **after** every ragbits route, so a path ragbits already owns is a
        conflict rather than a silent override, and ``build_fastapi_app`` refuses to build the app
        naming it. Pass ``prefix`` to move a colliding router out of the way.

        Ragbits does not touch the routes' dependencies: whatever identity a route asked for is what
        it gets. To read ragbits's authenticated principal, depend on
        ``rb2.serve.identity.get_principal`` explicitly.
        """
        self._routers.append((router, prefix))
        return self

    def routers(self) -> list[tuple[Any, str]]:
        return list(self._routers)

    # --- the application's mounts (ADR 0111) -----------------------------------------------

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
        ``set_frontend``: a ``required`` site that is missing fails the boot naming the path; with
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
        handler: AgentFunction,
        name: str | None = None,
        framework: str = "pydantic_ai",
        extensions: Sequence[str] | None = None,
        rest: RestPlacement = "after",
    ) -> RagbitsApp: ...

    @overload
    def agent(
        self,
        fn: AgentFunction | None = None,
        *,
        handler: None = None,
        name: str | None = None,
        framework: str = "pydantic_ai",
        extensions: Sequence[str] | None = None,
        rest: RestPlacement = "after",
    ) -> Any: ...

    def agent(
        self,
        fn: AgentFunction | None = None,
        *,
        handler: AgentFunction | None = None,
        name: str | None = None,
        framework: str = "pydantic_ai",
        extensions: Sequence[str] | None = None,
        rest: RestPlacement = "after",
    ) -> Any:
        """Register an agent function on this app (same contract as ``init_agent``, including the
        agent's extension roster — ``extensions=[...]`` / ``rest=`` — ADR 0038).

        Usable bare (``@app.agent``) or with arguments (``@app.agent(name=..., framework=...)``).
        Without a decorator, ``handler=`` registers the function and returns the app, so it chains
        with the other setters::

            rb2.create_app().agent(name="travel", handler=travel).set_title("Travel")
        """
        if handler is not None:
            if fn is not None:
                raise TypeError("agent() takes the function either positionally or as handler=, not both")
            register_agent(self._registry, handler, name=name, framework=framework, extensions=extensions, rest=rest)
            return self
        return register_agent(self._registry, fn, name=name, framework=framework, extensions=extensions, rest=rest)

    def agents(self) -> dict[str, AgentRegistration]:
        return dict(self._registry)

    # --- background tasks (ADR 0162) ----------------------------------------------------------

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

    # --- UI configuration ------------------------------------------------------------------

    def set_title(self, title: str | None) -> RagbitsApp:
        """What the chat header calls this deployment. Unset, it is the name the launcher serves
        this agent under — set it only to show something other than that."""
        self.ui.title = title
        return self

    def set_welcome(self, title: str | None = None, message: str | None = None) -> RagbitsApp:
        """The empty-state header the frontend shows before the first message."""
        self.ui.welcome_title = title
        self.ui.welcome_message = message
        return self

    def set_conversation_starters(self, starters: list[str]) -> RagbitsApp:
        """The clickable prompt chips under the welcome message."""
        self.ui.conversation_starters = list(starters)
        return self

    def set_themes(self, themes: list[str], *, default: str | None = None) -> RagbitsApp:
        """Which themes the frontend's switcher offers (and which one a fresh browser starts on)."""
        if not themes:
            raise ValueError("at least one theme is required")
        self.ui.themes = list(themes)
        self.ui.default_theme = default if default is not None else themes[0]
        if self.ui.default_theme not in self.ui.themes:
            raise ValueError(f"default theme {self.ui.default_theme!r} is not in {self.ui.themes!r}")
        return self

    def set_console_url(self, url: str | None) -> RagbitsApp:
        """Where the widget's *Admin console* workspace entry links (ADR 0142).

        An override: a project the launcher supervises is handed its console's URL
        (``RAGBITS_CONSOLE_URL``) and needs no call. Relative to the API origin or absolute; ``None``
        restores the launcher's answer. The link is offered only to a signed-in user the
        permissions extension reports as holding the admin scope — the console then signs them in
        on its own terms.
        """
        self.ui.console_url = url or None
        return self

    def set_uploads(
        self,
        enabled: bool = True,
        *,
        max_bytes: int | None = None,
        max_count: int | None = None,
        max_total_bytes: int | None = None,
        allowed_mime_types: Sequence[str] | None = None,
    ) -> RagbitsApp:
        """Whether the composer offers a file picker for uploading artifacts to the agent, and
        under which limits.

        Off by default. When on, ``GET /api/config`` reports ``supports_upload: true`` and the
        frontend shows the attach button; uploaded files ride the trailing user message as native
        AG-UI multimodal content (ADR 0011, ADR 0005).

        The keyword arguments are the application's attachment caps (ADR 0102): the request gate
        refuses what exceeds them and ``ui.upload_limits`` publishes them so the composer refuses
        the same thing first. Each one falls back to core's default; passing none of them leaves
        limits set earlier untouched, so an adapter that merely turns uploads on
        (``serve_chat_interface``) never resets what the application configured.
        """
        self.ui.uploads = enabled
        given = {
            name: value
            for name, value in (
                ("max_bytes", max_bytes),
                ("max_count", max_count),
                ("max_total_bytes", max_total_bytes),
                ("allowed_mime_types", tuple(allowed_mime_types) if allowed_mime_types is not None else None),
            )
            if value is not None
        }
        if given:
            self.ui.upload_limits = UploadLimits(**given)
        return self

    def set_frontend(self, dist: str | Path) -> RagbitsApp:
        """Serve a built frontend (a Vite ``dist/`` directory) from this server, same-origin.

        Off by default: apps that never call this serve the API surface only, and the UI runs
        wherever it likes (the Vite dev server, a CDN) talking to this server cross-origin. Calling
        it mounts the directory as a single-page app behind every API route, so ``GET /`` serves the
        chat UI from the same origin as ``/agui`` and ``/api/*`` — which is what makes cookie-based
        sign-in work without cross-origin cookie caveats: the session cookie set by the OAuth2
        callback and every credentialed fetch share one host.

        The path is validated at boot (``fastapi()``), not here — same policy as connections: a
        missing build fails loudly at startup, naming the fix, instead of 404ing at first visit.
        """
        self._frontend_dir = Path(dist)
        return self

    def frontend_dir(self) -> Path | None:
        """The dist the web channel serves: ``set_frontend``'s, else one the environment hands
        down (``RAGBITS_FRONTEND_DIST``, set by the launcher when it starts an agent) so a
        scaffolded agent chats out of the box instead of 404ing at ``/``; ``None`` is headless."""
        if self._frontend_dir is not None:
            return self._frontend_dir
        from rb2.core.config import default_frontend_dir

        return default_frontend_dir()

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

    # --- serve extensions --------------------------------------------------------------------

    def use(self, extension: Extension) -> RagbitsApp:
        """Register (or override) a serve extension explicitly.

        Zero-config features turn on simply by being installed (``rb2.extensions`` entry-point
        discovery at :meth:`fastapi` build time) — this is for the parameterized ones: a feature
        package exports a config helper returning an :class:`~rb2.core.extension.Extension`,
        which the app hands over generically::

            from rb2.feedback import feedback
            app.use(feedback(categories=[...]))

        A ``use()``-provided extension beats the entry-point default with the same id.
        """
        if not isinstance(extension, Extension):
            raise TypeError(f"use() takes a serve Extension, got {type(extension).__name__}")
        self._extension_overrides[extension.id] = extension
        return self

    def declare(self, extension_id: str, **options: Any) -> RagbitsApp:
        """Supply options to an extension that consumes ``declaration()`` in ``configure``.

        This records application configuration; it does not itself enable a feature, remove its
        routes, or apply the options. The extension owns those decisions. Extensions may instead
        use their typed factory with ``use()`` or a package-specific registration helper (for
        example, ``rb2.settings.register(app, form=...)``). Consult that feature's API rather
        than assuming every installed extension consumes declarations.

        A declaration for an extension that is not installed, or that this app disabled, fails
        the build naming it: a main file that declares a feature means to configure it.
        """
        if not _EXTENSION_ID.fullmatch(extension_id):
            raise ValueError(f"invalid extension id {extension_id!r}: expected [a-z][a-z0-9_]*")
        self._declarations[extension_id] = copy.deepcopy(options)
        return self

    def declaration(self, extension_id: str) -> Mapping[str, Any] | None:
        """What the main file declared for ``extension_id`` — read by the extension's
        ``configure(app)`` at build; ``None`` when it declared nothing. The extension decides
        whether absence means defaults or an inert feature."""
        found = self._declarations.get(extension_id)
        return copy.deepcopy(found) if found is not None else None

    def declarations(self) -> dict[str, Mapping[str, Any]]:
        return copy.deepcopy(self._declarations)

    def disable(self, extension_id: str) -> RagbitsApp:
        """Turn one installed extension off for this app (see also ``RAGBITS_DISABLE_EXTENSIONS``,
        a comma-separated env list — the launcher's knob for the same thing)."""
        self._disabled_extensions.add(extension_id)
        return self

    def configure(self, features: Iterable[FeatureEntry], *, debug: bool = False) -> RagbitsApp:
        """Compose the app's extensions from one list — ``use()`` and ``disable()`` per entry.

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
        for entry in features:
            chosen = (entry.debug if debug else entry.normal) if isinstance(entry, InDebug) else entry
            if isinstance(chosen, Disabled):
                self.disable(chosen.id)
            elif isinstance(chosen, FeatureFlagged):
                refuse_unflaggable(chosen.extension)
                self.use(chosen.extension)
                self._feature_flags[chosen.extension.id] = chosen.default
            else:
                self.use(chosen)
        return self

    def feature_flags(self) -> dict[str, bool]:
        """``{extension id: default}`` for every extension this app put behind a feature flag."""
        return dict(self._feature_flags)

    def _resolve_extensions(self) -> dict[str, Extension]:
        from .configuration import resolve_extensions

        return resolve_extensions(overrides=self._extension_overrides, disabled=self._disabled_extensions)

    def inspect_features(self, frontend_manifest: str | Path | None = None) -> FeaturePlan:
        """Resolve and validate features without opening resources; optionally verify their UI bundle."""
        from .configuration import ApplicationConfig
        from .feature_plan import FeaturePlan

        config = ApplicationConfig.resolve(
            application=self, extensions=None, adapters={}, erase_usage="tombstone", classify_inline=False
        )
        plan = FeaturePlan.resolve(self, config.extensions)
        if frontend_manifest is not None:
            plan = plan.validate_frontend(frontend_manifest)
        return plan

    # --- serving ---------------------------------------------------------------------------

    def fastapi(
        self,
        *,
        adapters: dict[str, AgentAdapter] | None = None,
        db: Database | None = None,
        erase_usage: Literal["tombstone", "delete"] = "tombstone",
        memory_cipher: PayloadCipher | None = None,
        epilogue: list[EpilogueProducer] | None = None,
        classify_inline: bool | None = None,
        epilogue_budget_s: float | None = None,
        extensions: dict[str, Extension] | None = None,
        extra_routers: list[tuple[APIRouter, str]] | None = None,
        rosters: Mapping[str, ExtensionRoster] | None = None,
        cors_origins: Sequence[str] | None = None,
        db_factory: Callable[[], Database] | None = None,
        persistence_policy: PersistencePolicy | None = None,
        defer_title: bool = False,
        mounts: Sequence[Mount] | None = None,
    ) -> FastAPI:
        """Build the HTTP host with explicit, statically checked options.

        Optional routers, mounts, rosters and epilogue settings default to this application's
        declarations. An explicit empty collection replaces them. The database opens only at
        lifespan entry; passing both an open database and a factory is rejected at build time.
        Sign-in remains an identity extension configured through ``use()``.
        """
        from .app import build_fastapi_app

        if db is not None and db_factory is not None:
            raise ValueError("Pass either db or db_factory, not both")
        return build_fastapi_app(
            adapters=build_adapters_for(self._registry) if adapters is None else adapters,
            rosters=rosters_for(self._registry) if rosters is None else rosters,
            db=db,
            db_factory=db_factory,
            erase_usage=erase_usage,
            memory_cipher=memory_cipher,
            extensions=extensions,
            extra_routers=list(self._routers) if extra_routers is None else extra_routers,
            mounts=self._mounts.resolve() if mounts is None else mounts,
            epilogue=list(self._epilogue) if epilogue is None else epilogue,
            classify_inline=self._epilogue_classify_inline if classify_inline is None else classify_inline,
            epilogue_budget_s=self._epilogue_budget_s if epilogue_budget_s is None else epilogue_budget_s,
            cors_origins=cors_origins,
            persistence_policy=persistence_policy,
            defer_title=defer_title,
            _application=self,
        )

    def run(self, host: str | None = None, port: int | None = None, uds: str | None = None) -> None:
        """Serve with uvicorn — the ``app.run()`` entry point. Binds a unix socket instead of
        host/port when ``uds`` is passed or the launcher hands one down via ``AGUI_UDS``."""
        import uvicorn

        from rb2.core.config import serve_bind_kwargs, serve_shutdown_kwargs

        bind: dict[str, Any] = serve_bind_kwargs(host, port, uds)
        uvicorn.run(self.fastapi(), **bind, **serve_shutdown_kwargs())


def create_app(
    *,
    title: str | None = None,
    welcome_title: str | None = None,
    welcome_message: str | None = None,
    conversation_starters: list[str] | None = None,
    themes: list[str] | None = None,
    default_theme: str | None = None,
) -> RagbitsApp:
    """Build a :class:`RagbitsApp`. Everything is also settable later via the ``set_*`` methods."""
    app = RagbitsApp()
    if title is not None:
        app.set_title(title)
    if welcome_title is not None or welcome_message is not None:
        app.set_welcome(title=welcome_title, message=welcome_message)
    if conversation_starters is not None:
        app.set_conversation_starters(conversation_starters)
    if themes is not None:
        app.set_themes(themes, default=default_theme)
    elif default_theme is not None:
        app.set_themes(app.ui.themes, default=default_theme)
    return app
