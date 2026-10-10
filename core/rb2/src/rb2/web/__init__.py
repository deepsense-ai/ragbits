"""``rb2.web`` — the web channel: the chat SPA, ``/agui`` and ``/api/config`` (ADR 0034).

The first :class:`~rb2.core.channel.Channel` and the one the wheel ships, declared under the
``rb2.extensions`` entry point as the extension ``web`` and on by default. It owns everything
that assumed a browser before the channel seam existed:

- ``POST /agui`` — the ``RunAgentInput`` parse, the body cap, and the AG-UI→SSE encoding of the
  typed events :meth:`~rb2.core.runtime.AgentRuntime.run_turn` yields. Client disconnect is
  *this channel's* trigger for ``TurnHandle.cancel()``; the ``conversation_busy`` and
  ``internal_error`` ``RUN_ERROR`` frames the frontend has always read are rendered here from the
  seam's typed outcomes, so the wire is unchanged.
- ``GET /api/config`` — what the chat UI boots on: the app's UI payload, the ``features`` map
  (:meth:`~rb2.core.runtime.AgentRuntime.feature_config`), the derived ``ui.plugins``, and the
  ``authentication`` block.
- the SPA mount — a built dist served same-origin behind every API route, **only when a dist is
  present**. No dist is what *headless* means: the same channel, AG-UI still served over HTTP.
- the host app itself: the stock chat SPA source ``ragbits-ui build`` composes extension UIs into,
  declared as ``Channel.app_dir`` (:mod:`rb2.web.host_app` — the copy the wheel carries under
  ``rb2/web/_app``, or the checkout's ``channels/web/apps/chat``).

``/api/conversations``, ``/blobs`` and ``/health`` are not here: they are the HTTP API over the
runtime (``rb2.serve``), reachable by any deployment. The channel reaches the agent only through
the :class:`~rb2.core.runtime.AgentRuntime` it is handed — never ``app.state``.

Configured by the application that builds the server (``RagbitsApp.set_frontend`` / the UI
setters / ``set_auth``, read at ``configure`` time) or directly::

    from rb2.web import extension as web
    build_fastapi_app(extensions={"web": web(frontend_dir="dist/")})
"""

from __future__ import annotations

import asyncio
import copy
import logging
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ag_ui.core import RunAgentInput, RunErrorEvent
from ag_ui.encoder import EventEncoder
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from rb2.core.channel import Channel
from rb2.core.config import default_frontend_dir, max_request_bytes, sse_heartbeat_s, turns_per_hour
from rb2.core.extension import Extension
from rb2.core.principal import Principal
from rb2.core.runtime import AgentRuntime, ConversationBusy
from rb2.serve.identity import get_principal, sign_in_description
from rb2.serve.limits import FixedWindowLimit, enforce_cap, principal_key
from rb2.web.host_app import host_app_dir
from rb2.web.surface import WEB_CHANNEL_ID, WebSurface, verify_ui_manifest, web_plugin_ids

logger = logging.getLogger("serve")

#: The ``features`` key (and the mirrored top-level ``/api/config`` key) the shipped frontend reads
#: the connection catalog from — the ``rb2-connections`` extension's id. Named here, where it is
#: read, and imported by that extension as its ``EXTENSION_ID`` so the two halves cannot drift
#: (the same pattern as ``rb2.core.registration.SETTINGS_EXTRA_KEY``).
CONNECTIONS_FEATURE_KEY = "connections"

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
        html = (Path(self.directory) / "index.html").read_text(encoding="utf-8")  # type: ignore[arg-type]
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


#: The frame written while a turn is silent — an SSE *comment*, not an event: every SSE parser
#: (the frontend's included) drops a ``:``-prefixed line unread, and the event log — a pure fold of
#: real events — never hears of it. Its only audience is each hop's idle-timeout counter, which
#: reads any bytes at all as "this response is alive".
SSE_KEEP_ALIVE = ": keep-alive\n\n"


async def relay_turn(
    runtime: AgentRuntime, payload: RunAgentInput, principal: Principal, *, channel: str = WEB_CHANNEL_ID
) -> AsyncIterator[str]:
    """Encode one turn's typed events as SSE frames for the client — the web channel's half of
    the seam (ADR 0034): AG-UI→SSE is this channel's business, the turn is the runtime's.

    The agent run lives on the runtime's producer task and reaches this generator only through
    the handle. That decoupling is what makes "stop" actually stop the agent (ADR 0013):
    the UI's stop just aborts the browser fetch, so the *only* backend signal is the disconnect,
    on which Starlette cancels *this* generator inside an anyio cancel scope that re-delivers
    cancellation on every ``await``. An SDK's own teardown ``await`` (e.g. terminating the Claude
    CLI subprocess) run on this call stack would be re-cancelled before it completes, and the
    process would linger, burning tokens. ``handle.cancel()`` is a plain one-shot cancellation of
    the producer, whose teardown/persist awaits run to completion.
    """
    encoder = EventEncoder()
    try:
        handle = await runtime.run_turn(principal, payload, channel=channel)
    except ConversationBusy as busy:
        # The same wire the frontend has always read — the seam types it, the channel renders it.
        yield encoder.encode(RunErrorEvent(message=str(busy), code="conversation_busy"))
        return
    except Exception:
        # Pre-turn setup failed (the conversation lookup, the share check) — the seam raises,
        # the channel keeps its contract: a stream with one generic RUN_ERROR, never str(exc)
        # to the client (storage failures quote paths and refs).
        logger.exception("turn refused before it started (thread=%s)", payload.thread_id)
        yield encoder.encode(RunErrorEvent(message="internal error while running the turn", code="internal_error"))
        return
    # The heartbeat (RAGBITS_SSE_HEARTBEAT_S, 0 = off): while the turn writes nothing — a model
    # call, a tool in flight — emit SSE_KEEP_ALIVE so no idle hop on the path (ingress, CDN,
    # Cloudflare's 100 s) closes a healthy stream; a hop closing is a disconnect, and a disconnect
    # cancels the run (ADR 0013). The pull is one task kept across timeouts and never cancelled by
    # them: TurnHandle.__anext__ advances the delivered-prefix counter before its await, so
    # cancelling a pull mid-flight would make "delivered" a matter of heartbeat timing rather than
    # of the consumer coming back (see _Delivery in rb2.core.runtime).
    interval = sse_heartbeat_s()
    pull: asyncio.Task | None = None
    try:
        while True:
            if pull is None:
                pull = asyncio.ensure_future(anext(handle))
            if interval:
                done, _ = await asyncio.wait({pull}, timeout=interval)
                if not done:
                    yield SSE_KEEP_ALIVE
                    continue
            try:
                event = await pull
            except StopAsyncIteration:
                break
            pull = None
            yield encoder.encode(event)
    finally:
        # If the client disconnected, Starlette cancels this generator here. Cancel the turn so
        # the agent run is torn down (subprocess killed / stream aborted) and recorded as
        # cancelled — rather than running to completion server-side on a reply nobody will read.
        # A no-op when the turn already finished. The pending pull goes down with the stream —
        # the heartbeat must never keep a cancelled generator alive; one that finished in the
        # same instant has its outcome retrieved so nothing warns at garbage collection.
        if pull is not None and not pull.cancel() and not pull.cancelled():
            pull.exception()
        handle.cancel()


async def read_run_input(request: Request) -> RunAgentInput:
    """Read the ``/agui`` body by hand rather than as a typed parameter, for two reasons: FastAPI
    buffers a parameter body in full before the route runs, so only a manual ``request.stream()``
    read can cut off an oversized body at the cap (uvicorn itself imposes no limit — attachments
    make this the one endpoint with big legitimate bodies, so the cap lives here, not in
    middleware); and a malformed body must be the client's 422, not a bare 500."""
    limit = max_request_bytes()
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise HTTPException(status_code=413, detail="request body too large")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise HTTPException(status_code=413, detail="request body too large")
    try:
        return RunAgentInput.model_validate_json(bytes(body))
    except ValidationError as exc:
        # errors() only — never the input body — so an attachment-laden payload isn't echoed.
        details = [{"loc": e["loc"], "msg": e["msg"], "type": e["type"]} for e in exc.errors(include_url=False)]
        raise HTTPException(status_code=422, detail=details[:10]) from None


@dataclass
class WebChannel:
    """The web channel's state: what the application configured it with.

    ``frontend_dir`` is a built frontend (a Vite ``dist/``) to serve as the SPA — ``None`` is
    headless. ``ui`` is the application's UI payload served under ``/api/config["ui"]`` (welcome,
    starters, themes; ``None`` keeps the frontend's built-in defaults).

    Sign-in is **not** here. The ``authentication`` block this channel serves is published by
    whichever extension contributes identity and read through
    :func:`rb2.core.identity.sign_in_description` (ADR 0039) — the channel renders it without
    knowing what an ``AuthConfig`` is, which is what lets a deployment swap sign-in without the web
    channel hearing about it.
    """

    frontend_dir: Path | None = None
    ui: dict | None = None

    # --- configure (core space): read the application that builds the server -----------------

    def configure(self, ragbits_app: Any) -> None:
        """Pick the frontend and the UI payload up off the :class:`RagbitsApp` building this
        server (``set_frontend`` / the UI setters). Called by ``RagbitsApp.fastapi()``; a bare
        ``build_fastapi_app`` caller configures the channel directly through :func:`extension`."""
        self.frontend_dir = ragbits_app.frontend_dir()
        self.ui = ragbits_app.ui.to_payload()

    # --- the channel part ------------------------------------------------------------------------

    def channel(self) -> Channel:
        # app_dir: the host SPA source `ragbits-ui build` composes extension UIs into — declared
        # here, resolved by the build (ADR 0034); see host_app.py for where it can be.
        return Channel(mount=self.mount, app_dir=host_app_dir())

    def mount(self, runtime: AgentRuntime, app: FastAPI) -> None:
        """Register ``/agui`` and ``/api/config`` on ``app``, then the SPA mount when a dist is
        configured — last, so every API route wins the match and only what none of them claim
        reaches the static app. Same-origin serving is the point: the UI, the OAuth2 callback's
        session cookie, and every credentialed fetch share one host."""
        frontend_dir = resolve_frontend_dir(self.frontend_dir)
        if frontend_dir is not None:
            # The dist was composed by `ragbits-ui build` for a set of extensions; boot is the one
            # moment a mismatch with THIS server's set is actionable (see verify_ui_manifest).
            verify_ui_manifest(frontend_dir, runtime.extensions)
        app.include_router(self.router(runtime))
        if frontend_dir is not None:
            app.mount("/", _SPAStaticFiles(directory=frontend_dir, html=True), name="frontend")

    def router(self, runtime: AgentRuntime) -> APIRouter:
        """The channel's API routes over ``runtime`` — mountable on any app, testable on none."""
        router = APIRouter()
        ui_plugins = web_plugin_ids(runtime.extensions)
        ui_config = copy.deepcopy(self.ui) if self.ui is not None else None
        # One window per set of routes, held for as long as they are mounted (ADR 0058). It lives
        # in the closure rather than on `app.state` for the reason ADR 0049 gives about the login
        # throttle: a counter belongs to the thing it protects, and two apps built in one process
        # (every test that does) must not share one.
        turn_cap = FixedWindowLimit(turns_per_hour)

        @router.post("/agui")
        async def agui(request: Request, principal: Principal = Depends(get_principal)) -> StreamingResponse:
            # Ahead of reading the body: a turn is the priciest thing an authenticated caller can
            # ask for — a provider call the tenant pays for — and a refusal should cost neither the
            # upload nor the run. The cap counts *requests*; token-spend accounting over the turn
            # record is the more accurate shape and is deferred, not forgotten (ADR 0058).
            enforce_cap(turn_cap, principal_key(principal), detail="too many turns started recently; try again later")
            payload = await read_run_input(request)
            return StreamingResponse(relay_turn(runtime, payload, principal), media_type="text/event-stream")

        @router.get("/api/config")
        async def api_config(request: Request) -> dict:
            payload = copy.deepcopy(_CONFIG_RESPONSE)
            # Published by the identity extension, served verbatim here (ADR 0039). The
            # frontend gates its whole sign-in screen on `enabled` (`ChatWidget`'s `authEnabled`),
            # and `sign_in_description` owns the rule that the no-auth escape hatch reports it off
            # even with Google fully configured — otherwise the UI demands a login while every
            # request is already being handed the dev principal.
            payload["authentication"] = sign_in_description(request.app)
            # The build-time payload with the feature flags applied (ADR 0158): an extension an
            # operator switched off reads `{"enabled": false}` and nothing else.
            features = await runtime.current_feature_config()
            # Catalog only (no per-user status) — this endpoint is unauthenticated and boot-time;
            # the frontend gets each user's connected state from GET /api/connections. The catalog
            # is the connections extension's feature payload (`features.connections.available`),
            # mirrored to the top-level key the shipped frontend reads.
            payload[CONNECTIONS_FEATURE_KEY] = {
                "available": list(features.get(CONNECTIONS_FEATURE_KEY, {}).get("available", []))
            }
            if ui_config is not None:
                payload["ui"] = copy.deepcopy(ui_config)
                # The app's set_uploads() knob rides the ui payload; mirror it to the top-level
                # flag the frontend config reader already consumes.
                payload["supports_upload"] = bool(ui_config.get("supports_upload", payload["supports_upload"]))
            # Installed extensions announce themselves: key presence under `features` is how the
            # frontend learns a feature is on. `ui.plugins` is derived — the ids of enabled
            # extensions that ship UI — so the enable list can never name code the bundle doesn't
            # have (the boot manifest check holds the other direction).
            payload["features"] = features
            payload.setdefault("ui", {})["plugins"] = list(ui_plugins)
            return payload

        return router


def extension(
    *,
    frontend_dir: str | Path | None = None,
    ui: Mapping[str, Any] | None = None,
) -> Extension:
    """The web channel as an extension. The zero-argument form is the ``rb2.extensions`` entry
    point: headless unless the environment hands a dist down (``RAGBITS_FRONTEND_DIST``, set by the
    launcher) and UI payload left to the frontend's defaults. A ``RagbitsApp`` overrides both at
    ``configure`` time; a bare ``build_fastapi_app`` caller passes them here. Sign-in is an
    identity extension's business, not this channel's (ADR 0039)."""
    web = WebChannel(
        frontend_dir=Path(frontend_dir) if frontend_dir is not None else default_frontend_dir(),
        ui=dict(ui) if ui is not None else None,
    )
    return Extension(id=WEB_CHANNEL_ID, configure=web.configure, channel=web.channel())


__all__ = [
    "CONNECTIONS_FEATURE_KEY",
    "WEB_CHANNEL_ID",
    "WebChannel",
    "WebSurface",
    "extension",
    "read_run_input",
    "relay_turn",
    "resolve_frontend_dir",
]
