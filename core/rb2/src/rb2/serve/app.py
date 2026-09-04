"""The HTTP API over the runtime (ADR 0037): any adapter-wrapped agent behind one API, plus
whatever channels the installed extensions mount.

Endpoints this layer serves itself, reachable by any deployment:

    GET    /api/conversations         the tenant's conversations, latest first.
    GET    /api/conversations/replay  turn-grouped AG-UI event replay of one conversation, plus the
                                      ratings already given on its messages (?conversation_id=…).
    PATCH  /api/conversations         rename one conversation (id and title in the JSON body).
    DELETE /api/conversations         erase one conversation (?conversation_id=…).
    POST /api/feedback                rate one assistant message (thumbs up/down); idempotent. Sending
                                      category/comment writes them; omitting them keeps any existing
                                      note.
    DELETE /api/feedback              un-rate a message (?conversation_id=…&message_id=…).
    POST /api/bug-reports             file a bug report — with or without a conversation attached.
    GET  /health                      liveness probe; reports which instance answered.

Client-supplied ids stay out of path segments (ADR 0054): requests without a JSON body carry them
in the query, and requests with one carry them in that body.

``POST /agui`` (the AG-UI run endpoint), ``GET /api/config`` and the chat SPA are the **web
channel's** (``rb2.web``, ADR 0034) — an extension part mounted here like any other
channel's, on by default, disabled like any other extension.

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
import importlib.metadata
import logging
import os
import re
import signal
import threading
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field
from rb2.db import Database, apply_schemas

from rb2.core import background
from rb2.core.adapter import AgentAdapter
from rb2.core.config import allowed_origins, base_url_is_local, cors_origins_defaulted, shutdown_budget_s
from rb2.core.epilogue import DEFAULT_EPILOGUE_BUDGET_S, EpilogueProducer
from rb2.core.extension import (
    Extension,
    ExtensionRoster,
    discover_extensions,
    extension_lifespans,
    installed_extension_ids,
    normalize_extensions,
    resolve_identity,
    warn_unknown_surfaces,
)
from rb2.core.principal import Principal
from rb2.core.runtime import MAX_TITLE_LENGTH, AgentRuntime, cancel_inflight_runs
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

from .adapters import resolve_adapters
from .identity import (
    NoAuthProvider,
    UserDirectory,
    get_principal,
    no_auth_enabled,
    user_directory,
)
from .launcher import INSTANCE_ENV
from .schemas import installed_schemas, schema_owners
from .shares import shares_router

logger = logging.getLogger("serve")

# On graceful shutdown, how long to let in-flight background annotation tasks finish persisting
# before cancelling stragglers (so a just-committed turn's labels still land without hanging shutdown).
_SHUTDOWN_ANNOTATION_GRACE_S = 5.0


#: When this process must be gone by, as a monotonic instant — stamped from
#: ``RAGBITS_SHUTDOWN_BUDGET_S`` the moment SIGTERM arrives, and ``None`` when the environment stated
#: no budget (contract/agent-image/v1.md, "The process"). Module state because the signal handler
#: and the lifespan's teardown are the two halves of one shutdown and share no object.
_shutdown_deadline: float | None = None


def _remaining(default: float) -> float:
    """``default``, clipped to what is left of the shutdown budget.

    The budget bounds the *process*, not one phase of it: uvicorn's ``timeout_graceful_shutdown``
    covers only its connection drain, and the lifespan's own teardown — the replication drain and
    the background-task grace — runs after it, unbounded by uvicorn. Without this the image would
    promise to exit inside a budget it then overran on a slow drain, which is the shape of failure
    this whole contract clause exists to refuse.
    """
    if _shutdown_deadline is None:
        return default
    return max(0.0, min(default, _shutdown_deadline - time.monotonic()))


def _cancel_inflight_runs_on_sigterm(loop: asyncio.AbstractEventLoop):
    """Chain onto SIGTERM so an in-flight turn is torn down the moment the host asks the process to
    stop — not when the SSE response it rides would have ended (never, for a run mid-generation).
    Chained over ``rb2.core.runtime.cancel_inflight_runs``, which knows every turn in the process.

    Behind the local provider a stop is a signal to the whole process group; behind a Kubernetes
    provider the pod gets SIGTERM, ``terminationGracePeriodSeconds`` of patience, then SIGKILL. A
    server that waits for its open streams (uvicorn's default graceful shutdown does exactly that,
    indefinitely) keeps generating until the SIGKILL, and the turn is lost rather than recorded
    (ADR 0026 and the constitution: a cancelled turn is still a recorded turn). Cancelling the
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
        global _shutdown_deadline
        budget = shutdown_budget_s()
        if budget is not None and _shutdown_deadline is None:
            _shutdown_deadline = time.monotonic() + budget
        loop.call_soon_threadsafe(cancel_inflight_runs)
        if callable(previous):
            previous(sig, frame)

    signal.signal(signal.SIGTERM, handle)

    def restore() -> None:
        # Only the handler: the deadline stamped by SIGTERM must outlive this call, because the
        # lifespan's teardown waits consult it (via ``_remaining``) *after* restoring the handler.
        # The lifespan clears it once the teardown is done.
        if signal.getsignal(signal.SIGTERM) is handle:
            signal.signal(signal.SIGTERM, previous)

    return restore


_BLOB_ID_SHAPE = re.compile(r"[0-9a-f]{64}")  # a bare sha256 hexdigest (see blobs.make_ref)


def _route_key(path: str, method: str) -> tuple[str, str]:
    """A route's identity for collision purposes: method + path with parameter *names* erased.

    ``/api/share-links/{id}`` and ``/api/share-links/{token}`` are different strings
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
    WebSocket routes, and the only mount (the web channel's SPA catch-all) is registered by the
    channel *after* the extra routers, where nothing can shadow or be shadowed by it. If a mount
    ever moves ahead of ``_attach_extra_routers`` (or a WebSocket route appears), extend this walk
    before relying on the guard for it.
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


def _mount_channels(app: FastAPI, runtime: AgentRuntime, extensions: dict[str, Extension]) -> None:
    """Mount every enabled channel (ADR 0034) — last of all, in extension-id order.

    A channel's routes come after the application's own routers, so a catch-all it mounts (the
    web channel's SPA) cannot shadow them; the collision guard still applies in the other
    direction: an HTTP route a channel registers that the app or ragbits already serves is refused,
    naming it, rather than silently losing the match.
    """
    for ext in extensions.values():
        if ext.channel is None or ext.channel.mount is None:
            continue
        ext.channel.mount(runtime, app)
        # A route registered twice is exactly a collision: count every (method, path) the whole
        # server now serves, included routers descended into.
        counts = Counter(_route_key(path, method) for path, method in _iter_api_routes(app.routes))
        duplicated = sorted(f"{method} {path}" for (method, path), n in counts.items() if n > 1)
        if duplicated:
            listed = "\n  ".join(duplicated)
            raise ValueError(
                f"channel {ext.id!r} registers routes this server already serves:\n  {listed}\n"
                "FastAPI matches in registration order, so one of the two would silently never run."
            )


@asynccontextmanager
async def _channel_tasks(runtime: AgentRuntime, extensions: dict[str, Extension]):
    """Run every channel's long-lived ``start(runtime)`` for the server's lifetime (a socket-mode
    style outbound connection, ADR 0034); cancelled on shutdown, a task that exits early
    is logged, never hidden."""
    tasks: list[asyncio.Task] = []
    for ext in extensions.values():
        if ext.channel is None or ext.channel.start is None:
            continue
        task = asyncio.create_task(ext.channel.start(runtime), name=f"channel:{ext.id}")
        task.add_done_callback(_log_channel_exit(ext.id))
        tasks.append(task)
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


def _log_channel_exit(channel_id: str) -> Callable[[asyncio.Task], None]:
    def done(task: asyncio.Task) -> None:
        if task.cancelled():
            return
        if (exc := task.exception()) is not None:
            logger.error("channel %r stopped with an error", channel_id, exc_info=exc)
        else:
            logger.warning("channel %r stopped before shutdown", channel_id)

    return done


class RenameConversationRequest(BaseModel):
    conversation_id: str = Field(min_length=1)
    title: str


def _user_names_via(directory: UserDirectory | None) -> Callable[[Sequence[str]], Awaitable[dict[str, str]]]:
    """The runtime's user-directory lookup, backed by whichever extension contributes one:
    ``name or email`` per id, ids with neither left out (the runtime falls back to the raw id).

    ``None`` — no identity extension installed — answers nothing rather than failing: a server that
    cannot name users still serves conversations, it just shows raw ids where a name would go.
    """

    async def names(ids: Sequence[str]) -> dict[str, str]:
        if directory is None:
            return {}
        found = await directory.get_users_by_ids(list(ids))
        return {uid: display for uid, who in found.items() if (display := who.name or who.email)}

    return names


def _installed_ragbits_version() -> str | None:
    """``None`` when ragbits runs from a source tree no installer has registered — then there is no
    distribution to read a version from, and the field answers as an older image would."""
    try:
        return importlib.metadata.version("rb2")
    except importlib.metadata.PackageNotFoundError:
        return None


def build_fastapi_app(
    adapters: dict[str, AgentAdapter] | None = None,
    db: Database | None = None,
    erase_usage: str = "tombstone",
    memory_cipher: PayloadCipher | None = None,
    epilogue: list[EpilogueProducer] | None = None,
    classify_inline: bool = False,
    epilogue_budget_s: float = DEFAULT_EPILOGUE_BUDGET_S,
    extensions: dict[str, Extension] | None = None,
    extra_routers: list[tuple[APIRouter, str]] | None = None,
    rosters: Mapping[str, ExtensionRoster] | None = None,
) -> FastAPI:
    """FastAPI factory. ``adapters``/``db`` are injectable for tests (``db``
    ``None`` opens the server's embedded database at startup — see
    ``rb2.history.db.resolve_db_path``). The chat UI's payload, the frontend dist and ``/agui``
    itself are the web channel's (``rb2.web``): configure them on that extension
    (``rb2.web.extension(frontend_dir=..., ui=...)``) or through ``RagbitsApp``.
    ``erase_usage`` is the consumer's policy for a deleted conversation's billing rows —
    ``"tombstone"`` (anonymize, keep sums stable) or ``"delete"``
    (see ``rb2.history.retention.erase_conversation``). Write-time annotation is a serve
    extension now (``rb2.annotations.serve.annotations``), riding the generic ``TurnHooks``
    phases like any other installed feature. ``memory_cipher`` is the at-rest encryption seam
    for journal-mode memory payloads (experimental, ADR 0015) — ``None`` stores them as
    plain bytes. ``extra_routers`` is the application's own HTTP surface (``RagbitsApp.use_router``)
    as ``(router, prefix)`` pairs — included after every ragbits route, so a path ragbits already owns
    is refused rather than silently shadowed. ``extensions`` pins the extension set (tests,
    ``RagbitsApp``); ``None`` discovers every installed one, the web channel included. ``rosters``
    is each agent's declared extension roster (``{agent name: ExtensionRoster}``, ADR 0038);
    ``None`` with no ``adapters`` reads the process-global ``init_agent`` registry's, and an agent
    without one gets every installed extension in id order."""

    if erase_usage not in ERASE_USAGE_MODES:
        raise ValueError(f"erase_usage must be one of {ERASE_USAGE_MODES}, got {erase_usage!r}")
    # Serve extensions (see rb2.core.extension): every installed rb2.extensions distribution,
    # unless the caller pins an explicit set (RagbitsApp.use()/disable(), tests).
    resolved_extensions = normalize_extensions(extensions) if extensions is not None else discover_extensions()
    # A surface key naming a channel nobody installed is almost certainly a typo (ADR 0020);
    # one naming an installed-but-disabled channel is the normal multi-channel state, hence the
    # check against what is installed rather than what is enabled.
    warn_unknown_surfaces(resolved_extensions, installed_extension_ids())
    # Who may call this server, resolved once at build (see rb2.core.identity). The
    # contributing extension states its own provider precedence; the no-auth escape hatch, when the
    # operator asked for it, goes last — after every real credential has had its say. NoAuthProvider
    # refuses to construct on a reachable http:// origin, so that misconfiguration fails the boot
    # that can still fix it rather than serving as an administrator to the internet.
    identity = resolve_identity(resolved_extensions)
    identity_providers = [*(identity.providers if identity is not None else ())]
    no_auth = no_auth_enabled()
    if no_auth:
        identity_providers.append(NoAuthProvider())
    identity_directory = identity.directory if identity is not None else None
    if rosters is None and adapters is None:
        from rb2.core.registration import registered_agents, rosters_for

        rosters = rosters_for(registered_agents())
    # The runtime (ADR 0034): the whole turn lifecycle and the reads over it. Constructed
    # here so the channels can mount against it; opened in the lifespan, once the server owns
    # its database. Extension config() is snapshotted by the constructor — at build, where a
    # raise fails the boot that can fix it. The user directory it needs for display names comes
    # from whichever extension contributes identity, handed in as a callable because core imports
    # no feature distribution (ADR 0037, ADR 0039).
    runtime = AgentRuntime(
        extensions=resolved_extensions,
        rosters=rosters,
        epilogue=epilogue or [],
        epilogue_budget_s=epilogue_budget_s,
        memory_cipher=memory_cipher,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # The one embedded database this server owns (an injected one for tests). Opened here,
        # not at build time, so importing this module never creates a file on disk.
        app.state.db = db if db is not None else open_database()
        # Every module's tables + format version, in ONE write transaction: core, auth, and each
        # installed extension under its own "<id>/..." namespace. An extension may read core
        # tables, never the reverse. (Replaces the .sql apply + advisory lock.)
        # Each module id is stamped with the distribution that owns it, and a changed owner is
        # a boot error naming the one-shot re-stamp (ADR 0020) — a reused id must not read
        # another distribution's rows as its own.
        schemas = installed_schemas(resolved_extensions)
        actions = await asyncio.to_thread(apply_schemas, app.state.db, schemas, schema_owners(resolved_extensions))
        # With an aggregate, every committed write to a replicating table queues its envelope in
        # the same transaction (ADR 0033) and the drain below empties the queue. Without one
        # the writer stays uninstalled: a local run owes nothing to anyone, and an outbox nobody
        # drains would only grow its file (ADR 0027 — "without one ragbits behaves exactly as
        # it does today"; the migration path onto an aggregate is the backfill of ADR 0032).
        if aggregate_target() is not None:
            replication.install(app.state.db)
        logger.info("database %s: %s", app.state.db.path, ", ".join(f"{m}={a}" for m, a in sorted(actions.items())))
        app.state.adapters = resolve_adapters(adapters)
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
        app.state.identity_providers = identity_providers
        app.state.user_directory = identity_directory
        # The declared connection catalog — populated by the connections extension's lifespan
        # (rb2.connections); empty when the extension isn't installed or declares nothing.
        app.state.connections = {}
        app.state.erase_usage = erase_usage
        app.state.extensions = resolved_extensions
        runtime.open(app.state.db, app.state.adapters, user_names=_user_names_via(user_directory(app)))
        app.state.runtime = runtime
        if no_auth:
            logger.warning(
                "RAGBITS_AUTH_DISABLED is set — /agui and history endpoints accept unauthenticated "
                "requests as a synthetic dev principal. Do not run like this in production."
            )
        elif not identity_providers:
            logger.warning(
                "no identity extension is installed and RAGBITS_AUTH_DISABLED is not set — nothing "
                "can authenticate a caller, so /agui and history endpoints will 401 every request. "
                "Install rb2-auth (or another identity extension) to enable sign-in."
            )
        if not no_auth and base_url_is_insecure():
            # A real deployment reachable over plain HTTP (BASE_URL unset or http://): the session
            # cookie ships WITHOUT `Secure`. Independent of the checks above — it also bites an
            # embed-only deployment the moment cookie login is turned on. Fix by setting BASE_URL to
            # the https origin (behind a TLS-terminating proxy, that's the external https URL).
            logger.warning(
                "BASE_URL is a non-localhost http:// origin (%s) — session cookies will be set "
                "WITHOUT the Secure flag. Set BASE_URL to the external https:// origin in production.",
                base_url(),
            )
        # The replication drain (ADR 0030): only when the launcher handed this instance an
        # aggregate; otherwise every turn stays local and the outbox is never read. Nudged by the
        # database's commit hook, swept on the interval, drained once more under the shutdown
        # deadline below so a planned stop loses nothing.
        drain = None
        reader = None
        uninstall_reader = None
        eviction = None
        target = aggregate_target()
        if target is not None:
            # Local-first reads (ADR 0027): the same aggregate supplements every conversation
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
            # The eviction knob (ADR 0027): only when the operator set it, only with an
            # aggregate to read evicted rows back from, only after acknowledgement.
            idle_days = eviction_idle_days()
            if idle_days is not None:
                eviction = EvictionSweep(app.state.db, idle_days=idle_days, interval_s=eviction_sweep_interval_s())
                eviction.start()
                logger.info("evicting acknowledged replay rows after %g idle day(s)", idle_days)
        app.state.replication_drain = drain
        restore_sigterm = _cancel_inflight_runs_on_sigterm(asyncio.get_running_loop())
        try:
            async with extension_lifespans(app, resolved_extensions), _channel_tasks(runtime, resolved_extensions):
                yield
        finally:
            restore_sigterm()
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
                await drain.drain_until(_remaining(replication_shutdown_drain_s()))
                await drain.aclose()  # gives the conversation leases back (ADR 0027)
            # Extension background work (e.g. the annotations extension's after-phase classify) is
            # best-effort and cancellable, but a completed turn's follow-up is worth a short wait:
            # give in-flight tasks a bounded grace to finish (the turn is already committed), then
            # cancel the rest — shutdown must not hang on a slow task, and no work outlives the
            # app uncancellably. The grace is what makes the work truly cancellable at every await.
            if app.state.background_tasks:
                grace = _remaining(_SHUTDOWN_ANNOTATION_GRACE_S)
                _, pending = await asyncio.wait(list(app.state.background_tasks), timeout=grace)
                for task in pending:
                    task.cancel()
            # The shutdown is over; a stale deadline must not clip the next app's teardown
            # (in-process restarts, the test suite). ``restore_sigterm`` deliberately leaves it
            # standing so the waits above could read it.
            global _shutdown_deadline
            _shutdown_deadline = None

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
    # The other half of that misconfiguration, and the quieter one (ADR 0052): the allowlist left at
    # its default on a deployment. The default names this repo's Vite dev origins with credentials
    # allowed, so any process holding :5173/:5175 on a signed-in user's machine — another project's
    # dev server, anything that can bind a loopback port — can make credentialed cross-origin calls
    # to production. Confined to a local BASE_URL it is exactly right, which is why the condition is
    # the origin rather than the allowlist alone, and why `ragbits run` and every example still boot
    # with nothing set. Not gated on the no-auth hatch: that combination is already refused on a
    # reachable http:// origin, and on an https:// one there is no session to steal.
    if not no_auth and cors_origins_defaulted() and not base_url_is_local():
        raise RuntimeError(
            f"AGUI_ALLOWED_ORIGINS is unset, but BASE_URL is not a local origin ({base_url()}) — "
            "CORS would default to this repo's localhost dev origins with credentials allowed, "
            "letting any process on those ports on a signed-in user's machine call this server as "
            "them. Set AGUI_ALLOWED_ORIGINS to your frontend origin(s), or to an empty string if "
            "nothing calls this server cross-origin."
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
    app.include_router(shares_router())
    for _ext in resolved_extensions.values():
        for _router in _ext.routers:
            app.include_router(_router)

    # --- history endpoints ---------------------------------------------------------------------

    @app.get("/api/conversations")
    async def list_conversations(request: Request, principal: Principal = Depends(get_principal)) -> dict:
        """The caller's conversations, latest first — see ``AgentRuntime.list_conversations``."""
        return await request.app.state.runtime.list_conversations(principal)

    @app.get("/api/conversations/replay")
    async def get_conversation(
        conversation_id: Annotated[str, Query(min_length=1)],
        request: Request,
        principal: Principal = Depends(get_principal),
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

    @app.delete("/api/conversations", status_code=204)
    async def delete_conversation(
        conversation_id: Annotated[str, Query(min_length=1)],
        request: Request,
        principal: Principal = Depends(get_principal),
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
        if row is None or not owned_by(row["user_id"], principal.user_id, allow_null_owner=principal.anonymous):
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

    @app.patch("/api/conversations")
    async def rename_conversation(
        body: RenameConversationRequest,
        request: Request,
        principal: Principal = Depends(get_principal),
    ) -> dict:
        """User-initiated rename. Validates shape first (cheap, no DB round-trip), then scopes
        the update by the caller's tenant and ownership — a rename touching 0 rows is a 404,
        same as DELETE."""
        conversation_id = body.conversation_id
        title = body.title.strip()
        if not title:
            raise HTTPException(status_code=400, detail="title must not be empty")
        if len(title) > MAX_TITLE_LENGTH:
            raise HTTPException(status_code=400, detail=f"title must be at most {MAX_TITLE_LENGTH} characters")
        tenant_id = principal.tenant_key
        renamed = await AguiStore(request.app.state.db).arename_conversation(
            tenant_id, conversation_id, title, principal.user_id, allow_null_owner=principal.anonymous
        )
        if not renamed:
            raise HTTPException(status_code=404, detail="unknown conversation")
        return {"conversation_id": conversation_id, "title": title}

    # --- liveness ----------------------------------------------------------------------------

    @app.get("/health")
    async def health() -> dict:
        """Liveness, plus *whose* liveness.

        A bare ``200`` says something is listening, not which replica of which revision — and a
        replica owns its own database file, so an answer worth anything has to be attributable
        (`contract/agent-image/v1.md`). ``null`` when no launcher started this process.

        The variable's name is imported from where a launcher token's audience is verified — one
        contract name, one spelling of it.

        ``ragbits_version`` is the installed ``rb2`` distribution's version — a live fact about
        this image, which is what the console compares against the launcher's own version to
        flag a project built on a stale base (ADR 0028). Nobody rebuilds it for you since
        the build left the cluster (ADR 0028); the hint is all the launcher can offer.
        """
        return {
            "status": "ok",
            "instance": os.getenv(INSTANCE_ENV) or None,
            "ragbits_version": _installed_ragbits_version(),
        }

    # The application's own surface, last of the routes and ahead of the SPA mount: every ragbits
    # endpoint is registered by now, so the collision check below sees the complete server.
    if extra_routers:
        _attach_extra_routers(app, extra_routers)

    # The channels (ADR 0034), last of all: the web channel's SPA catch-all must come after
    # every API route, the application's own included.
    _mount_channels(app, runtime, resolved_extensions)

    return app


#: Memoized backing store for the module-level ``app`` below. Built on first access, never at import.
_default_app: FastAPI | None = None


def __getattr__(name: str) -> Any:
    """Build the module-level ``app`` on first access rather than at import (PEP 562).

    ``python -m rb2.serve`` points uvicorn at the import string ``rb2.serve.app:app``, which is
    the only reason this module has ever had one — every other caller builds its own through
    :func:`build_fastapi_app`. Constructing it at import made every one of those callers pay for a
    second, unused app, and turned any construction error into a traceback on *their* import line.

    :class:`rb2.core.identity.NoAuthProvider`'s origin check was the first such error, and the
    CORS allowlist guard in :func:`build_fastapi_app` is the second (ADR 0039, ADR 0052): with
    ``RAGBITS_AUTH_DISABLED`` set on a reachable ``http://`` origin,
    ``from rb2.serve.app import build_fastapi_app`` died before the caller could do anything about
    it — including the ``RagbitsApp.fastapi()`` import, so every example failed that way. The refusal
    belongs to the boot, so the boot is where it has to happen.
    """
    if name != "app":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    global _default_app
    if _default_app is None:
        _default_app = build_fastapi_app()
    return _default_app
