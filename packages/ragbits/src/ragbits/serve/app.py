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
import json
import logging
import os
import re
import signal
import threading
import time
from collections.abc import AsyncIterator, Iterator, Sequence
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
from rb2.auth import AUTH_SCHEMA, AuthConfig, GoogleOAuth2Provider, Principal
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

from rb2.history import replication
from rb2.history.blobs import RedbBlobStore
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
from rb2.history.memory_journal import MemoryJournalStore, PayloadCipher, journal_delta
from rb2.history.retention import ERASE_USAGE_MODES, aerase_conversation
from rb2.history.runners._common import error_summary
from rb2.history.stores.base import ConversationErasedError, ConversationOwnershipError
from rb2.history.tables import BLOB_REFS, BLOBS, CORE, CORE_SCHEMA

from .agents import AgentAdapter, ContextWindowExceededError, TurnContext, default_adapters
from .artifacts import (
    attachment_parts,
    blob_ref,
    dehydrate_attachments,
    reject_attachments,
)
from .config import allowed_origins, cors_origins_defaulted, default_agent, max_request_bytes
from .context import reset_turn_context, set_turn_context
from .epilogue import DEFAULT_EPILOGUE_BUDGET_S, Epilogue, EpilogueProducer
from .events import (
    USER_MESSAGE_EVENT,
    assistant_text_from_events,
    event_to_wire,
    last_user_message,
    new_id,
    user_message_event,
)
from .extensions import (
    Extension,
    TurnHooks,
    discover_extensions,
    extension_lifespans,
    normalize_extensions,
    ui_extension_ids,
    verify_ui_manifest,
)
from .registration import user_context_from
from .session_store import RedbSessionStore, delete_sessions
from .shares import shares_router
from .store import AguiStore, ConversationShareStore, Permission, owned_by, parse_permission

logger = logging.getLogger("serve")

# The turn's agent run is produced off the response-body call stack (see `_run_and_record`); these
# bridge the producer task to the relay generator.
_STREAM_DONE = object()  # queue sentinel: the producer has finished (or been torn down)
_STREAM_QUEUE_MAXSIZE = 256  # bounds in-memory buffering; a very slow client backpressures the run
# On graceful shutdown, how long to let in-flight background annotation tasks finish persisting
# before cancelling stragglers (so a just-committed turn's labels still land without hanging shutdown).
_SHUTDOWN_ANNOTATION_GRACE_S = 5.0
# Strong refs to in-flight producer tasks. asyncio only weakly references scheduled tasks, and a
# producer must survive to finish its teardown + persist *after* the client has gone and the relay
# generator has returned — otherwise it could be garbage-collected mid-cancellation.
_inflight_runs: set[asyncio.Task] = set()


def _cancel_inflight_runs() -> int:
    """Tear down every turn in flight — each producer records its interrupted turn as ``cancelled``
    on the way out (see ``_produce_turn``). Returns how many were cancelled."""
    tasks = [task for task in _inflight_runs if not task.done()]
    for task in tasks:
        task.cancel()
    return len(tasks)


def _cancel_inflight_runs_on_sigterm(loop: asyncio.AbstractEventLoop):
    """Chain onto SIGTERM so an in-flight turn is torn down the moment the host asks the process to
    stop — not when the SSE response it rides would have ended (never, for a run mid-generation).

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
        loop.call_soon_threadsafe(_cancel_inflight_runs)
        if callable(previous):
            previous(sig, frame)

    signal.signal(signal.SIGTERM, handle)

    def restore() -> None:
        if signal.getsignal(signal.SIGTERM) is handle:
            signal.signal(signal.SIGTERM, previous)

    return restore


class _Delivery:
    """Shared relay↔producer counter of stream frames the relay has actually yielded to the client.

    The producer reads it when persisting a *cancelled* turn so the event log records only what the
    user saw — never frames still backlogged in the bounded queue when the client disconnected.
    """

    __slots__ = ("count",)

    def __init__(self) -> None:
        self.count = 0


#: How long one extension's ``in_commit`` hook may hold the turn transaction before it is named in
#: the log. Well under ``rb2.db.database.SLOW_WRITE_TXN_SECONDS``, on purpose: that watchdog fires
#: on the whole transaction and can only say *something* held the process's one writer, which with
#: several extensions installed is not an answer anyone can act on. This budget attributes the stall
#: to an extension id. Diagnostic only — the hook is never interrupted, because it is inside the
#: turn's transaction and killing it mid-write is not a repair.
IN_COMMIT_BUDGET_S = 0.25

MAX_TITLE_LENGTH = 80  # matches the auto-title cap in _persist_turn's title_hint[:80]

_BLOB_ID_SHAPE = re.compile(r"[0-9a-f]{64}")  # a bare sha256 hexdigest (see blobs.make_ref)


class _ActiveTurns:
    """One-turn-at-a-time-per-conversation gate, replacing the old Postgres advisory lock.

    A plain in-process set is sufficient now: exactly one process owns the conversation's
    database file, so there is no cross-process writer to guard against. ``try_acquire`` and
    ``release`` run synchronously on the event loop (no await between check and add), which is
    all the atomicity a single-threaded loop needs. The producer's ``finally`` releases — a
    cancelled turn never strands the claim, mirroring the connection-close release the advisory
    lock relied on.
    """

    def __init__(self) -> None:
        self._active: set[tuple[str, str]] = set()

    def try_acquire(self, tenant_id: str, conversation_id: str) -> bool:
        key = (tenant_id, conversation_id)
        if key in self._active:
            return False
        self._active.add(key)
        return True

    def release(self, tenant_id: str, conversation_id: str) -> None:
        self._active.discard((tenant_id, conversation_id))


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


class AdapterReportedError(Exception):
    """A failure the adapter reported by *yielding* a terminal RUN_ERROR rather than raising.

    Carries no new information to the client — its message is the one already on the wire. It
    exists so the turn is classified as failed (status, ``on_turn_error`` hooks, no epilogue) on
    the paths that report errors as events: the Pydantic SDK swallows run exceptions into a
    RUN_ERROR, and the ragbits ChatInterface path maps v1's ``ErrorResponse`` onto one
    (@nb/task/0077).
    """


def _run_error_event(exc: Exception) -> RunErrorEvent:
    """Classify an agent-run failure into a RUN_ERROR the frontend can act on.

    Duck-typed on purpose — the serve layer must not import any provider SDK — so a provider's
    typed rate-limit/timeout exception is recognised by its HTTP status or class name, whichever
    SDK raised it (OpenAI ``RateLimitError``/``APITimeoutError``, an Anthropic/Claude status error,
    etc.). Rate-limit/timeout carry a short user-facing "retry" message rather than the raw provider
    string. Anything unrecognised keeps ``agent_error`` + the scrubbed ``error_summary``.

    Adapters that report a failure by *yielding* a terminal RUN_ERROR (the Pydantic path, and the
    ragbits ChatInterface path for a v1 ``ErrorResponse``) never reach this function — their event
    is already on the wire. The stream loop classifies those into an ``AdapterReportedError`` so
    the *turn* is still recorded as failed; it does not re-emit or re-word them."""
    if isinstance(exc, ContextWindowExceededError):
        # The adapter already wrote the message for the end user (and may have left compacted memory
        # in ctx.new_memory — persisted below even on error).
        return RunErrorEvent(message=str(exc), code="context_limit")
    status = getattr(exc, "status_code", None) or getattr(exc, "status", None)
    name = type(exc).__name__.lower()
    if status == 429 or "ratelimit" in name:  # noqa: PLR2004 - 429 Too Many Requests
        return RunErrorEvent(message="The model is rate-limited right now — please retry shortly.", code="rate_limited")
    if "timeout" in name or status in (408, 504):
        return RunErrorEvent(message="The model request timed out — please try again.", code="timeout")
    return RunErrorEvent(message=error_summary(exc), code="agent_error")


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
    # Serve extensions (see serve.extensions): every installed rb2.extensions distribution,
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
        schemas = {"core": CORE_SCHEMA, "auth": AUTH_SCHEMA}
        for ext in resolved_extensions.values():
            if ext.schema is not None:
                schemas[ext.id] = ext.schema
        actions = await asyncio.to_thread(apply_schemas, app.state.db, schemas)
        # With an aggregate, every committed write to a replicating table queues its envelope in
        # the same transaction (@nb/adr/0038) and the drain below empties the queue. Without one
        # the writer stays uninstalled: a local run owes nothing to anyone, and an outbox nobody
        # drains would only grow its file (@nb/adr/0032 — "without one ragbits behaves exactly as
        # it does today"; the migration path onto an aggregate is the backfill of @nb/adr/0037).
        if aggregate_target() is not None:
            replication.install(app.state.db)
        logger.info("database %s: %s", app.state.db.path, ", ".join(f"{m}={a}" for m, a in sorted(actions.items())))
        app.state.active_turns = _ActiveTurns()
        app.state.adapters = adapters if adapters is not None else default_adapters()
        # Fire-and-forget background work extensions schedule off the request path (e.g. the
        # annotations extension's after-phase classify). A strong reference keeps each task alive
        # until it finishes — an unreferenced `create_task` can be garbage-collected mid-flight;
        # the `discard` done-callback drops it once done.
        app.state.background_tasks = set()
        # Post-turn epilogue producers (see `serve.epilogue`): async hooks whose events are appended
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
        return StreamingResponse(_run_and_record(request.app, payload, principal), media_type="text/event-stream")

    async def _run_and_record(app: FastAPI, payload: RunAgentInput, principal: Principal) -> AsyncIterator[str]:
        """Relay one turn's SSE frames to the client from a decoupled producer task.

        The agent run lives in ``_produce_turn``, spawned as an independent asyncio task, and reaches
        this generator only through ``queue``. That decoupling is what makes "stop" actually stop the
        agent (@nb/adr/0013): the UI's stop just aborts the browser fetch, so the *only* backend
        signal is the disconnect, on which Starlette cancels *this* generator inside an anyio cancel
        scope that re-delivers cancellation on every ``await``. An SDK's own teardown ``await`` (e.g.
        terminating the Claude CLI subprocess) run on this call stack would be re-cancelled before it
        completes, and the process would linger, burning tokens. The producer runs off this stack, so
        cancelling it is a plain one-shot ``Task.cancel()`` whose teardown/persist awaits run to
        completion.
        """
        queue: asyncio.Queue = asyncio.Queue(maxsize=_STREAM_QUEUE_MAXSIZE)
        delivery = _Delivery()
        task = asyncio.create_task(_produce_turn(app, payload, principal, queue, delivery))
        _inflight_runs.add(task)
        task.add_done_callback(_inflight_runs.discard)
        try:
            while True:
                item = await queue.get()
                if item is _STREAM_DONE:
                    break
                yield item
                # Count the frame only after `yield` returns: a disconnect raises inside the yield
                # before this line, so a frame the client never received is never counted. The
                # producer persists only `delivery.count` frames when the turn is cancelled.
                delivery.count += 1
        finally:
            # If the client disconnected, Starlette cancels this generator here. Cancel the producer
            # so the agent run is torn down (subprocess killed / stream aborted) and recorded as
            # cancelled — rather than running to completion server-side on a reply nobody will read.
            if not task.done():
                task.cancel()

    async def _produce_turn(
        app: FastAPI, payload: RunAgentInput, principal: Principal, queue: asyncio.Queue, delivery: _Delivery
    ) -> None:
        """Run one agent turn to completion and record it, pushing encoded SSE frames onto ``queue``.

        Runs as its own task (see ``_run_and_record``) so a client disconnect can cancel it cleanly:
        ``except CancelledError`` tears the adapter stream down and records the interrupted turn as
        ``status='cancelled'``. Because this is a plain one-shot task cancellation (not the relay's
        re-delivering anyio scope), the ``aclose`` and persist awaits that follow complete.
        """
        encoder = EventEncoder()
        tenant_id = principal.tenant_key
        conversation_id = payload.thread_id or new_id()

        db: Database = app.state.db
        turn_claimed = False  # the _ActiveTurns gate was acquired and must be released
        adapter: AgentAdapter | None = None
        ctx: TurnContext | None = None
        buffered: list[dict] = []
        author: tuple[str, str | None] | None = None  # set only when a write grantee, not the owner, is replying
        authorized_owner: str | None = None  # the conversation's owner, when that is not the writer
        user = None
        error: Exception | None = None
        cancelled = False  # the run was torn down mid-stream — drives the recorded status
        relay_gone = False  # the client disconnected (any point) — drives end-of-stream signalling
        started = time.perf_counter()
        try:
            store = AguiStore(db)
            row = await store.aget_conversation(tenant_id, conversation_id)
            if row is not None:
                owned = owned_by(row["user_id"], principal.user_id, allow_null_owner=auth_disabled())
                if auth_disabled():
                    permission = Permission.WRITE if owned else Permission.NONE
                else:
                    permission = await asyncio.to_thread(
                        ConversationShareStore(db).effective_permission,
                        tenant_id,
                        conversation_id,
                        principal.user_id,
                        is_owner=owned,
                    )
                if not permission.can_write:
                    # Someone reusing a thread_id they may not write to — either not theirs at all, or
                    # shared with them read-only. Both refuse identically: a read grantee already
                    # knows the conversation exists, so there is nothing to conceal, and "not found"
                    # is the code the client already handles. Getting get_conversation to stay
                    # tenant-only (not owner-filtered) matters here — an owner-filtered None would
                    # look identical to "brand new," and ensure_conversation's ON CONFLICT DO NOTHING
                    # would then silently append this turn into the real row under the wrong assumed
                    # sdk instead of refusing outright.
                    await queue.put(encoder.encode(RunErrorEvent(message="conversation not found", code="not_found")))
                    return

                if not owned:
                    # A write grantee replying in someone else's conversation: stamp the turn with who
                    # wrote it, so replay doesn't attribute it to whoever is reading. Looked up only
                    # on this branch — the owner's own turns need no author (absent means "the owner"),
                    # which keeps the common single-writer path at zero extra queries.
                    who = (await AuthSessionStore(db).get_users_by_ids([principal.user_id])).get(principal.user_id)
                    author = (principal.user_id, (who.name or who.email) if who else principal.email)
                    # The persist re-checks ownership under the row lock; tell it whose conversation
                    # this turn was authorized against, or it would read as an ownership violation
                    # and silently drop the grantee's turn.
                    authorized_owner = row["user_id"]

            # A write-shared conversation has more than one possible author, so two turns can now
            # race. Persistence itself is safe (seq allocation and the memory journal's base-seq
            # re-check both run inside the turn's write transaction), but two agent runs reasoning
            # over the same memory concurrently would interleave into nonsense. Refuse the second
            # rather than queue it: the writer can see the other person is mid-reply and try
            # again, which is honest, where a silent wait behind an arbitrarily long agent run is
            # not. Released in the finally below, so a cancelled turn never strands the claim.
            #
            # Outside the `row is not None` branch on purpose: two POSTs carrying the same *fresh*
            # thread_id (a double-submit, or a client retrying a request whose response it never
            # saw) both find no row, and would otherwise both run an agent over the same memory and
            # race to create the conversation. The gate keys on the id, not on the row, so it
            # serialises them exactly as it does two turns of an existing conversation.
            turn_claimed = app.state.active_turns.try_acquire(tenant_id, conversation_id)
            if not turn_claimed:
                await queue.put(
                    encoder.encode(
                        RunErrorEvent(
                            message="someone else is replying in this conversation — try again in a moment",
                            code="conversation_busy",
                        )
                    )
                )
                return

            # The conversation's SDK is pinned on first contact: agent memory is not portable
            # across SDKs, so a later `forwardedProps.agent` cannot re-route an old conversation.
            forwarded = payload.forwarded_props if isinstance(payload.forwarded_props, dict) else {}
            requested = forwarded.get("agent") or default_agent()
            sdk = row["sdk"] if row else str(requested)
            adapter = app.state.adapters.get(sdk)
            if adapter is None and row is None and not forwarded.get("agent") and app.state.adapters:
                # No explicit selection and the env default isn't served here (e.g. a RagbitsApp
                # with its own registry): the first registered agent is the default.
                sdk, adapter = next(iter(app.state.adapters.items()))
            if adapter is None:
                await queue.put(
                    encoder.encode(RunErrorEvent(message=f"unknown agent adapter: {sdk}", code="unknown_agent"))
                )
                return

            blobs = RedbBlobStore(db)
            ctx = TurnContext(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                run_input=payload,
                principal=principal,
                owner_user_id=authorized_owner,
                blob_store=blobs,
            )
            if row:
                ctx.session_id = row["provider_session_id"]
                # The journal is a conversation's ONLY agent-memory source (blob memory is gone);
                # an empty journal means a fresh start. Unconditional: adapters that don't use
                # ctx.memory (the Claude SDK resumes through its native session store) simply
                # never have journal rows, so this is one empty SELECT for them.
                journal = MemoryJournalStore(db, app.state.memory_cipher)
                materialized = await journal.amaterialize(tenant_id, conversation_id)
                if materialized is not None:
                    ctx.memory, ctx.journal_base_seq = materialized
            if getattr(adapter, "needs_session_store", False):
                # The SDK mirrors transcript entries *during* the run, each append its own small
                # write transaction — necessarily outside the turn's persist transaction (they
                # happen while the agent is still streaming), which is why the dropped-turn path
                # keeps a compensating cleanup for these rows.
                ctx.session_store = RedbSessionStore(db, tenant_id, conversation_id)

            user = last_user_message(payload)
            if user:
                parts = attachment_parts(payload)
                # Reject abusive uploads before running the agent — oversized parts, inline data
                # smuggled through a url source, too many/too large in aggregate. The client cap is
                # advisory; this is the server-side backstop. Nothing is streamed, persisted, or run.
                rejection = reject_attachments(parts)
                if rejection is not None:
                    message, code = rejection
                    await queue.put(encoder.encode(RunErrorEvent(message=message, code=code)))
                    return
                # Uploaded files are dehydrated to tenant blob refs so the log carries references,
                # not base64 (@nb/domain Blob); the live model still sees the inline bytes via the
                # adapter's run_input. Done off-thread — dehydration writes blob rows. The stored
                # refs land on ctx.blob_refs so _persist_turn links them to this conversation —
                # that link is what entitles the owner to download them later (GET /blobs).
                attachments, stored_refs = await asyncio.to_thread(dehydrate_attachments, parts, blobs, tenant_id)
                ctx.blob_refs.extend(stored_refs)
                # The log-only record of the turn's input — never streamed back (the client
                # already displays what it typed), but replay needs it.
                buffered.append(
                    event_to_wire(user_message_event(*user, attachments=attachments or None, author=author))
                )

            if row is None:
                # First contact: register the conversation before a single token streams, so a client
                # acting on this reply finds a conversation to act on (@nb/task/0020). Only when the
                # row is missing — on a continuation there is nothing to create, and skipping keeps
                # the common path free of an extra lock round-trip. `adapter.sdk` (not the registry
                # key) is what _persist_turn pins, and the pin lands on whichever INSERT wins the
                # first insert, so both paths must name it identically or a continuation would
                # look up an sdk that was never registered.
                await asyncio.to_thread(_register_conversation, db, adapter.sdk, ctx, user[1] if user else None)

            # Pre-stream extension hooks (e.g. the annotations extension's `before`-phase classify,
            # whose labels the agent reads via `UserContext.annotations`). Best-effort: a failure
            # here must never break or fail the turn. Awaited on the loop, so a hook's async work
            # aborts mid-flight if the client disconnects during this pre-response step.
            ctx.user_text = user[1] if user else None
            for _ext_id, hooks in app.state.turn_hooks:
                try:
                    await hooks.before_turn(ctx, db)
                except Exception:
                    logger.exception("before-turn hook failed (conversation=%s)", conversation_id)

            agen = adapter.stream(ctx)
            # The turn's identity, readable ambiently from agent tool code (rb2.current_context())
            # — set here, once for every adapter shape, so bring-your-own-agent tools get it too.
            context_token = set_turn_context(user_context_from(ctx))
            # Extension turn scopes (e.g. an observability span) wrap the whole stream so their
            # duration is the turn's latency; ctx outputs (usage, model) are filled by exit time.
            with contextlib.ExitStack() as turn_scopes:
                for _ext_id, hooks in app.state.turn_hooks:
                    turn_scopes.enter_context(hooks.turn_scope(ctx))
                try:
                    async for event in agen:
                        # An adapter may *yield* a terminal RUN_ERROR instead of raising: the
                        # Pydantic SDK swallows its run exception into an event, and the ragbits
                        # ChatInterface path turns a v1 ``ErrorResponse`` into one. Either way the
                        # turn failed, and without noticing here it would record as `active` and
                        # collect post-commit hooks and an epilogue for a reply that never landed
                        # (@nb/task/0077). The adapter's own message is already on the wire, so
                        # this only classifies — it does not emit a second error event.
                        if isinstance(event, RunErrorEvent) and error is None:
                            error = AdapterReportedError(event.message or "the agent run failed")
                            for _ext_id, hooks in app.state.turn_hooks:
                                try:
                                    hooks.on_turn_error(ctx, error)
                                except Exception:
                                    logger.exception("turn-error hook failed (conversation=%s)", conversation_id)
                        buffered.append(event_to_wire(event))
                        await queue.put(encoder.encode(event))  # backpressure: a slow client paces the run
                except asyncio.CancelledError:
                    # Client disconnected: the relay cancelled us. Fall through to the aclose below
                    # (deterministic teardown — e.g. the Claude subprocess is terminated) and record the
                    # interrupted turn. Caught, not re-raised, so this task's single teardown+persist runs.
                    cancelled = True
                    relay_gone = True
                except Exception as exc:  # surface as an AG-UI run error, then record the failed turn
                    if error is not None:
                        # The adapter already reported this turn's failure by yielding a terminal
                        # RUN_ERROR (classified above): hooks fired then, and the client holds the
                        # adapter's own message. Re-running the hooks would double-count the one
                        # failure, and a second error event would contradict the terminal one — so
                        # this raise (generator teardown noise, usually) is logged and nothing more.
                        logger.exception(
                            "agent generator raised after reporting a RUN_ERROR (conversation=%s)", conversation_id
                        )
                    else:
                        error = exc
                        for _ext_id, hooks in app.state.turn_hooks:
                            try:
                                hooks.on_turn_error(ctx, exc)
                            except Exception:
                                logger.exception("turn-error hook failed (conversation=%s)", conversation_id)
                        logger.exception("agent run failed (conversation=%s)", conversation_id)
                        error_event = _run_error_event(exc)
                        buffered.append(event_to_wire(error_event))
                        await queue.put(encoder.encode(error_event))
                finally:
                    reset_turn_context(context_token)
                    # Close the adapter generator chain so each SDK's own cleanup runs now (kill the CLI
                    # subprocess / abort the httpx stream) rather than lingering until GC finalization.
                    try:
                        await agen.aclose()
                    except asyncio.CancelledError:
                        # The client disconnected while the SDK was tearing down — possibly *after* the
                        # stream completed. suppress(Exception) would let this BaseException unwind past
                        # the persist below, dropping a fully-delivered turn's record; instead fall into
                        # the cancelled bookkeeping so the turn is still a recorded turn.
                        cancelled = True
                        relay_gone = True
                    except Exception:  # teardown noise must not mask the run's own outcome
                        pass

            if cancelled:
                # The adapter's post-stream finalize never ran, so usage/memory are only partial; a
                # cancelled turn deliberately does not advance conversation memory (@nb/adr/0013).
                usage = dict(ctx.usage)
                usage["status"] = "cancelled"
            elif error:
                # The class name only — a stable code for metrics. The full text is in the server log
                # and the client's RUN_ERROR; persisted into `turns` it would outlive erasure (usage
                # rows are tombstoned, not deleted) carrying provider/content fragments.
                usage = {"status": "error", "error": type(error).__name__}
            else:
                usage = dict(ctx.usage)
            usage["latency_ms"] = int((time.perf_counter() - started) * 1000)

            if cancelled:
                # Record only the frames the relay actually delivered, plus the log-only user message
                # (buffered first, so it precedes the stream frames). Frames still sitting in the
                # bounded queue were produced but never yielded; persisting them would replay content
                # past the user's visible stop point. The relay has stopped by now (it cancelled us),
                # so `delivery.count` is final and the delivered stream frames are buffered[user:] in
                # order — a single contiguous prefix.
                user_event_count = 1 if user else 0
                events_to_persist = buffered[: user_event_count + delivery.count]
            else:
                events_to_persist = buffered

            # Persist the turn. A client can disconnect *during* this step — the stream has finished
            # but the end-of-stream sentinel isn't queued yet — which cancels this task. The worker
            # runs the whole write transaction in a thread and can't be interrupted; letting the
            # cancellation unwind here would drop the await while the transaction still runs.
            # Shield the worker and await it to completion even under cancellation.
            # It returns the committed turn_index (None when the turn was dropped) for annotation.
            turn_index: int | None = None
            persist = asyncio.ensure_future(
                asyncio.to_thread(
                    _persist_turn,
                    db,
                    adapter.sdk,
                    payload.run_id,
                    ctx,
                    events_to_persist,
                    usage,
                    user[1] if user else None,
                    "cancelled" if cancelled else ("error" if error else "active"),
                    app.state.memory_cipher,
                    app.state.turn_hooks,
                )
            )
            try:
                turn_index = await asyncio.shield(persist)
            except asyncio.CancelledError:
                # Client vanished mid-persist. Our one-shot cancel was consumed by the shield; the
                # worker keeps running (shielded), so await it out before the connection is closed.
                relay_gone = True
                try:
                    turn_index = await persist
                except Exception:
                    logger.exception(
                        "turn persistence failed after client disconnect (conversation=%s)", conversation_id
                    )

            # Post-commit hooks + epilogue, for a committed turn (turn_index is not None) that
            # wasn't cancelled or errored — a stop must not kick off fresh post-turn work
            # (@nb/adr/0013), and an errored turn gets no follow-up (its pre-response state, e.g.
            # the annotations extension's `before`-phase labels, already landed atomically inside
            # the persist transaction via `in_commit`). Only "active" turns reach this block, so
            # the `Epilogue.status` handed to producers is always "active" today.
            if turn_index is not None and not cancelled and error is None:
                ctx.assistant_text = assistant_text_from_events(events_to_persist)

                # After-commit hooks + epilogue, under ONE wall-clock budget (@nb/adr/0019 amended)
                # so a slow hook or producer can never hold the response open indefinitely
                # (@nb/adr/0013). Hooks run first — an extension that computes state for producers
                # (e.g. the annotations extension's inline classify) hands it over via `ctx.extras`
                # — then the producers. Everything is best-effort: whatever raises is logged and
                # skipped, on budget expiry the rest is dropped and the stream still closes; the
                # turn stays committed. NOTE: epilogue events are emitted live only — not in
                # `events_to_persist` (already committed), so they do not replay on history reload;
                # durable state must live elsewhere, e.g. `metadata.annotations` (@nb/task/0047).
                if app.state.turn_hooks or app.state.epilogue:

                    async def _emit(wire_event: Any) -> None:
                        await queue.put(encoder.encode(wire_event))

                    async def _emit_epilogue() -> None:
                        # The annotations extension's after-commit handoff: this turn's applied
                        # labels and the stored state before it (for producers that diff).
                        handoff = ctx.extras.get("annotations") or {}
                        epi = Epilogue(
                            tenant_id=ctx.tenant_id,
                            conversation_id=ctx.conversation_id,
                            turn_index=turn_index,
                            user_text=ctx.user_text,
                            assistant_text=ctx.assistant_text or "",
                            annotations=handoff.get("applied") or {},
                            previous_annotations=handoff.get("previous"),
                            # Always "active": the guard above already excluded cancelled/errored turns.
                            status="active",
                        )
                        for produce in app.state.epilogue:
                            try:
                                for wire_event in (await produce(epi)) or []:
                                    await _emit(wire_event)
                            except asyncio.CancelledError:
                                raise
                            except Exception:
                                logger.exception("epilogue producer failed (conversation=%s)", conversation_id)

                    async def _post_commit() -> None:
                        for _ext_id, hooks in app.state.turn_hooks:
                            try:
                                await hooks.after_commit(ctx, turn_index, _emit)
                            except asyncio.CancelledError:
                                raise
                            except Exception:
                                logger.exception("after-commit hook failed (conversation=%s)", conversation_id)
                        if app.state.epilogue:
                            await _emit_epilogue()

                    try:
                        await asyncio.wait_for(_post_commit(), timeout=app.state.epilogue_budget_s)
                    except asyncio.TimeoutError:
                        logger.warning(
                            "epilogue budget exceeded (%.1fs); dropped remaining follow-up (conversation=%s)",
                            app.state.epilogue_budget_s,
                            conversation_id,
                        )
                    except asyncio.CancelledError:
                        # Client vanished during the hooks/emit — the turn is already
                        # committed, so just stop (no card). Fall through to the finally.
                        relay_gone = True
        except Exception:
            # Everything mid-stream is already handled above (the adapter loop's `except Exception`
            # runs the persist path); what lands here is pre-stream setup — connect, conversation
            # load, memory fetch, dehydration — or the persist tail itself. Without this the
            # stream would end with zero events and the exception would surface only as asyncio's
            # GC-time "Task exception was never retrieved". Log it and close the stream with a
            # generic RUN_ERROR: no str(exc) to the client — setup failures quote DSNs and refs.
            logger.exception("turn failed outside the stream (conversation=%s)", conversation_id)
            if not relay_gone:
                with contextlib.suppress(asyncio.QueueFull):
                    queue.put_nowait(
                        encoder.encode(
                            RunErrorEvent(message="internal error while running the turn", code="internal_error")
                        )
                    )
        finally:
            if turn_claimed:
                app.state.active_turns.release(tenant_id, conversation_id)
            # Signal end-of-stream. When the client is gone nobody drains the queue, so an awaiting
            # put would block this task forever — drop the sentinel non-blockingly (the relay doesn't
            # need it, it already stopped). Otherwise the relay is still draining, so await to
            # guarantee delivery even if a slow client left the (bounded) queue full.
            if relay_gone:
                with contextlib.suppress(asyncio.QueueFull):
                    queue.put_nowait(_STREAM_DONE)
            else:
                await queue.put(_STREAM_DONE)

    # --- history endpoints ---------------------------------------------------------------------

    async def _claim_pending_shares(db: Database, principal: Principal) -> None:
        """Turn any share addressed to this principal's email into a real grant (@nb/adr/0022).

        Called from the two conversation reads rather than from the auth backend's sign-in upsert:
        the auth package must not import the history/serve store, and this way a share invited *while*
        someone is already signed in is picked up on their next list refresh instead of waiting for a
        re-login. One indexed lookup that normally matches nothing.

        Gated on ``email_verified`` — an unverified (or embed-token, which carries none) principal
        must never claim a grant addressed to an address it has not proven. That is the same rule
        ``derive_tenant_key`` applies before letting an ``hd`` claim place someone in a tenant, and
        it is the one check standing between "invite by email" and "claim anyone's invite".
        """
        if auth_disabled() or not principal.email or not principal.email_verified:
            return
        await asyncio.to_thread(
            ConversationShareStore(db).claim_pending_shares,
            principal.tenant_key,
            principal.user_id,
            principal.email,
        )

    @app.get("/api/conversations")
    async def list_conversations(request: Request, principal: Principal = Depends(get_principal)) -> dict:
        """The caller's conversations, latest first: their own (``owned: true``) plus any shared
        *with* them (``owned: false``, ``shared_by`` naming the owner, ``permission`` saying whether
        they may reply, ``unseen`` badging one they have not opened yet). Sharing is 503'd under
        ``RAGBITS_AUTH_DISABLED``, so the shared list is empty there — the extra query is skipped."""
        tenant_id = principal.tenant_key
        db = request.app.state.db
        # Before listing, not after: a share invited by email lands here the first time the
        # recipient's app loads, which is the whole point of not mailing them a link.
        await _claim_pending_shares(db, principal)
        owned = await AguiStore(db).alist_conversations(tenant_id, principal.user_id, allow_null_owner=auth_disabled())
        shared = (
            []
            if auth_disabled()
            else await asyncio.to_thread(ConversationShareStore(db).list_shared_with, tenant_id, principal.user_id)
        )
        # Resolve the sharers' display identities ("shared by Alice", not "shared by
        # google_1076…") — one batch lookup, only when something is shared at all.
        sharers = (
            await AuthSessionStore(db).get_users_by_ids(sorted({r["shared_by"] for r in shared})) if shared else {}
        )

        def _shared_by_display(user_id: str) -> str:
            who = sharers.get(user_id)
            return (who.name or who.email or user_id) if who else user_id

        def _summary(r: dict, *, owned: bool) -> dict:
            return {
                "conversation_id": r["conversation_id"],
                "title": r["title"],
                "sdk": r["sdk"],
                "status": r["status"],
                "created_at": r["created_at"].isoformat(),
                "updated_at": r["updated_at"].isoformat(),
                "owned": owned,
                "shared_by": None if owned else _shared_by_display(r["shared_by"]),
                # An owner always has full reach and nothing to be notified about; for a shared
                # row, `unseen` is what badges "someone just shared this with you" in the
                # sidebar. Only a personal grant is badgeable (`via_grant`): a conversation
                # reachable purely because the org link is open has no grant row to stamp, and
                # an org-wide door is a standing affordance rather than a notification
                # addressed to anyone.
                "permission": Permission.WRITE.value if owned else parse_permission(r["permission"]).value,
                "unseen": False if owned else bool(r["via_grant"]) and r["seen_at"] is None,
            }

        payload = {
            "conversations": [_summary(r, owned=True) for r in owned] + [_summary(r, owned=False) for r in shared]
        }
        for _ext_id, hooks in request.app.state.turn_hooks:
            payload = await hooks.augment_conversation_list(principal, db, payload)
        return payload

    @app.get("/api/conversations/{conversation_id}")
    async def get_conversation(
        conversation_id: str, request: Request, principal: Principal = Depends(get_principal)
    ) -> dict:
        """Turn-grouped replay: the stored AG-UI events, exactly as they went over the wire.

        Replaying each turn's ``events`` through the frontend's AG-UI mapper reconstructs the
        assistant side; ``user`` carries the turn's input (from the log-only user-message event).
        ``feedback`` rides along (keyed by message id) so a reloaded conversation shows the thumbs the
        user already gave — a second round trip for it would only invite a flash of un-lit buttons.

        Readable by the owner, by anyone the owner shared it with, or by any member of the
        organization while a live org link exists (@nb/adr/0022); anyone else reads as 404, same as a
        wrong id. ``permission`` tells the widget how much to enable — ``write`` renders the composer,
        ``read`` renders the transcript alone — and ``owned`` still gates the owner-only affordances
        (rename, delete, ratings). A non-owner sees no ``feedback``: the owner's ratings are the
        owner's, not part of what any share grants.
        """
        tenant_id = principal.tenant_key
        db = request.app.state.db
        # A deep link into a conversation shared by email must work on first click, before the
        # sidebar has ever loaded — so the claim runs here too.
        await _claim_pending_shares(db, principal)
        store = AguiStore(db)
        row = await store.aget_conversation(tenant_id, conversation_id)
        if row is None:
            raise HTTPException(status_code=404, detail="unknown conversation")
        owned = owned_by(row["user_id"], principal.user_id, allow_null_owner=auth_disabled())
        if auth_disabled():
            # Sharing is 503'd under the dev escape hatch, so no grant or link can legitimately
            # exist there; ownership is the whole answer (mirrors the list route's skip).
            permission = Permission.WRITE if owned else Permission.NONE
        else:
            permission = await asyncio.to_thread(
                ConversationShareStore(db).effective_permission,
                tenant_id,
                conversation_id,
                principal.user_id,
                is_owner=owned,
            )
        if not permission.can_read:
            raise HTTPException(status_code=404, detail="unknown conversation")
        if not owned and not auth_disabled():
            # First open clears the "new share" badge. A no-op for a link-only reader, who has no
            # grant row — nothing was addressed to them personally to mark as seen.
            await asyncio.to_thread(
                ConversationShareStore(db).mark_share_seen, tenant_id, conversation_id, principal.user_id
            )
        event_rows = await store.aload_events(tenant_id, conversation_id)

        turns: list[dict] = []
        by_index: dict[int, dict] = {}
        for event_row in event_rows:
            turn = by_index.get(event_row["turn_index"])
            if turn is None:
                turn = {"turn_index": event_row["turn_index"], "user": None, "events": []}
                by_index[event_row["turn_index"]] = turn
                turns.append(turn)
            event = event_row["event"]
            if event.get("type") == "CUSTOM" and event.get("name") == USER_MESSAGE_EVENT:
                turn["user"] = event.get("value")
            else:
                turn["events"].append(event)
        payload = {
            "conversation_id": row["conversation_id"],
            "title": row["title"],
            "sdk": row["sdk"],
            "status": row["status"],
            "owned": owned,
            "permission": permission.value,
            "turns": turns,
        }
        # Extension enrichment — e.g. rb2-feedback merges the owner's stored ratings in, so
        # replay shows the thumbs the user already gave.
        for _ext_id, hooks in request.app.state.turn_hooks:
            payload = await hooks.augment_conversation(principal, db, payload)
        return payload

    # --- artifact download -----------------------------------------------------------------------

    @app.get("/blobs/{blob_id}")
    async def get_blob(blob_id: str, request: Request, principal: Principal = Depends(get_principal)) -> Response:
        """Download an artifact's bytes. Readable by the conversation's owner OR anyone it is shared
        with — by grant or by a live org link (@nb/adr/0022); a ref belonging to another tenant, or to
        a conversation the caller can neither own nor read via a share, 404s. Sharing this download is
        what lets images and artifacts in a shared conversation load for its recipients.

        The URL is what ``ragbits.artifact`` events and user-message attachment refs point at; the
        bytes live in the blob store, never in the event log (@nb/domain Blob).

        Served as a forced download (``Content-Disposition: attachment`` + ``nosniff``): a blob's
        media type is client- or agent-supplied, so an uploaded ``text/html`` / SVG must never render
        inline on this (cookie-authenticated) origin."""
        if _BLOB_ID_SHAPE.fullmatch(blob_id) is None:
            # Every real id is a bare sha256 hexdigest (blobs.make_ref) — anything else can't
            # exist, so it 404s here instead of reaching the ownership/data queries.
            raise HTTPException(status_code=404, detail="unknown blob")
        tenant_id = principal.tenant_key
        ref = blob_ref(blob_id)
        db = request.app.state.db
        try:
            store = AguiStore(db)
            can_read = await store.aowns_blob(tenant_id, ref, principal.user_id, allow_null_owner=auth_disabled())
            if not can_read and not auth_disabled():
                can_read = await asyncio.to_thread(
                    ConversationShareStore(db).blob_is_shared_with, tenant_id, ref, principal.user_id
                )
            if not can_read:
                raise HTTPException(status_code=404, detail="unknown blob")
            data, media_type = await RedbBlobStore(db).aget(ref, tenant_id=tenant_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="unknown blob") from exc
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


def _register_conversation(db: Database, sdk: str, ctx: TurnContext, title_hint: str | None) -> bool:
    """Land the conversation's registry row (and its first-turn title) before the agent runs.

    Everything else about a turn is still written by ``_persist_turn`` once the stream ends. This
    only creates the row a client needs in order to act on the reply it is already looking at: the
    feedback write is gated on ``EXISTS (SELECT 1 FROM conversations ...)``, so a thumb pressed the
    instant a first reply finishes used to 404 against a conversation that provably existed on the
    user's screen (@nb/task/0016's persist race). The row now exists from the first token.

    Deliberately narrow. Three things it must NOT do, each a way to break something that works:

    - **No journal write.** ``_persist_journal_memory`` writes a full-state checkpoint instead of
      the adapter's delta whenever the journal head moved since the turn loaded its memory. A
      turn-start append would move the head every time, silently degrading every turn to a
      checkpoint and undoing the per-turn deltas @nb/adr/0015's journal exists for. Nothing here
      touches ``memory_journal``.
    - **No ``agui_events`` or ``turns`` row.** ``next_turn_index`` allocates from the MAX over both
      tables under the persist lock; a row written here would consume index N and leave the rest of
      the exchange at N+1, rendering one turn as two. The event log stays buffered to the end.
    - **No long-held transaction.** Entered and left immediately rather than kept open across the
      run: redb has ONE writer, so a write transaction held for the whole agent run would stall
      every other conversation's persistence process-wide, and an erase landing mid-run could not
      land at all.

    Uses ``store.turn()`` rather than a bare ``ensure_conversation`` so the row is created under
    the same erased/ownership guards the persist path takes — one set of invariants, not two.
    Returns False when those guards refuse: an erased gravestone (which ``get_conversation``
    reports as nonexistent, hence the caller's ``row is None``), or a conversation another user
    created since the stream-start owner check. Neither is fatal here — the turn runs on and
    ``_persist_turn`` raises the same error under the same guard, dropping it exactly as it does
    today. Registration closes a race; it is not a new gate.
    """
    store = AguiStore(db, sdk=sdk)
    # Same derivation as ``_persist_turn`` — the owner this turn was authorized against, not the
    # writer. A write-shared conversation (@nb/adr/0022) is legitimately continued by someone who
    # does not own it; passing the writer would make store.turn() refuse the registration as an
    # ownership violation and lose the row this function exists to create.
    owner_user_id = ctx.owner_user_id or (ctx.principal.user_id if ctx.principal else None)
    try:
        with store.turn(ctx.tenant_id, ctx.conversation_id, owner_user_id=owner_user_id):
            # turn() itself does the create-if-missing and the guarded erased/ownership checks;
            # the title is the only extra write, so a run killed mid-stream leaves a conversation
            # the user can recognise in the sidebar instead of an untitled empty one. Idempotent
            # (only when no title is set), which keeps _persist_turn's own call a no-op afterwards.
            if title_hint:
                store.set_title_if_empty(ctx.tenant_id, ctx.conversation_id, title_hint[:MAX_TITLE_LENGTH])
    except (ConversationErasedError, ConversationOwnershipError) as exc:
        logger.info("skipping turn-start conversation registration (conversation=%s): %s", ctx.conversation_id, exc)
        return False
    return True


def _persist_turn(
    db: Database,
    sdk: str,
    run_id: str | None,
    ctx: TurnContext,
    wire_events: list[dict],
    usage: dict,
    title_hint: str | None,
    status: str,
    memory_cipher: PayloadCipher | None = None,
    turn_hooks: Sequence[tuple[str, TurnHooks]] = (),
) -> int | None:
    """ONE write transaction per turn (events + usage + llm_calls + blob links + memory + session
    id + the conversation's status + extension in-commit hooks), like the runners.

    Returns the committed ``turn_index`` so the caller can run the post-commit hooks and epilogue
    against it, or ``None`` when the turn was dropped.

    A conversation erased while this run was streaming (the delete landed between load and
    persist), or created and owned by *another user* since the stream-start ownership check,
    raises from ``store.turn()`` — the gravestone must not be resurrected, and the turn must not
    append into someone else's conversation. Either way the turn's persistence is dropped (for an
    erase, losing the in-flight turn is the intended outcome), including any Claude session rows
    the SDK mirrored mid-run in its own small transactions; ``None`` is returned so no annotation
    is scheduled. Journal-mode memory writes need no such cleanup: they happen inside this
    transaction, so the abort drops them with everything else."""
    store = AguiStore(db, sdk=sdk)
    # The owner this turn was authorized against — the conversation's existing owner when continuing
    # one, the writer themselves when this turn creates it. Not simply the writer: a write-shared
    # conversation (@nb/adr/0022) is legitimately continued by someone who does not own it, and
    # passing the writer here would make store.turn() drop every such turn as an ownership violation.
    owner_user_id = ctx.owner_user_id or (ctx.principal.user_id if ctx.principal else None)
    # Who to bill this turn to (@nb/task/0055): the *writer*, which for a write-shared conversation
    # is not the owner above. Written on every serve turn, not only when the two differ — the erase
    # tombstone rewrites `conversation_id`, so a NULL here could never afterwards be resolved back to
    # an owner, and "cost by actor" would grow a join it cannot satisfy.
    actor_user_id = ctx.principal.user_id if ctx.principal else None
    try:
        with store.turn(ctx.tenant_id, ctx.conversation_id, owner_user_id=owner_user_id) as txn:
            if ctx.owner_user_id is not None and ctx.principal is not None:
                # A write grantee's run was authorized at stream start, minutes ago. Re-check
                # inside the persist transaction: an owner who revokes mid-stream expects that to
                # take effect, and without this the turn still lands — leaving a message in their
                # transcript that the writer can no longer even see. Only on the grantee branch,
                # so an owner's own turn (which nobody can revoke) still costs nothing.
                still_allowed = ConversationShareStore(db).effective_permission(
                    ctx.tenant_id, ctx.conversation_id, ctx.principal.user_id, is_owner=False
                )
                if not still_allowed.can_write:
                    raise ConversationOwnershipError(
                        f"write access to conversation {ctx.conversation_id!r} was revoked during the run "
                        "— refusing to persist into it"
                    )
            turn_index = store.next_turn_index(ctx.tenant_id, ctx.conversation_id)
            store.append_events(ctx.tenant_id, ctx.conversation_id, turn_index, run_id, wire_events)
            store.append_usage(
                ctx.tenant_id,
                ctx.conversation_id,
                turn_index,
                ctx.provider,
                ctx.model,
                usage,
                actor_user_id=actor_user_id,
            )
            if ctx.blob_refs:
                store.link_blobs(ctx.tenant_id, ctx.conversation_id, ctx.blob_refs)
            if ctx.llm_calls:
                store.append_llm_calls(ctx.tenant_id, ctx.conversation_id, turn_index, ctx.llm_calls)
            if ctx.new_memory_checkpoint is not None or ctx.new_memory_entries or ctx.new_memory is not None:
                _persist_journal_memory(db, ctx, memory_cipher, txn)
            if ctx.new_session_id:
                store.set_provider_session_id(ctx.tenant_id, ctx.conversation_id, ctx.new_session_id)
            if title_hint:
                store.set_title_if_empty(ctx.tenant_id, ctx.conversation_id, title_hint[:MAX_TITLE_LENGTH])
            # How the run ended, in the same transaction as the run itself. Written before the
            # extension hooks so a hook reads the status the turn is about to commit, and inside
            # the transaction because a turn's outcome is part of the turn: a separate write would
            # cost a third fsync on the process-wide writer, and a crash in the gap between the two
            # commits would leave a finished conversation reading `active` forever. A dropped turn
            # (erased/ownership) aborts this along with everything else, which is what we want —
            # there is no outcome to record for an exchange that was never recorded.
            store.set_status(ctx.tenant_id, ctx.conversation_id, status)
            # Extension in-commit hooks: same atomicity as the turn (e.g. the annotations
            # extension lands the `before`-phase labels with the turn they describe). The view is
            # re-scoped per hook, so each extension writes only its own tables. A hook that
            # raises aborts the whole turn's persistence — the documented contract: only raise to
            # refuse the turn.
            for ext_id, hooks in turn_hooks:
                hook_started = time.monotonic()
                hooks.in_commit(ctx, txn.scoped(ext_id), turn_index)
                held = time.monotonic() - hook_started
                if held > IN_COMMIT_BUDGET_S:
                    # The writer is exclusive and process-wide, so this hook delayed every other
                    # conversation's persistence by `held`. Name it: the symptom (turns stalling
                    # everywhere) surfaces nowhere near the extension that caused it.
                    logger.warning(
                        "extension %r held the turn transaction for %.2fs in in_commit "
                        "(conversation=%s, budget=%.2fs) — every other write in the process waited "
                        "on it; move the slow part to before_turn or after_commit",
                        ext_id,
                        held,
                        ctx.conversation_id,
                        IN_COMMIT_BUDGET_S,
                    )
    except (ConversationErasedError, ConversationOwnershipError) as exc:
        logger.info("dropping the turn's persistence (conversation=%s): %s", ctx.conversation_id, exc)
        # Compensating cleanup in a second short write transaction: session rows and blobs were
        # committed mid-run in their own transactions, *before* the (now aborted) persist that
        # would have justified them.
        with db.write_sync(CORE.module_id) as cleanup:
            session_ids = {ctx.session_id, ctx.new_session_id} - {None}
            if session_ids:
                delete_sessions(cleanup, ctx.tenant_id, session_ids)
            # Blobs dehydrated during this turn would be orphaned forever (their conversation
            # links never landed, and the dropped turn's events never recorded a mention). GC
            # each unless the blob_refs reverse index shows any conversation still referencing
            # it — a byte-identical blob owned by another conversation (content-addressed dedup)
            # survives. Agent memory lives in memory_journal, not in a blob, so there is no
            # memory-blob owner to guard against here.
            for ref in ctx.blob_refs:
                if not cleanup.prefix(BLOB_REFS, ctx.tenant_id, ref, limit=1):
                    cleanup.delete(BLOBS, (ctx.tenant_id, ref))
        return None
    return turn_index


def _persist_journal_memory(db: Database, ctx: TurnContext, cipher: PayloadCipher | None, txn) -> None:
    """One turn's memory into the journal, inside the caller's turn transaction.

    Precedence: an adapter checkpoint (compaction, adapter-detected divergence) always wins.
    A moved journal head means a concurrent turn landed first (memory is loaded before the turn
    lock): appending would concatenate against the wrong base, so the full state
    (``ctx.new_memory``) is written as a checkpoint instead — last-wins, like the snapshot
    overwrite this replaced. Adapter entries append next. Finally, an adapter that filled only
    ``new_memory`` (the ``init_agent`` function shape — consumer code may edit the history it was
    handed, so the adapter cannot cut a delta) gets the serve-side cut: ``journal_delta`` appends
    the suffix when the turn only added to the loaded state, or a checkpoint when it rewrote it.
    The per-turn info log is the write-amplification meter for that shape — a conversation logging
    ``checkpoint`` every turn is paying full-state writes and should be looked at.
    """
    journal = MemoryJournalStore(db, cipher)
    sdk, version = ctx.memory_sdk, ctx.memory_sdk_version
    if ctx.new_memory_checkpoint is not None:
        journal.append_checkpoint(ctx.tenant_id, ctx.conversation_id, ctx.new_memory_checkpoint, sdk, version, txn=txn)
    elif journal.head_seq(ctx.tenant_id, ctx.conversation_id, txn=txn) != ctx.journal_base_seq:
        journal.append_checkpoint(ctx.tenant_id, ctx.conversation_id, bytes(ctx.new_memory), sdk, version, txn=txn)
    elif ctx.new_memory_entries:
        for payload in ctx.new_memory_entries:
            journal.append_entry(ctx.tenant_id, ctx.conversation_id, payload, sdk, version, txn=txn)
    else:
        prior = json.loads(bytes(ctx.memory)) if ctx.memory else []
        kind, payload = journal_delta(prior, json.loads(bytes(ctx.new_memory)))
        if kind == "entry":
            journal.append_entry(ctx.tenant_id, ctx.conversation_id, payload, sdk, version, txn=txn)
        else:
            journal.append_checkpoint(ctx.tenant_id, ctx.conversation_id, payload, sdk, version, txn=txn)
        logger.info("journal write for a served function: %s (conversation=%s)", kind, ctx.conversation_id)


app = build_fastapi_app()
