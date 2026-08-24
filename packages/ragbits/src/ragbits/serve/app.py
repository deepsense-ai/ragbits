"""The unified AG-UI server: any adapter-wrapped agent behind one API + the ragbits frontend.

Endpoints (the same surface the mock ``server/server.py`` demoed, now real and persistent):

    POST /agui                        AG-UI ``RunAgentInput`` in, SSE event stream out. Streams and
                                      *records*: every emitted event lands in ``agui_events``, agent
                                      memory is saved per SDK, usage lands in ``turns``/``llm_calls``.
    GET  /api/config                  UI config — ``conversation_history`` is on (history is
                                      server-side now).
    GET  /api/conversations           the tenant's conversations, latest first.
    GET  /api/conversations/{id}      turn-grouped AG-UI event replay of one conversation, plus the
                                      ratings already given on its messages.
    POST /api/feedback                rate one assistant message (thumbs up/down); idempotent. Sending
                                      category/comment writes them; omitting them keeps any existing
                                      note.
    DELETE /api/feedback              un-rate a message (?conversation_id=…&message_id=…).
    POST /api/bug-reports             file a bug report — with or without a conversation attached.
    GET  /health                      liveness probe; reports which instance answered.

Per-turn persistence keeps the history layer's guarantees: everything commits in one transaction
under the conversation row lock (``AguiStore.turn``), and a failed run is still a recorded turn
(status='error' + the RUN_ERROR event in the log). The event stream is buffered in memory during the
run and persisted at the end — an acceptable PoC trade-off (a crash mid-run loses that run's events
but never corrupts prior turns; the client saw RUN_ERROR/loss anyway).

Which agent serves a conversation: the conversation's registered ``sdk`` wins (agent memory is not
portable across SDKs); a new conversation takes ``forwardedProps.agent`` or the ``AGUI_AGENT`` env
default.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import os
import re
import signal
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from ag_ui.core import RunAgentInput, RunErrorEvent
from ag_ui.encoder import EventEncoder
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ValidationError
from rb2.auth import AuthConfig, GoogleOAuth2Provider
from rb2.auth import router as auth_router
from rb2.auth.config import (
    auth_disabled,
    base_url,
    base_url_is_insecure,
    ggg_token,
    ggg_url,
    google_client_id,
    google_client_secret,
)
from rb2.auth.dependency import get_principal
from rb2.auth.launcher import INSTANCE_ENV
from rb2.auth.session_store import AuthSessionStore
from rb2.db import Database, apply_schemas
from starlette.exceptions import HTTPException as StarletteHTTPException

from rb2.core.adapter import AgentAdapter
from rb2.core.config import allowed_origins, cors_origins_defaulted, max_request_bytes
from rb2.core.epilogue import DEFAULT_EPILOGUE_BUDGET_S, EpilogueProducer
from rb2.core.extension import (
    Extension,
    discover_extensions,
    extension_lifespans,
    normalize_extensions,
    ui_extension_ids,
    verify_ui_manifest,
)
from rb2.core.principal import Principal
from rb2.core.runtime import MAX_TITLE_LENGTH, AgentRuntime, ConversationBusy, cancel_inflight_runs
from rb2.core.store import AguiStore, owned_by
from rb2.history import replication
from rb2.history.config import (
    aggregate_target,
    conversation_lease_ttl_s,
    eviction_idle_days,
    eviction_sweep_interval_s,
    replication_drain_interval_s,
    replication_shutdown_drain_s,
)
from rb2.history.config import (
    instance_id as configured_instance_id,  # noqa: I001
)
from rb2.history.db import open_database
from rb2.history.drain import build_drain
from rb2.history.eviction import EvictionSweep
from rb2.history.local_first import AggregateReader
from rb2.history.local_first import install as install_aggregate_reader
from rb2.history.memory_journal import PayloadCipher
from rb2.history.retention import ERASE_USAGE_MODES, aerase_conversation

from .adapters import default_adapters
from .schemas import installed_schemas
from .shares import shares_router

logger = logging.getLogger("serve")

# On graceful shutdown, how long to let in-flight background annotation tasks finish persisting
# before cancelling stragglers (so a just-committed turn's labels still land without hanging shutdown).
_SHUTDOWN_ANNOTATION_GRACE_S = 5.0


def _cancel_inflight_runs_on_sigterm(loop: asyncio.AbstractEventLoop):
    """Chain onto SIGTERM so an in-flight turn is torn down the moment the host asks the process to
    stop — not when the SSE response it rides would have ended (never, for a run mid-generation).
    Chained over ``rb2.core.runtime.cancel_inflight_runs``, which knows every turn in the process.

    Behind the local provider a stop is a signal to the whole process group; behind a Kubernetes
    provider the pod gets SIGTERM, ``terminationGracePeriodSeconds`` of patience, then SIGKILL. A
    server that waits for its open streams (uvicorn's default graceful shutdown does exactly that,
    indefinitely) keeps generating until the SIGKILL, and the turn is lost rather than recorded
    (@nb/adr/0031, @nb/constitution: a cancelled turn is still a recorded turn). Cancelling the
    producers first lets every stream end naturally, the server's own drain then completes, and the
    lifespan shuts down *after* the cancelled turns are persisted. The previous handler (uvicorn's,
    which sets its exit flag) is called in turn, so the graceful shutdown still proceeds; handlers
    can only be installed from the main thread, so anywhere else this is a no-op. Returns the
    function that restores the previous handler.
    """
    if threading.current_thread() is not threading.main_thread():
        return lambda: None
    previous = signal.getsignal(signal.SIGTERM)

    def handle(sig: int, frame: Any) -> None:
        loop.call_soon_threadsafe(cancel_inflight_runs)
        if callable(previous):
            previous(sig, frame)

    signal.signal(signal.SIGTERM, handle)

    def restore() -> None:
        if signal.getsignal(signal.SIGTERM) is handle:
            signal.signal(signal.SIGTERM, previous)

    return restore


_BLOB_ID_SHAPE = re.compile(r"[0-9a-f]{64}")  # a bare sha256 hexdigest (see blobs.make_ref)


def _route_key(path: str, method: str) -> tuple[str, str]:
    """A route's identity for collision purposes: method + path with parameter *names* erased.

    ``/api/conversations/{id}`` and ``/api/conversations/{conversation_id}`` are different strings
    that match the same URL, and FastAPI resolves such a pair by registration order — the second is
    simply dead. Comparing raw paths would wave that through, which is the exact failure this check
    exists to prevent.
    """
    return method.upper(), re.sub(r"\{[^}]*\}", "{}", path)


def _iter_api_routes(routes: Sequence[Any], prefix: str = "") -> Iterator[tuple[str, str]]:
    """Walk (path, method) pairs out of a route list, descending into included routers.

    ``include_router`` does not always flatten: FastAPI 0.140 keeps each inclusion as an
    ``_IncludedRouter`` wrapper holding the original router, so a plain ``isinstance(route,
    APIRoute)`` scan of ``app.routes`` sees only the routes declared with a decorator — it misses
    auth, shares and *every* extension. Both shapes are handled so this does not quietly go blind
    again on a version bump.

    Deliberately limited to HTTP routes: WebSocket routes and sub-application mounts are invisible
    here, so the collision guard does not cover them. Today that is exact — ragbits registers no
    WebSocket routes, and its only mount (the SPA catch-all) is registered *after* the extra
    routers, where nothing can shadow or be shadowed by it. If a mount ever moves ahead of
    ``_attach_extra_routers`` (or a WebSocket route appears), extend this walk before relying on
    the guard for it.
    """
    for route in routes:
        if isinstance(route, APIRoute):
            for method in route.methods or ():
                yield f"{prefix}{route.path}", method
            continue
        inner = getattr(route, "original_router", None)
        if inner is not None:
            # The router's own prefix is already baked into its routes' paths; the include-time
            # prefix is not, so it is carried down.
            context_prefix = getattr(getattr(route, "include_context", None), "prefix", "") or ""
            yield from _iter_api_routes(inner.routes, f"{prefix}{context_prefix}")


def _registered_routes(app: FastAPI) -> set[tuple[str, str]]:
    """Every (method, normalised path) the app already serves, included routers included."""
    return {_route_key(path, method) for path, method in _iter_api_routes(app.routes)}


def _attach_extra_routers(app: FastAPI, extra_routers: list[tuple[APIRouter, str]]) -> None:
    """Include an application's own routers, refusing any path ragbits already serves.

    Called after every ragbits route is registered and before the SPA catch-all, so the check sees
    the whole server. Every conflict is reported at once: fixing them one boot at a time, when the
    app owns twenty routes, is its own kind of unpleasant.
    """
    reserved = _registered_routes(app)
    # Every extra route is checked against ragbits's routes AND against every extra route already
    # seen. Checking only `reserved` left the guard blind to the collisions most likely to happen in
    # an app's own code: two `use_router()` calls claiming one path, or a router that declares the
    # same path twice. Those shadow each other exactly as a ragbits collision would — FastAPI matches
    # in registration order — so the guard would have waved through the failure it exists to catch.
    seen: dict[tuple[str, str], str] = {}
    ragbits_conflicts: list[str] = []
    app_conflicts: list[str] = []
    for router, prefix in extra_routers:
        label = f"{type(router).__name__}(prefix={prefix!r})" if prefix else type(router).__name__
        for path, method in _iter_api_routes(router.routes, prefix):
            key = _route_key(path, method)
            if key in reserved:
                ragbits_conflicts.append(f"{method.upper()} {path}")
            elif (owner := seen.get(key)) is not None:
                app_conflicts.append(f"{method.upper()} {path}  (also declared by {owner})")
            else:
                seen[key] = label

    if ragbits_conflicts or app_conflicts:
        sections = []
        if ragbits_conflicts:
            listed = "\n  ".join(sorted(set(ragbits_conflicts)))
            sections.append(f"these application routes collide with endpoints ragbits already serves:\n  {listed}")
        if app_conflicts:
            listed = "\n  ".join(sorted(set(app_conflicts)))
            sections.append(f"these application routes collide with each other:\n  {listed}")
        raise ValueError(
            "\n".join(sections) + "\n"
            "FastAPI matches in registration order, so one of the two would silently never run. "
            "Mount the router under a prefix (app.use_router(router, prefix='/app')) or drop the "
            "colliding route."
        )

    for router, prefix in extra_routers:
        app.include_router(router, prefix=prefix)


class RenameConversationRequest(BaseModel):
    title: str


_CONFIG_RESPONSE = {
    "customization": None,
    "user_settings": {"form": None},
    "supports_upload": False,
    "debug_mode": False,
    "conversation_history": True,  # history is server-side now (agui_events)
    "show_usage": True,
}


def _default_auth_config() -> AuthConfig | None:
    """Build an ``AuthConfig`` from env (``GOOGLE_CLIENT_ID``/``GOOGLE_CLIENT_SECRET``/``BASE_URL``);
    ``None`` when Google OAuth2 isn't configured — auth-requiring endpoints then rely solely on
    ``RAGBITS_AUTH_DISABLED`` (or 401, once that's off)."""
    client_id, client_secret = google_client_id(), google_client_secret()
    if not client_id or not client_secret:
        return None
    return AuthConfig(
        provider=GoogleOAuth2Provider,
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=f"{base_url().rstrip('/')}/api/auth/callback/google",
        ggg_url=ggg_url(),
        ggg_token=ggg_token(),
    )


async def _sweep_expired_auth_rows(db: Database) -> None:
    """One cleanup pass over the auth tables that accumulate expired rows: login sessions and
    their OAuth2 states (``AuthSessionStore``). The connection step-up flow's CSRF states are the
    connections extension's own sweep now (``rb2.connections``).

    Factored out of the loop below so a test can run a pass without waiting out its sleep.
    """
    await AuthSessionStore(db).cleanup_expired()


async def _auth_cleanup_loop(db: Database) -> None:
    """Periodically purge expired sessions/OAuth2 states — otherwise those tables grow unbounded, since
    expired rows are only ever filtered at read time, never deleted.

    The first sweep runs **immediately**, not an hour in. Sleeping first would mean a server that
    restarts more often than the interval — a deploy, a crash loop, every local dev run — never sweeps
    at all, which is exactly the unbounded growth this loop exists to prevent.
    """
    while True:
        try:
            await _sweep_expired_auth_rows(db)
        except Exception:
            logger.exception("auth cleanup failed")
        await asyncio.sleep(3600)


#: The web channel's id (@nb/adr/0039) — the extension id the in-wheel chat surface will carry
#: once it is an ``Extension.channel`` (GitHub #195); until then the ``/agui`` route stamps it.
WEB_CHANNEL_ID = "web"


def _user_names_via(users: AuthSessionStore) -> Callable[[Sequence[str]], Awaitable[dict[str, str]]]:
    """The runtime's user-directory lookup, backed by the auth session store: ``name or email``
    per id, ids with neither left out (the runtime falls back to the raw id)."""

    async def names(ids: Sequence[str]) -> dict[str, str]:
        found = await users.get_users_by_ids(list(ids))
        return {uid: display for uid, who in found.items() if (display := who.name or who.email)}

    return names


def build_fastapi_app(
    adapters: dict[str, AgentAdapter] | None = None,
    db: Database | None = None,
    ui_config: dict | None = None,
    auth_config: AuthConfig | None = None,
    erase_usage: str = "tombstone",
    memory_cipher: PayloadCipher | None = None,
    epilogue: list[EpilogueProducer] | None = None,
    classify_inline: bool = False,
    epilogue_budget_s: float = DEFAULT_EPILOGUE_BUDGET_S,
    frontend_dir: str | Path | None = None,
    extensions: dict[str, Extension] | None = None,
    extra_routers: list[tuple[APIRouter, str]] | None = None,
) -> FastAPI:
    """FastAPI factory. ``adapters``/``db``/``auth_config`` are injectable for tests (``db``
    ``None`` opens the server's embedded database at startup — see
    ``rb2.history.db.resolve_db_path``); ``ui_config`` is the ``RagbitsApp`` UI payload served under
    ``/api/config``'s ``ui`` key (welcome, starters, themes) — ``None`` means the
    frontend keeps its built-in defaults; The connection catalog the widget
    lists is the connections extension's (``rb2.connections``), read off app state.
    ``erase_usage`` is the consumer's policy for a deleted conversation's billing rows —
    ``"tombstone"`` (anonymize, keep sums stable) or ``"delete"``
    (see ``rb2.history.retention.erase_conversation``). Write-time annotation is a serve
    extension now (``rb2.annotations.serve.annotations``), riding the generic ``TurnHooks``
    phases like any other installed feature. ``memory_cipher`` is the at-rest encryption seam
    for journal-mode memory payloads (experimental, @nb/adr/0006) — ``None`` stores them as
    plain bytes. ``frontend_dir`` is a built frontend (a Vite ``dist/``) mounted as a
    same-origin single-page app behind every API route (``RagbitsApp.set_frontend``);
    ``None`` serves the API surface only. ``extra_routers`` is the application's own HTTP surface
    (``RagbitsApp.use_router``) as ``(router, prefix)`` pairs — included after every ragbits route, so a
    path ragbits already owns is refused rather than silently shadowed."""

    if erase_usage not in ERASE_USAGE_MODES:
        raise ValueError(f"erase_usage must be one of {ERASE_USAGE_MODES}, got {erase_usage!r}")
    if frontend_dir is not None:
        frontend_dir = Path(frontend_dir)
        # Boot-time validation, like connections: a missing or unbuilt frontend fails loudly at
        # startup naming the fix, instead of a bare 404 on first visit.
        if not (frontend_dir / "index.html").is_file():
            raise ValueError(
                f"frontend_dir {str(frontend_dir)!r} has no index.html — build the frontend first "
                "(cd frontend && npm install && npm run build --workspace=apps/chat)"
            )
    resolved_auth_config = auth_config if auth_config is not None else _default_auth_config()
    # Serve extensions (see rb2.core.extension): every installed rb2.extensions distribution,
    # unless the caller pins an explicit set (RagbitsApp.use()/disable(), tests).
    resolved_extensions = normalize_extensions(extensions) if extensions is not None else discover_extensions()
    if frontend_dir is not None:
        # The dist was composed by `ragbits-ui build` for a set of extensions; boot is the one
        # moment a mismatch with THIS server's set is actionable, so check it here (see
        # verify_ui_manifest for the exact rules).
        verify_ui_manifest(frontend_dir, resolved_extensions)
    # Snapshotted at build, not per request: /api/config is public and unauthenticated, and an
    # extension config() that raises must fail the boot that can fix it, not every client's boot
    # config forever after.
    features_config = {ext.id: (ext.config() if ext.config else {}) for ext in resolved_extensions.values()}
    ui_plugins = ui_extension_ids(resolved_extensions)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # The one embedded database this server owns (an injected one for tests). Opened here,
        # not at build time, so importing this module never creates a file on disk.
        app.state.db = db if db is not None else open_database()
        # Every module's tables + format version, in ONE write transaction: core, auth, and each
        # installed extension under its own "<id>/..." namespace. An extension may read core
        # tables, never the reverse. (Replaces the .sql apply + advisory lock.)
        schemas = installed_schemas(resolved_extensions)
        actions = await asyncio.to_thread(apply_schemas, app.state.db, schemas)
        # With an aggregate, every committed write to a replicating table queues its envelope in
        # the same transaction (@nb/adr/0038) and the drain below empties the queue. Without one
        # the writer stays uninstalled: a local run owes nothing to anyone, and an outbox nobody
        # drains would only grow its file (@nb/adr/0032 — "without one ragbits behaves exactly as
        # it does today"; the migration path onto an aggregate is the backfill of @nb/adr/0037).
        if aggregate_target() is not None:
            replication.install(app.state.db)
        logger.info("database %s: %s", app.state.db.path, ", ".join(f"{m}={a}" for m, a in sorted(actions.items())))
        app.state.adapters = adapters if adapters is not None else default_adapters()
        # Fire-and-forget background work extensions schedule off the request path (e.g. the
        # annotations extension's after-phase classify). A strong reference keeps each task alive
        # until it finishes — an unreferenced `create_task` can be garbage-collected mid-flight;
        # the `discard` done-callback drops it once done.
        app.state.background_tasks = set()
        # Post-turn epilogue producers (see `rb2.core.epilogue`): async hooks whose events are appended
        # after the reply. `classify_inline` (opt-in) tells the annotations extension *where* the
        # after-phase classification runs: inline on the stream (so a label-reading producer sees
        # this turn's labels, via ctx.extras["annotations"]) when True, else on its off-path
        # background task while producers run with empty labels. `epilogue_budget_s` bounds the
        # whole post-commit follow-up (after-commit hooks + producers).
        app.state.epilogue = epilogue or []
        app.state.epilogue_classify_inline = classify_inline
        app.state.epilogue_budget_s = epilogue_budget_s
        app.state.auth_config = resolved_auth_config
        # The declared connection catalog — populated by the connections extension's lifespan
        # (rb2.connections); empty when the extension isn't installed or declares nothing.
        app.state.connections = {}
        app.state.erase_usage = erase_usage
        app.state.extensions = resolved_extensions
        # (extension id, hooks) pairs: the id scopes the in-commit write view to the extension's
        # own table namespace.
        app.state.turn_hooks = [(ext.id, ext.hooks) for ext in resolved_extensions.values() if ext.hooks is not None]
        # The runtime (@nb/adr/0039): the whole turn lifecycle and the reads over it, built once
        # from the same objects the extensions see on app.state. The routes below — and, in the
        # follow-up, the web channel — reach the agent only through it. The user directory it
        # needs for display names is rb2.auth's, handed in as a callable because core cannot
        # import the auth extension (@nb/adr/0040).
        app.state.runtime = AgentRuntime(
            app.state.db,
            app.state.adapters,
            turn_hooks=app.state.turn_hooks,
            epilogue=app.state.epilogue,
            epilogue_budget_s=epilogue_budget_s,
            memory_cipher=memory_cipher,
            auth_disabled=auth_disabled(),
            user_names=_user_names_via(AuthSessionStore(app.state.db)),
        )
        if auth_disabled():
            logger.warning(
                "RAGBITS_AUTH_DISABLED is set — /agui and history endpoints accept unauthenticated "
                "requests as a synthetic dev principal. Do not run like this in production."
            )
        elif resolved_auth_config is None:
            logger.warning(
                "Google OAuth2 is not configured (GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET are unset "
                "or still the .env.example placeholder) and RAGBITS_AUTH_DISABLED is not set — "
                "cookie-based sign-in is unavailable; /agui and history endpoints will 401 for any "
                "request without a valid embed bearer token."
            )
        if not auth_disabled() and base_url_is_insecure():
            # A real deployment reachable over plain HTTP (BASE_URL unset or http://): the session
            # cookie ships WITHOUT `Secure`. Independent of the checks above — it also bites an
            # embed-only deployment the moment cookie login is turned on. Fix by setting BASE_URL to
            # the https origin (behind a TLS-terminating proxy, that's the external https URL).
            logger.warning(
                "BASE_URL is a non-localhost http:// origin (%s) — session cookies will be set "
                "WITHOUT the Secure flag. Set BASE_URL to the external https:// origin in production.",
                base_url(),
            )
        if not auth_disabled() and cors_origins_defaulted():
            # No AGUI_ALLOWED_ORIGINS set, so CORS falls back to the localhost dev origins with
            # credentials allowed — in production that lets any process on those ports on a signed-in
            # user's machine make credentialed cross-origin calls.
            logger.warning(
                "AGUI_ALLOWED_ORIGINS is unset — CORS defaults to localhost dev origins with "
                "credentials allowed. Set it to your real frontend origin(s) in production."
            )
        cleanup_task = asyncio.create_task(_auth_cleanup_loop(app.state.db))
        # The replication drain (@nb/adr/0035): only when the launcher handed this instance an
        # aggregate; otherwise every turn stays local and the outbox is never read. Nudged by the
        # database's commit hook, swept on the interval, drained once more under the shutdown
        # deadline below so a planned stop loses nothing.
        drain = None
        reader = None
        uninstall_reader = None
        eviction = None
        target = aggregate_target()
        if target is not None:
            # Local-first reads (@nb/adr/0032): the same aggregate supplements every conversation
            # read with the rows this instance never held, local rows winning.
            reader = AggregateReader(*target)
            uninstall_reader = install_aggregate_reader(app.state.db, reader)
            drain = build_drain(
                app.state.db,
                schemas,
                target=target,
                instance_id=configured_instance_id(),
                interval_s=replication_drain_interval_s(),
                lease_ttl_s=conversation_lease_ttl_s(),
            )
            drain.start()
            unhook_commit = app.state.db.on_commit(drain.nudge)
            logger.info("replicating to the aggregate at %s as instance %s", target[0], drain.instance_id)
            # The eviction knob (@nb/adr/0032): only when the operator set it, only with an
            # aggregate to read evicted rows back from, only after acknowledgement.
            idle_days = eviction_idle_days()
            if idle_days is not None:
                eviction = EvictionSweep(app.state.db, idle_days=idle_days, interval_s=eviction_sweep_interval_s())
                eviction.start()
                logger.info("evicting acknowledged replay rows after %g idle day(s)", idle_days)
        app.state.replication_drain = drain
        restore_sigterm = _cancel_inflight_runs_on_sigterm(asyncio.get_running_loop())
        try:
            async with extension_lifespans(app, resolved_extensions):
                yield
        finally:
            restore_sigterm()
            cleanup_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await cleanup_task
            if eviction is not None:
                await eviction.stop()
            if uninstall_reader is not None and reader is not None:
                uninstall_reader()
                await reader.aclose()
            if drain is not None:
                # In-flight turns were cancelled on SIGTERM and have persisted by now (the server
                # drained its streams before shutting the lifespan down); what they queued ships
                # here, under RAGBITS_REPLICATION_SHUTDOWN_DRAIN_S.
                unhook_commit()
                await drain.stop()
                await drain.drain_until(replication_shutdown_drain_s())
                await drain.aclose()  # gives the conversation leases back (@nb/adr/0032)
            # Extension background work (e.g. the annotations extension's after-phase classify) is
            # best-effort and cancellable, but a completed turn's follow-up is worth a short wait:
            # give in-flight tasks a bounded grace to finish (the turn is already committed), then
            # cancel the rest — shutdown must not hang on a slow task, and no work outlives the
            # app uncancellably. The grace is what makes the work truly cancellable at every await.
            if app.state.background_tasks:
                _, pending = await asyncio.wait(list(app.state.background_tasks), timeout=_SHUTDOWN_ANNOTATION_GRACE_S)
                for task in pending:
                    task.cancel()

    app = FastAPI(title="Unified AG-UI server", lifespan=lifespan)
    app.state.memory_cipher = memory_cipher

    # Cookie-based sessions need credentialed CORS, which browsers refuse together with a wildcard
    # origin — AGUI_ALLOWED_ORIGINS must name every origin (e.g. the Vite dev server) explicitly.
    # Browsers reject `*` + credentials client-side with no server-visible signal, so fail loudly
    # here instead of silently constructing a CORS config that can never actually work.
    origins = allowed_origins()
    if "*" in origins:
        raise RuntimeError(
            "AGUI_ALLOWED_ORIGINS cannot include '*' — wildcard origins are incompatible with "
            "credentialed CORS (cookies). List explicit origins instead."
        )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        # The methods this API actually serves (plus the CORS preflight OPTIONS) — narrower than "*"
        # with credentialed CORS, for free.
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["*"],
    )
    app.include_router(auth_router)
    app.include_router(shares_router)
    for _ext in resolved_extensions.values():
        for _router in _ext.routers:
            app.include_router(_router)

    # --- the run endpoint -------------------------------------------------------------------

    @app.post("/agui")
    async def agui(request: Request, principal: Principal = Depends(get_principal)) -> StreamingResponse:
        """Read the body by hand rather than as a typed parameter, for two reasons: FastAPI buffers
        a parameter body in full before the route runs, so only a manual ``request.stream()`` read
        can cut off an oversized body at the cap (uvicorn itself imposes no limit — attachments
        make this the one endpoint with big legitimate bodies, so the cap lives here, not in
        middleware); and a malformed body must be the client's 422, not a bare 500 (@nb/task/0008)."""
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
            payload = RunAgentInput.model_validate_json(bytes(body))
        except ValidationError as exc:
            # errors() only — never the input body — so an attachment-laden payload isn't echoed.
            details = [{"loc": e["loc"], "msg": e["msg"], "type": e["type"]} for e in exc.errors(include_url=False)]
            raise HTTPException(status_code=422, detail=details[:10]) from None
        return StreamingResponse(
            _relay_turn(request.app.state.runtime, payload, principal), media_type="text/event-stream"
        )

    async def _relay_turn(runtime: AgentRuntime, payload: RunAgentInput, principal: Principal) -> AsyncIterator[str]:
        """Encode one turn's typed events as SSE frames for the client — the web channel's half of
        the seam (@nb/adr/0039): AG-UI→SSE is this route's business, the turn is the runtime's.

        The agent run lives on the runtime's producer task and reaches this generator only
        through the handle. That decoupling is what makes "stop" actually stop the agent
        (@nb/adr/0013): the UI's stop just aborts the browser fetch, so the *only* backend signal
        is the disconnect, on which Starlette cancels *this* generator inside an anyio cancel scope
        that re-delivers cancellation on every ``await``. An SDK's own teardown ``await`` (e.g.
        terminating the Claude CLI subprocess) run on this call stack would be re-cancelled before
        it completes, and the process would linger, burning tokens. ``handle.cancel()`` is a plain
        one-shot cancellation of the producer, whose teardown/persist awaits run to completion.
        """
        encoder = EventEncoder()
        try:
            handle = await runtime.run_turn(principal, payload, channel=WEB_CHANNEL_ID)
        except ConversationBusy as busy:
            # The same wire the frontend has always read — the seam types it, the edge renders it.
            yield encoder.encode(RunErrorEvent(message=str(busy), code="conversation_busy"))
            return
        except Exception:
            # Pre-turn setup failed (the conversation lookup, the share check) — the seam raises,
            # the edge keeps its contract: a stream with one generic RUN_ERROR, never str(exc)
            # to the client (storage failures quote paths and refs).
            logger.exception("turn refused before it started (thread=%s)", payload.thread_id)
            yield encoder.encode(RunErrorEvent(message="internal error while running the turn", code="internal_error"))
            return
        try:
            async for event in handle:
                yield encoder.encode(event)
        finally:
            # If the client disconnected, Starlette cancels this generator here. Cancel the turn
            # so the agent run is torn down (subprocess killed / stream aborted) and recorded as
            # cancelled — rather than running to completion server-side on a reply nobody will read.
            # A no-op when the turn already finished.
            handle.cancel()

    # --- history endpoints ---------------------------------------------------------------------

    @app.get("/api/conversations")
    async def list_conversations(request: Request, principal: Principal = Depends(get_principal)) -> dict:
        """The caller's conversations, latest first — see ``AgentRuntime.list_conversations``."""
        return await request.app.state.runtime.list_conversations(principal)

    @app.get("/api/conversations/{conversation_id}")
    async def get_conversation(
        conversation_id: str, request: Request, principal: Principal = Depends(get_principal)
    ) -> dict:
        """Turn-grouped replay of one conversation — see ``AgentRuntime.read_conversation``. A
        conversation the caller may not read is a 404, same as a wrong id. A non-owner sees no
        ``feedback``: the owner's ratings are the owner's, not part of what any share grants."""
        payload = await request.app.state.runtime.read_conversation(principal, conversation_id)
        if payload is None:
            raise HTTPException(status_code=404, detail="unknown conversation")
        return payload

    # --- artifact download -----------------------------------------------------------------------

    @app.get("/blobs/{blob_id}")
    async def get_blob(blob_id: str, request: Request, principal: Principal = Depends(get_principal)) -> Response:
        """Download an artifact's bytes — see ``AgentRuntime.read_blob``; anything it will not hand
        over 404s. Sharing this download is what lets images and artifacts in a shared
        conversation load for its recipients.

        Served as a forced download (``Content-Disposition: attachment`` + ``nosniff``): a blob's
        media type is client- or agent-supplied, so an uploaded ``text/html`` / SVG must never render
        inline on this (cookie-authenticated) origin."""
        if _BLOB_ID_SHAPE.fullmatch(blob_id) is None:
            # Every real id is a bare sha256 hexdigest (blobs.make_ref) — anything else can't
            # exist, so it 404s here instead of reaching the ownership/data queries.
            raise HTTPException(status_code=404, detail="unknown blob")
        found = await request.app.state.runtime.read_blob(principal, blob_id)
        if found is None:
            raise HTTPException(status_code=404, detail="unknown blob")
        data, media_type = found
        return Response(
            content=data,
            media_type=media_type,
            headers={"Content-Disposition": "attachment", "X-Content-Type-Options": "nosniff"},
        )

    @app.delete("/api/conversations/{conversation_id}", status_code=204)
    async def delete_conversation(
        conversation_id: str, request: Request, principal: Principal = Depends(get_principal)
    ) -> Response:
        """Erase the conversation completely (both histories, annotations, registry row; usage
        rows per the app's ``erase_usage`` policy). Principal scoping is the authorization:
        tenant + owner restrict the erase to the caller's own conversations, so someone
        else's id simply does not exist here — 404, same as a wrong id.

        The ownership check runs as an unlocked pre-check before ``erase_conversation``'s own
        locked existence check, rather than inside it (``retention.erase_conversation`` stays
        tenant+conversation scoped only, per its own docstring). This is race-free because
        ownership is immutable after a conversation's first turn (set once in
        ``ensure_conversation``, via ``ON CONFLICT DO NOTHING`` — never overwritten by a later
        turn) — the only thing that can change between the two checks is existence, which
        ``erase_conversation`` already handles by returning ``conversation: 0``."""
        tenant_id = principal.tenant_key
        db = request.app.state.db
        store = AguiStore(db)
        row = await store.aget_conversation(tenant_id, conversation_id)
        if row is None or not owned_by(row["user_id"], principal.user_id, allow_null_owner=auth_disabled()):
            raise HTTPException(status_code=404, detail="unknown conversation")
        counts = await aerase_conversation(
            db,
            tenant_id,
            conversation_id,
            usage=request.app.state.erase_usage,
            extension_erasers={
                ext.id: ext.on_erase for ext in request.app.state.extensions.values() if ext.on_erase is not None
            },
        )
        if not counts["conversation"]:
            raise HTTPException(status_code=404, detail="unknown conversation")
        return Response(status_code=204)

    @app.patch("/api/conversations/{conversation_id}")
    async def rename_conversation(
        conversation_id: str,
        body: RenameConversationRequest,
        request: Request,
        principal: Principal = Depends(get_principal),
    ) -> dict:
        """User-initiated rename. Validates shape first (cheap, no DB round-trip), then scopes
        the update by the caller's tenant and ownership — a rename touching 0 rows is a 404,
        same as DELETE."""
        title = body.title.strip()
        if not title:
            raise HTTPException(status_code=400, detail="title must not be empty")
        if len(title) > MAX_TITLE_LENGTH:
            raise HTTPException(status_code=400, detail=f"title must be at most {MAX_TITLE_LENGTH} characters")
        tenant_id = principal.tenant_key
        renamed = await AguiStore(request.app.state.db).arename_conversation(
            tenant_id, conversation_id, title, principal.user_id, allow_null_owner=auth_disabled()
        )
        if not renamed:
            raise HTTPException(status_code=404, detail="unknown conversation")
        return {"conversation_id": conversation_id, "title": title}

    # --- the small endpoints the UI needs to boot ------------------------------------------------

    @app.get("/api/config")
    async def api_config(request: Request) -> dict:
        # Deep copy: today only top-level keys are assigned, but an in-place edit of a nested dict on
        # a shallow copy would mutate the module-level template for every later request.
        payload = copy.deepcopy(_CONFIG_RESPONSE)
        payload["authentication"] = {
            # `auth_disabled()` makes this false even with Google fully configured, because that is
            # what the flag means to a client: the frontend gates its whole sign-in screen on this
            # (`ChatWidget`'s `authEnabled`), so reporting "auth is on" under the escape hatch left
            # the UI demanding a login while `get_principal` was already handing every request the
            # dev principal — an app you could not use and could not sign into.
            "enabled": resolved_auth_config is not None and not auth_disabled(),
            "auth_types": ["oauth2"] if resolved_auth_config is not None else [],
            "oauth2_providers": [resolved_auth_config.provider.name] if resolved_auth_config is not None else [],
        }
        # Catalog only (no per-user status) — this endpoint is unauthenticated and boot-time; the
        # frontend gets each user's connected/disconnected state from GET /api/connections instead.
        # State-sourced (duck-typed specs), because the catalog belongs to the connections
        # extension now — its lifespan populates app.state.connections.
        payload["connections"] = {
            "available": [
                {"id": spec.id, "display_name": spec.display_name, "description": spec.description}
                for spec in (request.app.state.connections or {}).values()
            ]
        }
        if ui_config is not None:
            payload["ui"] = copy.deepcopy(ui_config)
            # The app's set_uploads() knob rides the ui payload; mirror it to the top-level flag the
            # frontend config reader already consumes.
            payload["supports_upload"] = bool(ui_config.get("supports_upload", payload["supports_upload"]))
        # Installed serve extensions announce themselves: key presence under `features` is how the
        # frontend learns a feature is on. `ui.plugins` is derived — the ids of enabled extensions
        # that ship UI — so the enable list can never name code the bundle doesn't have (the boot
        # manifest check holds the other direction).
        payload["features"] = copy.deepcopy(features_config)
        payload.setdefault("ui", {})["plugins"] = list(ui_plugins)
        return payload

    @app.get("/health")
    async def health() -> dict:
        """Liveness, plus *whose* liveness.

        A bare ``200`` says something is listening, not which replica of which revision — and a
        replica owns its own database file, so an answer worth anything has to be attributable
        (`contract/agent-image/v1.md`). ``null`` when no launcher started this process.

        The variable's name is imported from where a launcher token's audience is verified — one
        contract name, one spelling of it.
        """
        return {"status": "ok", "instance": os.getenv(INSTANCE_ENV) or None}

    # The application's own surface, last of the routes and ahead of the SPA mount: every ragbits
    # endpoint is registered by now, so the collision check below sees the complete server.
    if extra_routers:
        _attach_extra_routers(app, extra_routers)

    if frontend_dir is not None:
        # Mounted after every route above, so /agui, /api/*, /blobs/* and /health always win the
        # match; only what none of them claim reaches the static app. Same-origin serving is the
        # point: the UI, the OAuth2 callback's session cookie, and every credentialed fetch share
        # one host, so cookie-based sign-in needs no cross-origin arrangements at all.
        app.mount("/", _SPAStaticFiles(directory=frontend_dir, html=True), name="frontend")

    return app


# The server's own URL surface: an unmatched path under these prefixes is a typoed endpoint, never
# a client-side route, so the SPA fallback below must not answer it with the app shell.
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
                return await super().get_response("index.html", scope)
            raise
        if response.status_code == 404 and self._is_spa_route(path):
            return await super().get_response("index.html", scope)
        return response


app = build_fastapi_app()
