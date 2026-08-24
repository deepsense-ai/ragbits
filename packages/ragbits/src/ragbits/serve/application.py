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
    app.set_themes(["deepsense", "deepsense-dark", "default"], default="ragbits")

    app.run()
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rb2.auth import AuthConfig

from rb2.core.epilogue import DEFAULT_EPILOGUE_BUDGET_S, EpilogueProducer
from rb2.core.extension import Extension, RestPlacement, discover_extensions, normalize_extensions, roster_from
from rb2.core.registration import AgentFunction, AgentRegistration, build_adapters_for, rosters_for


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

    welcome_title: str | None = None
    welcome_message: str | None = None
    conversation_starters: list[str] = field(default_factory=list)
    themes: list[str] = field(default_factory=lambda: ["deepsense", "deepsense-dark", "default"])
    default_theme: str = "deepsense"
    uploads: bool = False

    def to_payload(self) -> dict[str, Any]:
        return {
            "welcome": {"title": self.welcome_title, "message": self.welcome_message},
            "conversation_starters": list(self.conversation_starters),
            "themes": {"available": list(self.themes), "default": self.default_theme},
            "supports_upload": self.uploads,
        }


class RagbitsApp:
    """Agents + UI config + the server that exposes both. Build with :func:`create_app`."""

    def __init__(self, ui: UIConfig | None = None) -> None:
        self.ui = ui or UIConfig()
        self._registry: dict[str, AgentRegistration] = {}
        self._auth_config: AuthConfig | None = None
        self._epilogue: list[EpilogueProducer] = []
        self._epilogue_classify_inline: bool = False
        self._epilogue_budget_s: float = DEFAULT_EPILOGUE_BUDGET_S
        self._frontend_dir: Path | None = None
        self._extension_overrides: dict[str, Extension] = {}
        self._disabled_extensions: set[str] = set()
        self._routers: list[tuple[Any, str]] = []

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
        ``rb2.auth.dependency.get_principal`` explicitly.
        """
        self._routers.append((router, prefix))
        return self

    def routers(self) -> list[tuple[Any, str]]:
        return list(self._routers)

    # --- agents ----------------------------------------------------------------------------

    def agent(
        self,
        fn: AgentFunction | None = None,
        *,
        name: str | None = None,
        framework: str = "pydantic_ai",
        extensions: Sequence[str] | None = None,
        rest: RestPlacement = "after",
    ) -> Any:
        """Register an agent function on this app (same contract as ``init_agent``, including the
        agent's extension roster — ``extensions=[...]`` / ``rest=`` — @nb/adr/0043).

        Usable bare (``@app.agent``) or with arguments (``@app.agent(name=..., framework=...)``).
        """

        def register(func: AgentFunction) -> AgentFunction:
            agent_name = name or func.__name__
            if agent_name in self._registry:
                raise ValueError(f"agent {agent_name!r} is already registered")
            self._registry[agent_name] = AgentRegistration(
                name=agent_name, framework=framework, fn=func, roster=roster_from(extensions, rest)
            )
            return func

        return register(fn) if fn is not None else register

    def agents(self) -> dict[str, AgentRegistration]:
        return dict(self._registry)

    # --- UI configuration ------------------------------------------------------------------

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

    def set_uploads(self, enabled: bool = True) -> RagbitsApp:
        """Whether the composer offers a file picker for uploading artifacts to the agent.

        Off by default. When on, ``GET /api/config`` reports ``supports_upload: true`` and the
        frontend shows the attach button; uploaded files ride the trailing user message as native
        AG-UI multimodal content (@nb/adr/0004, @nb/adr/0005).
        """
        self.ui.uploads = enabled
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

    # --- auth --------------------------------------------------------------------------------

    def set_auth(self, auth_config: AuthConfig) -> RagbitsApp:
        """Configure this app's auth explicitly, instead of ``build_fastapi_app``'s env-var
        autodetection (``GOOGLE_CLIENT_ID``/``GOOGLE_CLIENT_SECRET``/``BASE_URL``). Build the
        ``AuthConfig`` yourself, e.g.::

            from rb2.auth import AuthConfig, GoogleOAuth2Provider

            app.set_auth(AuthConfig(provider=GoogleOAuth2Provider, client_id=..., client_secret=...,
                                     redirect_uri=..., ggg_url=..., ggg_token=...))

        Apps that never call this keep today's env-var-only behavior unchanged.
        """
        self._auth_config = auth_config
        return self

    def auth_config(self) -> AuthConfig | None:
        """``set_auth``'s config, else the environment's (``rb2.auth.config.default_auth_config``)
        — resolved once here so the HTTP API and the web channel report the same answer."""
        if self._auth_config is None:
            from rb2.auth.config import default_auth_config

            self._auth_config = default_auth_config()
        return self._auth_config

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

    def disable(self, extension_id: str) -> RagbitsApp:
        """Turn one installed extension off for this app (see also ``RAGBITS_DISABLE_EXTENSIONS``,
        a comma-separated env list — the launcher's knob for the same thing)."""
        self._disabled_extensions.add(extension_id)
        return self

    def _resolve_extensions(self) -> dict[str, Extension]:
        import os

        resolved = discover_extensions()
        resolved.update(self._extension_overrides)
        env_disabled = {e.strip() for e in os.environ.get("RAGBITS_DISABLE_EXTENSIONS", "").split(",") if e.strip()}
        for ext_id in self._disabled_extensions | env_disabled:
            resolved.pop(ext_id, None)
        return normalize_extensions(resolved)

    # --- serving ---------------------------------------------------------------------------

    def fastapi(self, **overrides: Any) -> Any:
        """The FastAPI app serving this application's agents, UI config, and auth."""
        from .app import build_fastapi_app

        if self._registry:
            overrides.setdefault("adapters", build_adapters_for(self._registry))
            overrides.setdefault("rosters", rosters_for(self._registry))
        overrides.setdefault("auth_config", self.auth_config())
        if self._routers:
            overrides.setdefault("extra_routers", list(self._routers))
        if self._epilogue:
            overrides.setdefault("epilogue", self._epilogue)
            overrides.setdefault("classify_inline", self._epilogue_classify_inline)
            overrides.setdefault("epilogue_budget_s", self._epilogue_budget_s)
        if "extensions" not in overrides:
            overrides["extensions"] = self._resolve_extensions()
        else:
            overrides["extensions"] = normalize_extensions(overrides["extensions"])
        # Boot-time introspection: an extension that needs to validate against this app's
        # configuration gets the app itself, before any request is served. The web channel reads
        # its frontend dist, UI payload and auth config off the app here (``rb2.web``).
        for extension in overrides["extensions"].values():
            if extension.configure is not None:
                extension.configure(self)
        return build_fastapi_app(**overrides)

    def run(self, host: str | None = None, port: int | None = None, uds: str | None = None) -> None:
        """Serve with uvicorn — the ``app.run()`` entry point. Binds a unix socket instead of
        host/port when ``uds`` is passed or the launcher hands one down via ``AGUI_UDS``."""
        import uvicorn

        from rb2.core.config import serve_bind_kwargs

        uvicorn.run(self.fastapi(), **serve_bind_kwargs(host, port, uds))


def create_app(
    *,
    welcome_title: str | None = None,
    welcome_message: str | None = None,
    conversation_starters: list[str] | None = None,
    themes: list[str] | None = None,
    default_theme: str | None = None,
) -> RagbitsApp:
    """Build a :class:`RagbitsApp`. Everything is also settable later via the ``set_*`` methods."""
    app = RagbitsApp()
    if welcome_title is not None or welcome_message is not None:
        app.set_welcome(title=welcome_title, message=welcome_message)
    if conversation_starters is not None:
        app.set_conversation_starters(conversation_starters)
    if themes is not None:
        app.set_themes(themes, default=default_theme)
    elif default_theme is not None:
        app.set_themes(app.ui.themes, default=default_theme)
    return app
