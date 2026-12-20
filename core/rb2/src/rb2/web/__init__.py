"""``rb2.web`` — the web channel: the host app and the ``/api/config`` it boots on.

The :class:`~rb2.core.channel.Channel` the wheel ships. Installed with ``rb2`` but **off until
an application adds it** — ``app.add_channel(WebChannel()...)``; nothing discovers it, and no
environment variable configures it. It owns what a browser needs beyond the AG-UI endpoint:

- ``GET /api/config`` — what the chat UI boots on: the channel's UI payload, the application's
  upload policy, the ``features`` map (:meth:`~rb2.core.runtime.AgentRuntime.feature_config`),
  the enabled web surfaces (``ui.plugins``), optional wheel modules (``ui.modules``), added
  themes (``ui.themes.custom``) and the ``authentication`` block.
- ``GET /api/ui-modules/{id}/{digest}/{filename}`` — an enabled wheel module's public
  ``index.js`` and optional ``style.css``. The stock app loads these from its own origin.
- ``GET /api/themes/{id}.css`` — each added theme's generated stylesheet.
- the SPA mount — the dist the channel names, served same-origin behind every API route. No dist
  is what *headless* means: the same channel, ``/api/config`` still served.
- the host app itself: the stock chat SPA source ``ragbits-ui build`` composes extension UIs into,
  declared as ``Channel.app_dir`` (:mod:`rb2.web.host_app` — the copy the wheel carries under
  ``rb2/web/_app``, or the checkout's ``channels/web/apps/chat``).

``POST /agui`` is not here: AG-UI is the common interface every client consumes, served by
``rb2.serve.agui`` on every deployment whether or not a web channel was added — as are
``/api/conversations``, ``/blobs`` and ``/health``. The channel reaches the agent only through the
:class:`~rb2.core.runtime.AgentRuntime` it is handed — never ``app.state``::

    app.add_channel(WebChannel().set_frontend("dist/").set_title("Travel"))
    app.channel("web").set_conversation_starters(["Find me a flight to Tokyo"])

A bare ``build_fastapi_app`` caller installs the same object's extension:
``build_fastapi_app(extensions={"web": WebChannel().set_frontend("dist/").extension()})``.
"""

from __future__ import annotations

import copy
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from rb2.config import base_url
from rb2.core.artifacts import UploadLimits
from rb2.core.channel import Channel, ChannelDescription, ChannelEndpoint, ChannelFact, ChannelLink
from rb2.core.extension import Extension, Server
from rb2.core.registration import CONNECTIONS_FEATURE_KEY
from rb2.core.runtime import AgentRuntime
from rb2.core.theme import Theme, chat_stylesheet, split_theme_name, themes_of
from rb2.web.host_app import host_app_dir
from rb2.web.surface import WEB_CHANNEL_ID, WebSurface, runtime_modules, verify_ui_manifest, web_plugin_ids
from rb2.web.ui import UIConfig, _logo_url, _optional_text, _theme_cycle, _ui_strings

logger = logging.getLogger("serve")

_CONFIG_RESPONSE = {
    "customization": None,
    "user_settings": {"form": None},
    "supports_upload": False,
    "debug_mode": False,
    "conversation_history": True,  # history is server-side (agui_events)
    "show_usage": True,
}

# The server's own URL surface: an unmatched path under these prefixes is a typoed endpoint, never
# a client-side route, so the SPA fallback must not answer it with the app shell.
_API_PREFIXES = ("api", "agui", "blobs", "health")


class _SPAStaticFiles(StaticFiles):
    """Static files with the single-page-app fallback: an unknown extensionless path serves
    ``index.html`` (the client-side route belongs to the SPA), while a missing *file* — an asset
    with an extension, or anything under the API prefixes — stays a real 404 so a broken build or a
    typoed endpoint fails visibly instead of answering with the app shell."""

    @staticmethod
    def _is_spa_route(path: str) -> bool:
        return path.split("/", 1)[0] not in _API_PREFIXES and "." not in path.rsplit("/", 1)[-1]

    async def get_response(self, path: str, scope) -> Response:
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            # StaticFiles signals a missing file by *raising* (not returning) a 404.
            if exc.status_code == 404 and self._is_spa_route(path):
                return await self._shell(path)
            raise
        if response.status_code == 404 and self._is_spa_route(path):
            return await self._shell(path)
        return response

    async def _shell(self, path: str) -> Response:
        """``index.html`` for a client-side route — with a ``<base>`` when the route is nested.

        The build's asset URLs are relative (``./assets/…``) so one bundle serves at ``/`` and
        behind the launcher's ``/{project}/`` prefix alike; a deep link such as
        ``/conversation/{id}`` would resolve them against ``/conversation/`` and load nothing.
        ``<base href="../">`` (one step per nested segment) points the document back at the
        directory the shell is mounted in, whatever prefix sits in front of it — the SPA then reads
        its own base from ``document.baseURI``.
        """
        depth = path.rstrip("/").count("/") + (1 if path.endswith("/") else 0)
        if self.directory is None:
            raise RuntimeError("The web app needs a frontend directory to serve index.html")
        html = (Path(self.directory) / "index.html").read_text(encoding="utf-8")
        if depth:
            tag = f'<base href="{"../" * depth}">'
            html = html.replace("<head>", f"<head>{tag}", 1) if "<head>" in html else tag + html
        return HTMLResponse(html)


def resolve_frontend_dir(frontend_dir: str | Path | None) -> Path | None:
    """Validate a dist path at boot: a missing or unbuilt frontend fails loudly at startup naming
    the fix, instead of a bare 404 on first visit. ``None`` stays ``None`` (headless)."""
    if frontend_dir is None:
        return None
    frontend_dir = Path(frontend_dir)
    if not (frontend_dir / "index.html").is_file():
        raise ValueError(
            f"frontend_dir {str(frontend_dir)!r} has no index.html — build the frontend first "
            "(cd channels/web && npm install && npm run build --workspace=apps/chat)"
        )
    return frontend_dir


@dataclass
class WebChannel:
    """The web channel's configuration: what the application serves to a browser.

    ``frontend_dir`` is the dist — a built host app (a Vite ``dist/``) to serve as the SPA; ``None``
    is *headless*. Nothing fills it in from the environment: a launcher or an agent image that has
    a dist hands it to the main file, which names it here. ``ui`` is the payload served under
    ``/api/config["ui"]``.

    Every setter returns the channel, so it is configured in one chain and added to the app in
    another::

        app.add_channel(WebChannel().set_frontend(dist).set_welcome(title="Where to next?"))

    Sign-in is **not** here. The ``authentication`` block this channel serves is published by
    whichever extension contributes identity and read through
    :func:`rb2.core.identity.sign_in_description` — the channel renders it without
    knowing what an ``AuthConfig`` is, which is what lets a deployment swap sign-in without the web
    channel hearing about it. Uploads are not here either: whether the application takes
    attachments, and under which caps, is the application's (``RagbitsApp.set_uploads``),
    because the request gate judges every turn against it; this channel publishes it. Neither is
    the admin console: it is the launcher's, a surface beside every channel, and where it lives is
    the application's (``RagbitsApp.set_console_url``); this channel publishes the link.
    """

    frontend_dir: Path | None = None
    ui: UIConfig = field(default_factory=UIConfig)
    # The application's upload policy, read at `configure`: (enabled, caps). `None` when no
    # application configured this channel — a bare `build_fastapi_app` caller's, which publishes
    # uploads off.
    _uploads: tuple[bool, UploadLimits | None] | None = field(default=None, init=False, repr=False)
    # Where the application says the admin console lives, read at `configure`; `None` publishes no
    # console link.
    _console_url: str | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        # The setters below validate what they are given; a `UIConfig` was validated by its own
        # constructor, so only its type is left to check here.
        if not isinstance(self.ui, UIConfig):
            raise TypeError(f"ui must be a UIConfig, not {type(self.ui).__name__}")

    @property
    def id(self) -> str:
        """The extension id this channel is served under — ``web``."""
        return WEB_CHANNEL_ID

    # --- configuration (fluent) ------------------------------------------------------------------

    def set_frontend(self, dist: str | Path | None) -> WebChannel:
        """Serve a built host app (a Vite ``dist/`` directory) from this server, same-origin.

        ``None`` is headless — so a caller that only sometimes has a build passes what it has,
        inside a chain. Served, the directory is mounted as a single-page app behind every API route, so ``GET /``
        serves the chat UI from the same origin as ``/agui`` and ``/api/*`` — which is what makes
        cookie-based sign-in work without cross-origin cookie caveats.

        The path is validated at boot, not here: a missing build fails loudly at startup, naming
        the fix, instead of 404ing at first visit.
        """
        self.frontend_dir = Path(dist) if dist is not None else None
        return self

    def set_title(self, title: str | None) -> WebChannel:
        """What the chat header calls this deployment. Unset, it is the name the launcher serves
        this agent under — set it only to show something other than that."""
        self._ui_config().title = _optional_text(title, "title")
        return self

    def set_logo(self, url: str | None) -> WebChannel:
        """The product mark the host app shows beside the title. Any URL an ``<img>`` can load:
        absolute, a ``data:`` URI, or relative — resolved against this agent's root, so a file the
        application serves itself (``app.mount_static("/brand", "brand")`` → ``"brand/logo.svg"``)
        is found behind the launcher's prefix and from an embedded widget alike. ``None`` shows
        none. Never read from the environment: an application that wants a per-deployment mark
        passes what it reads, as it does for the dist."""
        self._ui_config().logo_url = _logo_url(url, "url")
        return self

    def set_welcome(self, title: str | None = None, message: str | None = None) -> WebChannel:
        """The empty-state header the frontend shows before the first message."""
        title = _optional_text(title, "title")
        message = _optional_text(message, "message")
        ui = self._ui_config()
        ui.welcome_title = title
        ui.welcome_message = message
        return self

    def set_conversation_starters(self, starters: Sequence[str]) -> WebChannel:
        """The clickable prompt chips under the welcome message. A sequence of nonempty strings —
        a single prompt still goes in a list, since a bare string would be split into characters."""
        self._ui_config().conversation_starters = _ui_strings(starters, "starters")
        return self

    def set_themes(self, themes: Sequence[str], *, default: str | None = None) -> WebChannel:
        """Which themes the frontend's switcher offers (and which one a fresh browser starts on).

        ``themes`` is a nonempty sequence of nonempty names; ``default`` must be one of them, and
        unset is the first. The same rules as ``UIConfig(themes=..., default_theme=...)``."""
        themes, chosen = _theme_cycle(themes, default, default_parameter="default")
        ui = self._ui_config()
        ui.themes = themes
        ui.default_theme = chosen
        return self

    def _ui_config(self) -> UIConfig:
        return self.ui

    # --- configure (core space): read the application that builds the server -----------------

    def configure(self, ragbits_app: Any) -> None:
        """Read the application's upload policy and console URL off the :class:`RagbitsApp` building
        this server — the settings this channel publishes but does not own. Called by
        ``RagbitsApp.fastapi()``; a bare ``build_fastapi_app`` caller configures the channel entirely
        through :func:`extension`, and publishes no console link."""
        self._uploads = (ragbits_app.uploads_enabled(), ragbits_app.upload_limits())
        self._console_url = ragbits_app.console_url()

    def ui_payload(self) -> dict[str, Any]:
        """``/api/config["ui"]`` before the derived ``plugins``: this channel's UI payload plus the
        application's upload policy (uploads off for a channel no application configured) and,
        when the application named one, its admin console."""
        payload = self.ui.to_payload()
        enabled, limits = self._uploads if self._uploads is not None else (False, None)
        payload["supports_upload"] = enabled
        if enabled:
            payload["upload_limits"] = (limits or UploadLimits()).to_payload()
        if self._console_url:
            payload["console_url"] = self._console_url
        return payload

    def extension(self) -> Extension:
        """This channel as the extension ``web`` — what :meth:`RagbitsApp.add_channel` installs, and
        what a bare ``build_fastapi_app`` caller passes. Built over this object, so a setter called
        after it is added still takes effect."""
        return Extension(WEB_CHANNEL_ID, server=Server(configure=self.configure), channel=self.channel())

    # --- the channel part ------------------------------------------------------------------------

    def channel(self) -> Channel:
        # app_dir: the host SPA source `ragbits-ui build` composes extension UIs into — declared
        # here, resolved by the build; see host_app.py for where it can be.
        return Channel(mount=self.mount, app_dir=host_app_dir(), describe=self.describe)

    async def describe(self, runtime: AgentRuntime) -> ChannelDescription:
        """This channel on the console's Channels page."""
        root = base_url().rstrip("/")
        ui = self.ui
        enabled, limits = self._uploads if self._uploads is not None else (False, None)
        uploads = f"on, up to {(limits or UploadLimits()).max_bytes // 2**20} MB a file" if enabled else "off"
        starters = len(ui.conversation_starters)
        problems = []
        if self.frontend_dir is not None and not (Path(self.frontend_dir) / "index.html").is_file():
            problems.append(f"The dist {str(self.frontend_dir)!r} has no index.html — build the host app first.")
        return ChannelDescription(
            title="Web",
            summary="The chat app in a browser, served same-origin with the API.",
            facts=(
                ChannelFact(
                    "Host app",
                    str(self.frontend_dir) if self.frontend_dir is not None else "headless — /api/config only",
                    "The dist the main file names on the channel (set_frontend).",
                ),
                ChannelFact("Title", ui.title, "Unset, the header shows the name the launcher serves the agent under."),
                ChannelFact(
                    "Logo",
                    "inline data: URI" if (ui.logo_url or "").startswith("data:") else ui.logo_url,
                    "Resolved against the agent's root when relative (set_logo).",
                ),
                ChannelFact("Welcome", ui.welcome_title),
                ChannelFact("Conversation starters", str(starters) if starters else None),
                ChannelFact("Themes", ", ".join(ui.themes) + f" (default {ui.default_theme})"),
                ChannelFact("Uploads", uploads, "The application's policy (RagbitsApp.set_uploads), published here."),
                ChannelFact(
                    "Console link", self._console_url, "The application's (RagbitsApp.set_console_url), published here."
                ),
            ),
            endpoints=(ChannelEndpoint("Config", f"{root}/api/config", "What the host app boots on."),),
            links=(ChannelLink("Open the app", f"{root}/"),) if self.frontend_dir is not None else (),
            problems=tuple(problems),
        )

    def mount(self, runtime: AgentRuntime, app: FastAPI) -> None:
        """Register ``/api/config`` on ``app``, then the SPA mount when a dist is
        configured — last, so every API route wins the match and only what none of them claim
        reaches the static app. Same-origin serving is the point: the UI, the OAuth2 callback's
        session cookie, and every credentialed fetch share one host."""
        frontend_dir = resolve_frontend_dir(self.frontend_dir)
        if frontend_dir is not None:
            # Each required surface needs a static registration or a compatible wheel module.
            verify_ui_manifest(frontend_dir, runtime.extensions)
        app.include_router(self.router(runtime))
        if frontend_dir is not None:
            app.mount("/", _SPAStaticFiles(directory=frontend_dir, html=True), name="frontend")

    def router(self, runtime: AgentRuntime) -> APIRouter:
        """The channel's API routes over ``runtime`` — mountable on any app, testable on none."""
        # Imported here, not at module level: importing ``rb2.serve.client_config`` runs the
        # ``rb2.serve`` package, whose application module names ``WebChannel`` at runtime, so a
        # top-level import would make ``import rb2.web`` re-enter this half-initialized module.
        from rb2.serve.client_config import client_config
        from rb2.serve.openapi_models import WEB_CONFIG_RESPONSES

        router = APIRouter()
        ui_plugins = web_plugin_ids(runtime.extensions)
        modules = runtime_modules(runtime.extensions)

        @router.get("/api/ui-modules/{name}/{digest}/{filename}")
        async def plugin_asset(name: str, digest: str, filename: str) -> Response:
            module = modules.get(name)
            if module is None or digest != module.digest or not await runtime.feature_enabled(name):
                raise StarletteHTTPException(status_code=404)
            if filename == "index.js":
                content, media = module.script, "text/javascript"
            elif filename == "style.css" and module.css:
                content, media = module.css, "text/css"
            else:
                raise StarletteHTTPException(status_code=404)
            return Response(
                content,
                media_type=media,
                headers={
                    "Cache-Control": "public, max-age=31536000, immutable",
                    "X-Content-Type-Options": "nosniff",
                },
            )

        ui_config = self.ui_payload()
        themes = themes_of(runtime.extensions)
        _check_theme_names(ui_config["themes"]["available"], themes)
        ui_config["themes"]["custom"] = {
            theme_id: {
                "label": theme.label or theme_id,
                "extends": theme.extends,
                "dark": theme.dark is not None,
                # Relative, resolved against the API root like `logo_url`, so it holds behind the
                # launcher's `/{agent}/` prefix and from an embedded widget alike.
                "stylesheet": f"api/themes/{theme_id}.css",
            }
            for theme_id, theme in themes.items()
        }
        sheets = {theme_id: chat_stylesheet(theme_id, theme) for theme_id, theme in themes.items()}

        @router.get("/api/themes/{theme_id}.css", response_class=PlainTextResponse)
        async def theme_stylesheet(theme_id: str) -> Response:
            # Public, like `/api/config`: the chat needs its look before anyone signs in.
            sheet = sheets.get(theme_id)
            if sheet is None:
                raise StarletteHTTPException(status_code=404, detail="no such theme")
            return Response(sheet, media_type="text/css", headers={"Cache-Control": "no-cache"})

        @router.get("/api/config", response_model=None, responses=WEB_CONFIG_RESPONSES)
        async def api_config(request: Request) -> dict:
            payload = copy.deepcopy(_CONFIG_RESPONSE)
            common = await client_config(request.app, runtime)
            payload.update(common)
            features = common["features"]
            # Catalog only (no per-user status) — this endpoint is unauthenticated and boot-time;
            # the frontend gets each user's connected state from GET /api/connections. The catalog
            # is the connections extension's feature payload (`features.connections.available`),
            # mirrored to the top-level key the shipped frontend reads.
            payload[CONNECTIONS_FEATURE_KEY] = {
                "available": list(features.get(CONNECTIONS_FEATURE_KEY, {}).get("available", []))
            }
            payload["ui"] = copy.deepcopy(ui_config)
            # The application's upload policy rides the ui payload; mirror it to the top-level
            # flag the frontend config reader already consumes.
            payload["supports_upload"] = bool(ui_config["supports_upload"])
            # Installed extensions announce themselves: key presence under `features` is how the
            # frontend learns a feature is on. `ui.plugins` is derived — the ids of enabled
            # extensions that ship either a bundled or a runtime web surface.
            payload["features"] = features
            active = [name for name in ui_plugins if features.get(name, {}).get("enabled") is not False]
            payload["ui"]["plugins"] = active
            if modules:
                payload["ui"]["modules"] = {
                    name: {"apiVersion": 1, "digest": module.digest, "css": bool(module.css)}
                    for name, module in modules.items()
                    if name in active
                }
            return payload

        return router


def _check_theme_names(names: Sequence[str], themes: dict[str, Theme]) -> None:
    """A switcher name for an added theme's dark half needs that half: ``acme-dark`` with no
    ``Theme(dark=...)`` would wear the light tokens over the base's dark look. Names that are not an
    added theme are the bundle's own stylesheets, as they always were, and pass unchecked."""
    for name in names:
        base, scheme = split_theme_name(name)
        theme = themes.get(base)
        if theme is not None and scheme not in theme.schemes():
            raise ValueError(f"the web channel offers theme {name!r}, but theme {base!r} has no dark half")


__all__ = [
    "CONNECTIONS_FEATURE_KEY",
    "WEB_CHANNEL_ID",
    "UIConfig",
    "WebChannel",
    "WebSurface",
    "resolve_frontend_dir",
]
