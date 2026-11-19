"""Own every resource acquired for one served application's lifetime.

Startup registers teardown as resources are acquired. A later startup or shutdown failure cannot
skip earlier cleanup. Extension compatibility state is published together here, before entering
any extension; background work finishes while those extensions and the database are still alive.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any, cast

from fastapi import FastAPI

from rb2.config import base_url, base_url_is_insecure
from rb2.core import background
from rb2.core.background import BackgroundTask
from rb2.core.config import shutdown_budget_s
from rb2.core.extension import Extension, ServerContext
from rb2.core.identity import UserDirectory
from rb2.core.runtime import DRAIN_COMMIT_WAIT_S, AgentRuntime, cancel_inflight_runs
from rb2.core.scopes import resolve_scopes
from rb2.db import Database, apply_schemas
from rb2.history import replication
from rb2.history.config import (
    aggregate_target,
    conversation_lease_ttl_s,
    eviction_idle_days,
    eviction_sweep_interval_s,
    replication_drain_interval_s,
    replication_shutdown_drain_s,
)
from rb2.history.config import instance_id as configured_instance_id
from rb2.history.db import open_database
from rb2.history.drain import build_drain
from rb2.history.eviction import EvictionSweep
from rb2.history.local_first import AggregateReader
from rb2.history.local_first import install as install_aggregate_reader

from .adapters import build_adapters, resolve_adapters
from .configuration import ApplicationConfig
from .identity import user_directory
from .mounts import Mount

logger = logging.getLogger("serve")

# On graceful shutdown, how long to let in-flight background annotation tasks finish persisting
# before cancelling stragglers (so a just-committed turn's labels still land without hanging shutdown).
_SHUTDOWN_ANNOTATION_GRACE_S = 5.0
_SHUTDOWN_BACKGROUND_CANCEL_S = 1.0


#: When this process must be gone by, as a monotonic instant — stamped from
#: ``RAGBITS_SHUTDOWN_BUDGET_S`` the moment SIGTERM arrives, and ``None`` when the environment stated
#: no budget (contract/agent-image/v1.md, "The process"). Module state because the signal handler
#: and the lifespan's teardown are the two halves of one shutdown and share no object.
_shutdown_deadline: float | None = None
_sigterm_subscribers: dict[object, asyncio.AbstractEventLoop] = {}
_sigterm_handler: Callable[[int, Any], None] | None = None
_sigterm_previous: Any = None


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
    global _sigterm_handler, _sigterm_previous
    token = object()
    if not _sigterm_subscribers:
        previous = signal.getsignal(signal.SIGTERM)

        def handle(sig: int, frame: Any) -> None:
            global _shutdown_deadline
            budget = shutdown_budget_s()
            if budget is not None and _shutdown_deadline is None:
                _shutdown_deadline = time.monotonic() + budget
            for active_loop in set(_sigterm_subscribers.values()):
                active_loop.call_soon_threadsafe(cancel_inflight_runs)
            if callable(previous):
                cast(Callable[[int, Any], Any], previous)(sig, frame)

        signal.signal(signal.SIGTERM, handle)
        _sigterm_handler = handle
        _sigterm_previous = previous
    _sigterm_subscribers[token] = loop

    def restore() -> None:
        # One process handler with subscriptions, rather than nested handlers: applications
        # may stop in a different order than they started, and no dead loop may remain chained.
        _sigterm_subscribers.pop(token, None)
        if not _sigterm_subscribers and signal.getsignal(signal.SIGTERM) is _sigterm_handler:
            signal.signal(signal.SIGTERM, _sigterm_previous)

    return restore


def ordered_lifespans(extensions: Mapping[str, Extension]) -> list[Extension]:
    """Resolve resource dependencies, breaking independent ties by id (ADR 0137).

    Validate before acquiring resources. Missing dependencies and cycles are composition errors;
    hooks and all other extension parts retain their existing id order.
    """
    pending = {key: set(ext.lifespan_after) for key, ext in extensions.items() if ext.lifespan is not None}
    for key, dependencies in pending.items():
        missing = dependencies - pending.keys()
        if missing:
            raise ValueError(f"extension {key!r} requires unavailable lifespans: {', '.join(sorted(missing))}")
    ordered: list[Extension] = []
    while pending:
        ready = sorted(key for key, dependencies in pending.items() if not dependencies)
        if not ready:
            raise ValueError(f"extension lifespan dependency cycle: {', '.join(sorted(pending))}")
        for key in ready:
            ordered.append(extensions[key])
            del pending[key]
        for dependencies in pending.values():
            dependencies.difference_update(ready)
    return ordered


@asynccontextmanager
async def _channel_tasks(runtime: AgentRuntime, extensions: dict[str, Extension]):
    """Run every channel's long-lived ``start(runtime)`` for the server's lifetime (a socket-mode
    style outbound connection, ADR 0034); cancelled on shutdown, a task that exits early
    is logged, never hidden."""
    tasks: list[asyncio.Task] = []
    try:
        for ext in extensions.values():
            if ext.channel is None or ext.channel.start is None:
                continue
            task = asyncio.create_task(_start_channel(ext.channel.start, runtime), name=f"channel:{ext.id}")
            task.add_done_callback(_log_channel_exit(ext.id))
            tasks.append(task)
        yield
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


async def _start_channel(start: Callable[[AgentRuntime], Awaitable[None]], runtime: AgentRuntime) -> None:
    # Channel.start promises an Awaitable, which may be a Future rather than a coroutine.
    await start(runtime)


def _log_channel_exit(channel_id: str) -> Callable[[asyncio.Task], None]:
    def done(task: asyncio.Task) -> None:
        if task.cancelled():
            return
        if (exc := task.exception()) is not None:
            logger.error("channel %r stopped with an error", channel_id, exc_info=exc)
        else:
            logger.warning("channel %r stopped before shutdown", channel_id)

    return done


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


class _BackgroundTasks(set[asyncio.Task]):
    """The extension-compatible task set, closed to new work when cancellation starts."""

    _closing = False

    def add(self, task: asyncio.Task) -> None:
        super().add(task)
        if self._closing:
            # Cancel before a newly scheduled follow-up can start (and spawn more work).
            task.cancel()
            task.add_done_callback(self.discard)

    def close(self) -> None:
        self._closing = True


class ApplicationLifecycle:
    """Start and unwind one runtime; injected databases remain the caller's property."""

    def __init__(
        self,
        runtime: AgentRuntime,
        config: ApplicationConfig,
        *,
        db: Database | None = None,
        db_factory: Callable[[], Database] | None = None,
        mounts: Sequence[Mount] = (),
        tasks: Mapping[str, BackgroundTask] | None = None,
    ) -> None:
        if db is not None and db_factory is not None:
            raise ValueError("Pass either db or db_factory, not both")
        self.runtime = runtime
        self.config = config
        self.mounts = tuple(mounts)
        self.tasks = dict(tasks or {})
        self._injected_db = db
        self._db_factory = db_factory or open_database
        self._running = False

    @asynccontextmanager
    async def lifespan(self, app: FastAPI):
        lifespans = ordered_lifespans(self.config.extensions)
        if self._running:
            raise RuntimeError("this application's lifespan is already running")
        self._running = True
        try:
            async with AsyncExitStack() as resources:
                resources.callback(self._reset_shutdown_deadline)
                database = self._injected_db if self._injected_db is not None else self._db_factory()
                resources.callback(self._release_database, database, app)
                # Schema application is one synchronous transaction. Cancellation must join the
                # worker before releasing its database; cancelling to_thread alone cannot stop it.
                schema_task = asyncio.create_task(
                    asyncio.to_thread(apply_schemas, database, self.config.schemas, self.config.schema_owners)
                )
                try:
                    actions = await asyncio.shield(schema_task)
                except asyncio.CancelledError:
                    # A second cancellation must not cancel the joining task either: the
                    # synchronous worker still owns a transaction until it actually returns.
                    while not schema_task.done():
                        try:
                            await asyncio.shield(schema_task)
                        except asyncio.CancelledError:
                            continue
                    schema_task.result()
                    raise
                logger.info("database %s: %s", database.path, ", ".join(f"{m}={a}" for m, a in sorted(actions.items())))
                target = aggregate_target()
                if target is not None:
                    resources.callback(setattr, database, "outbox_writer", database.outbox_writer)
                    replication.install(database)
                self._publish_state(app, database)
                self.runtime.open(database, app.state.adapters, user_names=_user_names_via(user_directory(app)))
                self._warn_identity()
                if target is not None:
                    reader = AggregateReader(*target)
                    resources.push_async_callback(reader.aclose)
                    resources.callback(install_aggregate_reader(database, reader))
                    drain = build_drain(
                        database,
                        self.config.schemas,
                        target=target,
                        instance_id=configured_instance_id(),
                        interval_s=replication_drain_interval_s(),
                        lease_ttl_s=conversation_lease_ttl_s(),
                    )
                    # Separate callbacks ensure a failed final drain still closes clients and
                    # releases leases, and a failed stop cannot skip the other resources.
                    resources.push_async_callback(drain.aclose)
                    resources.push_async_callback(self._drain_remaining, drain)
                    resources.push_async_callback(drain.stop)
                    drain.start()
                    resources.callback(database.on_commit(drain.nudge))
                    app.state.replication_drain = drain
                    logger.info("replicating to the aggregate at %s as instance %s", target[0], drain.instance_id)
                    idle_days = eviction_idle_days()
                    if idle_days is not None:
                        eviction = EvictionSweep(database, idle_days=idle_days, interval_s=eviction_sweep_interval_s())
                        resources.push_async_callback(eviction.stop)
                        eviction.start()
                        logger.info("evicting acknowledged replay rows after %g idle day(s)", idle_days)
                resources.callback(_cancel_inflight_runs_on_sigterm(asyncio.get_running_loop()))
                async with AsyncExitStack() as extensions:
                    try:
                        # Each lifespan is handed the server's resources and what it yields is that
                        # extension's state (ADR 0256), reachable from its routes by
                        # `rb2.ext.http.ExtensionState` and from later lifespans by `state_of`.
                        states = self.runtime.extension_states
                        states.clear()
                        extensions.callback(states.clear)
                        app.state.extension_states = states
                        for extension in lifespans:
                            ctx = ServerContext(
                                extension_id=extension.id,
                                db=database,
                                runtime=self.runtime,
                                background_tasks=app.state.background_tasks,
                                app=app,
                                _states=states,
                            )
                            state = await extensions.enter_async_context(extension.lifespan(ctx))
                            if state is not None:
                                states[extension.id] = state
                        # The application's mounts (ADR 0111), after the extensions they may
                        # depend on and in declaration order; the same stack unwinds them in
                        # reverse, before any extension and while the database is still open.
                        for mount in self.mounts:
                            if mount.lifespan is not None:
                                await extensions.enter_async_context(mount.lifespan(mount.app))
                        # Background tasks (ADR 0170) share the channels' window and are
                        # cancelled first; startup never waits for either.
                        async with (
                            _channel_tasks(self.runtime, self.config.extensions),
                            background.running(self.tasks, self.runtime),
                        ):
                            yield
                    finally:
                        # Also runs if an extension raises before yielding. Follow-up tasks may
                        # use extension-owned clients, so join them before unwinding extensions.
                        await self.runtime.drain(commit_wait_s=_remaining(DRAIN_COMMIT_WAIT_S))
                        await self._finish_background(app.state.background_tasks)
        finally:
            self._running = False

    def _publish_state(self, app: FastAPI, database: Database) -> None:
        """The compatibility aliases existing extensions and request handlers consume."""
        app.state.db = database
        app.state.runtime = self.runtime
        # None on the deprecated bare factory means the demo fill, never the global
        # registry. Delay SDK construction until startup, after build-time validation.
        adapters = self.config.adapters if self.config.adapters is not None else build_adapters()
        app.state.adapters = resolve_adapters(adapters)
        app.state.background_tasks = _BackgroundTasks()
        app.state.epilogue = self.runtime.epilogue
        app.state.epilogue_classify_inline = self.config.classify_inline
        app.state.epilogue_budget_s = self.runtime.epilogue_budget_s
        app.state.identity_providers = list(self.config.identity_providers)
        app.state.user_directory = self.config.user_directory
        app.state.linked_identities = self.config.linked_identities
        app.state.connections = {}
        # Compatibility alias for routes and extensions using app.state.
        app.state.erase_usage = self.config.erase_usage
        app.state.extensions = self.config.extensions
        # Who answers "what may this caller reach" for a *route* (ADR 0103). The per-turn half
        # travels on `ctx.extras` and needs no state; a route holds a request and nothing else, so
        # the one contributor is published here. `None` — nobody installed — is the fail-closed
        # answer every gate reads as "holds nothing".
        app.state.scope_source = resolve_scopes(self.config.extensions)
        app.state.replication_drain = None

    def _release_database(self, database: Database, app: FastAPI) -> None:
        self.runtime.close()
        app.state.db = None
        app.state.replication_drain = None
        if self._injected_db is None:
            database.close()

    @staticmethod
    async def _drain_remaining(drain: Any) -> None:
        await drain.drain_until(_remaining(replication_shutdown_drain_s()))

    @staticmethod
    async def _finish_background(tasks: set[asyncio.Task]) -> None:
        try:
            if tasks:
                await asyncio.wait(list(tasks), timeout=_remaining(_SHUTDOWN_ANNOTATION_GRACE_S))
        finally:
            # Extensions may replace the compatibility task registry with a plain set.
            if isinstance(tasks, _BackgroundTasks):
                tasks.close()
            # The cancellation allowance is bounded too: a task can await in finally, or
            # schedule another follow-up. Neither may restart the process's shutdown budget.
            deadline = time.monotonic() + _remaining(_SHUTDOWN_BACKGROUND_CANCEL_S)
            while tasks:
                batch = set(tasks)
                for task in batch:
                    if not task.done():
                        task.cancel()
                done, pending = await asyncio.wait(batch, timeout=max(0.0, deadline - time.monotonic()))
                for task in done:
                    if not task.cancelled():
                        task.exception()  # retrieve failures, including finalizer failures
                tasks.difference_update(done)
                if pending or time.monotonic() >= deadline:
                    # Interrupt slow finalizers once more and give cancellation a loop turn.
                    # Work that suppresses cancellation is an extension error, never an
                    # unbounded wait during process teardown. Closed owned databases refuse
                    # any later use; unfinished tasks retain their tracking references.
                    for task in tasks:
                        task.cancel()
                    await asyncio.sleep(0)
                    tasks.difference_update(task for task in tuple(tasks) if task.done())
                    if tasks:
                        logger.warning("%d background task(s) exceeded the shutdown cancellation budget", len(tasks))
                    break

    @staticmethod
    def _reset_shutdown_deadline() -> None:
        global _shutdown_deadline
        if not _sigterm_subscribers:
            _shutdown_deadline = None

    def _warn_identity(self) -> None:
        if self.config.no_auth:
            logger.warning(
                "serving without sign-in — /agui and history endpoints accept unauthenticated "
                "requests as a synthetic dev principal. Install rb2-auth (or another identity "
                "extension) to enable sign-in."
            )
        if not self.config.no_auth and base_url_is_insecure():
            logger.warning(
                "BASE_URL is a non-localhost http:// origin (%s) — session cookies will be set "
                "WITHOUT the Secure flag. Set BASE_URL to the external https:// origin in production.",
                base_url(),
            )
