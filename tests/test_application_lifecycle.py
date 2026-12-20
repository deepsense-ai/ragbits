"""The application's build/lifespan seam: isolation and resource ownership on every exit."""

from __future__ import annotations

import asyncio
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
import rb2
from rb2.core.channel import Channel
from rb2.core.extension import Data, Extension, Policy, Server, Turn
from rb2.core.runtime import AgentRuntime
from rb2.db import Database
from rb2.serve import configuration, lifecycle
from rb2.serve.app import build_fastapi_app


def _unstreamed(ctx):  # a structural adapter stub never asked for a turn
    raise AssertionError("not streamed")


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    for name in (
        "RAGBITS_DISABLE_EXTENSIONS",
        "RAGBITS_AGGREGATE_URL",
        "RAGBITS_AGGREGATE_TOKEN",
        "RAGBITS_CONFORM",
        "RAGBITS_FRONTEND_DIST",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BASE_URL", "http://localhost:8000")
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "")
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")


async def test_empty_and_populated_apps_never_inherit_global_or_other_app_agents(db, monkeypatch):
    from rb2.core import registration

    builds = []

    def build(reg):
        builds.append(reg.name)
        return SimpleNamespace(sdk=reg.name, stream=_unstreamed)

    monkeypatch.setattr(registration, "adapter_module", lambda framework: SimpleNamespace(build_adapter=build))

    async def agent(**kwargs):
        yield

    first = rb2.create_app()
    first.agent(agent, name="first")
    second = rb2.create_app()
    second.agent(agent, name="second")
    apps = [source.fastapi(db=db, extensions={}) for source in (first, second, rb2.create_app())]
    # Registration after building cannot change a built application.
    first.agent(agent, name="late")
    for app, expected in zip(apps, ({"first"}, {"second"}, set())):
        async with app.router.lifespan_context(app):
            assert set(app.state.runtime.adapters) == expected
    assert builds == ["first", "second"]


async def test_empty_factory_serves_no_agents(db):
    app = build_fastapi_app(db=db, extensions={})
    async with app.router.lifespan_context(app):
        assert app.state.runtime.adapters == {}


def test_explicit_adapters_do_not_build_replaced_registrations(monkeypatch):
    app = rb2.create_app()

    @app.agent(framework="intentionally_uninstalled")
    async def unused(**kwargs):
        yield

    assert app.fastapi(adapters={}, extensions={}).state.configuration.adapters == {}


def test_reserved_agent_names_fail_inspection_and_build_before_acquiring_resources(monkeypatch):
    reserve = Extension("archive", data=Data(reserved_sdks=("excerpt",)))
    monkeypatch.setattr(configuration, "discover_extensions", lambda: {"archive": reserve})
    app = rb2.create_app().add_adapter(SimpleNamespace(sdk="excerpt", stream=_unstreamed))
    with pytest.raises(ValueError, match="excerpt.*reserved"):
        app.inspect_features()
    with pytest.raises(ValueError, match="excerpt.*reserved"):
        app.fastapi()
    assert app.fastapi(adapters={}).state.configuration.adapters == {}

    async def excerpt(**kwargs):
        yield

    app = rb2.create_app().agent(handler=excerpt, framework="intentionally_uninstalled")
    with pytest.raises(ValueError, match="excerpt.*reserved"):
        app.inspect_features()


async def test_reserved_agent_names_fail_before_headless_schema_application():
    runtime = AgentRuntime(extensions={"archive": Extension("archive", data=Data(reserved_sdks=("excerpt",)))})
    with pytest.raises(ValueError, match="excerpt.*reserved"):
        async with runtime.lifespan(
            lambda: pytest.fail("database opened"), {"excerpt": SimpleNamespace(sdk="excerpt", stream=_unstreamed)}
        ):
            pytest.fail("entered lifespan")


async def test_extensions_are_resolved_and_configured_once_before_parts_are_read(db, monkeypatch):
    events = []
    owner = rb2.create_app()
    configured = False

    def configure(app):
        nonlocal configured
        assert app is owner
        events.append("configure")
        configured = True

    def feature_config():
        assert configured
        events.append("config")
        return {"configured": True}

    def identity():
        assert configured
        events.append("identity")
        return None

    override = Extension(
        id="chosen", server=Server(configure=configure, config=feature_config), policy=Policy(identity=identity)
    )

    def discover():
        events.append("discover")
        return {"chosen": Extension(id="chosen"), "off": Extension(id="off"), "env_off": Extension(id="env_off")}

    monkeypatch.setattr(configuration, "discover_extensions", discover)
    monkeypatch.setenv("RAGBITS_DISABLE_EXTENSIONS", " env_off ")
    owner.use(override).disable("off")
    app = owner.fastapi(db=db)
    assert events == ["discover", "configure", "identity", "config"]
    assert app.state.configuration.extensions == {"chosen": override}
    monkeypatch.setenv("RAGBITS_DISABLE_EXTENSIONS", "chosen")
    async with app.router.lifespan_context(app):
        assert app.state.runtime.feature_config() == {"chosen": {"configured": True}}
    assert events == ["discover", "configure", "identity", "config"]


async def test_raw_factory_honors_environment_disable_and_exact_extension_maps(db, monkeypatch):
    monkeypatch.setattr(configuration, "discover_extensions", lambda: {"off": Extension(id="off")})
    monkeypatch.setenv("RAGBITS_DISABLE_EXTENSIONS", "off")
    discovered = build_fastapi_app(adapters={}, db=db)
    pinned = build_fastapi_app(adapters={}, db=db, extensions={"off": Extension(id="off")})
    for app, expected in ((discovered, set()), (pinned, {"off"})):
        async with app.router.lifespan_context(app):
            assert set(app.state.extensions) == expected


async def test_owned_database_is_released_on_shutdown_and_app_can_restart(tmp_path, monkeypatch):
    path = tmp_path / "owned.redb"
    monkeypatch.setenv("RAGBITS_DB_PATH", str(path))
    app = rb2.create_app().fastapi(extensions={})
    assert not path.exists(), "build must acquire no database"
    for _ in range(2):
        async with app.router.lifespan_context(app):
            assert app.state.runtime.is_open
        assert not app.state.runtime.is_open
        with pytest.raises(RuntimeError, match="AgentRuntime is not open"):
            _ = app.state.runtime.adapters
        reopened = Database.open(path)
        del reopened


async def test_injected_database_remains_usable_after_shutdown(db):
    app = rb2.create_app().fastapi(db=db, extensions={})
    async with app.router.lifespan_context(app):
        assert app.state.db is db
    with db.read() as view:
        assert view is not None


async def test_schema_failure_releases_owned_database(tmp_path, monkeypatch):
    path = tmp_path / "schema-failed.redb"
    monkeypatch.setenv("RAGBITS_DB_PATH", str(path))

    def fail(*args):
        raise ValueError("schema failure")

    monkeypatch.setattr(lifecycle, "apply_schemas", fail)
    app = rb2.create_app().fastapi(extensions={})
    with pytest.raises(ValueError, match="schema failure"):
        async with app.router.lifespan_context(app):
            pytest.fail("startup must fail")
    reopened = Database.open(path)
    del reopened


@pytest.mark.parametrize("http", [True, False])
@pytest.mark.parametrize("late_error", [True, False])
async def test_cancelled_schema_startup_joins_worker_before_releasing_database(tmp_path, monkeypatch, http, late_error):
    path = tmp_path / "cancelled.redb"
    monkeypatch.setenv("RAGBITS_DB_PATH", str(path))
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original = lifecycle.apply_schemas
    completed = []

    def slow_schema(*args):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        result = original(*args)
        completed.append(True)
        if late_error:
            raise ValueError("late worker failure")
        return result

    monkeypatch.setattr("rb2.serve.lifecycle.apply_schemas" if http else "rb2.core.runtime.apply_schemas", slow_schema)
    app = rb2.create_app().fastapi(extensions={})

    async def start():
        scope = app.router.lifespan_context(app) if http else AgentRuntime().lifespan(lambda: Database.open(path))
        async with scope:
            pytest.fail("cancelled startup cannot yield")

    task = asyncio.create_task(start())
    try:
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done(), "the schema worker still owns the database"
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done(), "repeated cancellation must still join the schema worker"
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert completed == [True]
    reopened = Database.open(path)
    del reopened


@pytest.mark.parametrize("plain_set", [False, True])
@pytest.mark.parametrize("fail_startup", [False, True])
async def test_background_work_is_joined_before_extensions_unwind(db, monkeypatch, fail_startup, plain_set):
    events = []
    monkeypatch.setattr(lifecycle, "_SHUTDOWN_ANNOTATION_GRACE_S", 0)

    @asynccontextmanager
    async def first(ctx):
        events.append("first:start")
        try:
            yield
        finally:
            events.append("first:stop")

    @asynccontextmanager
    async def second(ctx):
        if plain_set:
            ctx.app.state.background_tasks = set()

        async def background():
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                # Both extensions and the database must still be usable for finalizers.
                assert "first:stop" not in events
                assert "second:stop" not in events
                with ctx.db.read():
                    events.append("background:stop")

        task = asyncio.create_task(background())
        ctx.app.state.background_tasks.add(task)
        task.add_done_callback(ctx.app.state.background_tasks.discard)
        await asyncio.sleep(0)
        events.append("second:start")
        if fail_startup:
            raise ValueError("extension startup failure")
        try:
            yield
        finally:
            events.append("second:stop")

    app = rb2.create_app().fastapi(
        db=db,
        extensions={
            "a": Extension(id="a", server=Server(lifespan=first)),
            "b": Extension(id="b", server=Server(lifespan=second)),
        },
    )
    if fail_startup:
        with pytest.raises(ValueError, match="extension startup failure"):
            async with app.router.lifespan_context(app):
                pytest.fail("startup must fail")
        assert events == ["first:start", "second:start", "background:stop", "first:stop"]
    else:
        async with app.router.lifespan_context(app):
            pass
        assert events == ["first:start", "second:start", "background:stop", "second:stop", "first:stop"]
    assert not app.state.background_tasks


def replication_fakes(monkeypatch, events, *, fail=None):
    class Reader:
        def __init__(self, *args):
            events.append("reader:open")

        async def aclose(self):
            events.append("reader:close")

    class Drain:
        instance_id = "test"

        def __init__(self, *args, **kwargs):
            events.append("drain:open")

        def start(self):
            events.append("drain:start")
            if fail == "start":
                raise ValueError("drain start failure")

        def nudge(self, *args):
            pass

        async def stop(self):
            events.append("drain:stop")

        async def drain_until(self, seconds):
            events.append("drain:flush")
            if fail == "flush":
                raise ValueError("drain flush failure")

        async def aclose(self):
            events.append("drain:close")

    class Eviction:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            events.append("eviction:start")
            if fail == "eviction":
                raise ValueError("eviction start failure")

        async def stop(self):
            events.append("eviction:stop")

    monkeypatch.setattr(lifecycle, "aggregate_target", lambda: ("http://aggregate", "token"))
    monkeypatch.setattr(lifecycle, "AggregateReader", Reader)
    monkeypatch.setattr(lifecycle, "build_drain", Drain)
    monkeypatch.setattr(lifecycle, "EvictionSweep", Eviction)
    monkeypatch.setattr(lifecycle, "eviction_idle_days", lambda: 1)
    monkeypatch.setattr(lifecycle, "install_aggregate_reader", lambda *args: lambda: events.append("reader:uninstall"))
    monkeypatch.setattr(
        lifecycle, "_cancel_inflight_runs_on_sigterm", lambda loop: lambda: events.append("signal:restore")
    )


@pytest.mark.parametrize("failure", [None, "start", "eviction", "extension", "shutdown", "flush"])
async def test_all_acquired_replication_resources_unwind_even_when_a_phase_raises(tmp_path, monkeypatch, failure):
    events = []
    path = tmp_path / "resources.redb"
    monkeypatch.setenv("RAGBITS_DB_PATH", str(path))
    replication_fakes(monkeypatch, events, fail=failure)

    @asynccontextmanager
    async def extension(ctx):
        events.append("extension:start")
        if failure == "extension":
            raise ValueError("extension failure")
        try:
            yield
        finally:
            events.append("extension:stop")
            if failure == "shutdown":
                raise ValueError("extension shutdown failure")

    app = rb2.create_app().fastapi(extensions={"example": Extension(id="example", server=Server(lifespan=extension))})

    async def serve():
        async with app.router.lifespan_context(app):
            pass

    if failure:
        with pytest.raises(ValueError):
            await serve()
    else:
        await serve()
    assert events[-5:] == ["drain:stop", "drain:flush", "drain:close", "reader:uninstall", "reader:close"]
    if "eviction:start" in events:
        assert "eviction:stop" in events
    if "extension:start" in events:
        assert "signal:restore" in events
    assert app.state.db is None
    reopened = Database.open(path)
    del reopened


async def test_replication_writer_and_commit_hooks_are_restored_on_injected_database(db, monkeypatch):
    events = []
    replication_fakes(monkeypatch, events)
    writer, hooks = db.outbox_writer, list(db._commit_hooks)
    app = rb2.create_app().fastapi(db=db, extensions={})
    async with app.router.lifespan_context(app):
        assert db.outbox_writer is not writer
        assert len(db._commit_hooks) == len(hooks) + 1
    assert db.outbox_writer is writer
    assert db._commit_hooks == hooks


async def test_channel_cancellation_finishes_before_extension_shutdown(db):
    events = []
    started = asyncio.Event()

    async def channel(runtime):
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            with runtime.db.read():
                events.append("channel:stop")

    @asynccontextmanager
    async def extension(ctx):
        try:
            yield
        finally:
            events.append("extension:stop")

    app = rb2.create_app().fastapi(
        db=db,
        extensions={
            "example": Extension(id="example", channel=Channel(start=channel), server=Server(lifespan=extension))
        },
    )
    async with app.router.lifespan_context(app):
        await asyncio.wait_for(started.wait(), 2)
    assert events == ["channel:stop", "extension:stop"]


async def test_slow_background_finalizers_cannot_extend_the_process_budget(db, monkeypatch):
    events = []
    monkeypatch.setattr(lifecycle, "_SHUTDOWN_ANNOTATION_GRACE_S", 0)
    monkeypatch.setattr(lifecycle, "_SHUTDOWN_BACKGROUND_CANCEL_S", 10)

    @asynccontextmanager
    async def extension(ctx):
        async def background():
            try:
                await asyncio.Event().wait()
            finally:
                try:
                    events.append("finalizer:start")
                    await asyncio.sleep(60)
                finally:
                    events.append("finalizer:stop")

        task = asyncio.create_task(background())
        ctx.background_tasks.add(task)
        task.add_done_callback(ctx.background_tasks.discard)
        await asyncio.sleep(0)
        try:
            yield
        finally:
            events.append("extension:stop")

    app = rb2.create_app().fastapi(
        db=db, extensions={"example": Extension(id="example", server=Server(lifespan=extension))}
    )
    async with app.router.lifespan_context(app):
        started = lifecycle.time.monotonic()
        monkeypatch.setattr(lifecycle, "_shutdown_deadline", started + 0.02)
    assert lifecycle.time.monotonic() - started < 0.5
    assert events == ["finalizer:start", "finalizer:stop", "extension:stop"]
    assert not app.state.background_tasks


async def test_followups_scheduled_during_cancellation_share_one_budget(db, monkeypatch):
    spawned = []
    monkeypatch.setattr(lifecycle, "_SHUTDOWN_ANNOTATION_GRACE_S", 0)
    monkeypatch.setattr(lifecycle, "_SHUTDOWN_BACKGROUND_CANCEL_S", 0.02)

    @asynccontextmanager
    async def extension(ctx):
        def spawn():
            task = asyncio.create_task(background())
            spawned.append(task)
            ctx.background_tasks.add(task)
            task.add_done_callback(ctx.background_tasks.discard)

        async def background():
            try:
                await asyncio.Event().wait()
            finally:
                spawn()

        spawn()
        await asyncio.sleep(0)
        yield

    app = rb2.create_app().fastapi(
        db=db, extensions={"example": Extension(id="example", server=Server(lifespan=extension))}
    )
    async with app.router.lifespan_context(app):
        started = lifecycle.time.monotonic()
    assert lifecycle.time.monotonic() - started < 0.5
    # Shutdown cancels children before they can start and spawn further work.
    assert len(spawned) == 2
    assert all(task.done() for task in spawned)


async def test_agent_rosters_are_app_owned_and_do_not_disable_core_space(db):
    from rb2.core.hooks import TurnHooks

    entered = []

    @asynccontextmanager
    async def lifespan(ctx):
        entered.append("b")
        yield

    extensions = {
        "a": Extension(id="a", turn=Turn(hooks=TurnHooks())),
        "b": Extension(id="b", turn=Turn(hooks=TurnHooks()), server=Server(lifespan=lifespan)),
    }
    first, second = rb2.create_app(), rb2.create_app()

    async def agent(**kwargs):
        yield

    first.agent(agent, name="same", extensions=["b", "a"], rest="skip")
    second.agent(agent, name="same", extensions=["a"], rest="skip")
    for owner, expected in ((first, ["b", "a"]), (second, ["a"])):
        adapters = {"same": SimpleNamespace(sdk="same", stream=_unstreamed)}
        app = owner.fastapi(db=db, adapters=adapters, extensions=extensions)
        async with app.router.lifespan_context(app):
            assert [name for name, _ in app.state.runtime.agent_space("same").turn_hooks] == expected
            assert set(app.state.extensions) == {"a", "b"}
    assert entered == ["b", "b"]
    second.disable("a")
    with pytest.raises(ValueError, match="pins extension"):
        second.fastapi(
            adapters={"same": SimpleNamespace(sdk="same", stream=_unstreamed)}, extensions={"b": extensions["b"]}
        )


async def test_channel_start_accepts_a_future_and_cancels_it_on_shutdown(db):
    ready = asyncio.Future()
    app = rb2.create_app().fastapi(
        db=db, extensions={"example": Extension(id="example", channel=Channel(start=lambda runtime: ready))}
    )
    async with app.router.lifespan_context(app):
        await asyncio.sleep(0)
    assert ready.cancelled()


async def test_overlapping_apps_can_stop_in_either_order_without_leaking_signal_handlers(db, monkeypatch):
    import signal

    calls = []
    previous = lambda *args: calls.append("previous")  # noqa: E731
    current = [previous]
    monkeypatch.setattr(lifecycle.signal, "getsignal", lambda sig: current[0])
    monkeypatch.setattr(lifecycle.signal, "signal", lambda sig, handler: current.__setitem__(0, handler))
    monkeypatch.setattr(lifecycle, "cancel_inflight_runs", lambda: calls.append("cancel"))
    first, second = (rb2.create_app().fastapi(db=db, extensions={}) for _ in range(2))
    first_life, second_life = first.router.lifespan_context(first), second.router.lifespan_context(second)
    await first_life.__aenter__()
    await second_life.__aenter__()
    await first_life.__aexit__(None, None, None)
    try:
        assert second.state.runtime.is_open
        current[0](signal.SIGTERM, None)
        await asyncio.sleep(0)
        assert calls == ["previous", "cancel"]
    finally:
        await second_life.__aexit__(None, None, None)
    assert current[0] is previous


def test_runtime_close_detaches_resources_without_closing_the_callers_database(db):
    first = {"first": SimpleNamespace(sdk="first", stream=_unstreamed)}
    runtime = AgentRuntime(db, first)
    assert runtime.is_open
    runtime.close()
    runtime.close()
    assert not runtime.is_open
    with pytest.raises(RuntimeError, match="AgentRuntime is not open"):
        _ = runtime.db
    with pytest.raises(RuntimeError, match="AgentRuntime is not open"):
        _ = runtime.adapters
    with db.read() as view:
        assert view is not None

    runtime.open(db)
    assert runtime.is_open
    assert runtime.adapters == {}
    runtime.close()
    second = {"second": SimpleNamespace(sdk="second", stream=_unstreamed)}
    runtime.open(db, second)
    assert runtime.db is db
    assert runtime.adapters == second
    runtime.close()


async def test_database_factory_is_lazy_and_owned_by_lifespan(tmp_path):
    opened = []

    def factory():
        database = Database.open(tmp_path / "factory.redb")
        opened.append(database)
        return database

    app = build_fastapi_app(adapters={}, extensions={}, db_factory=factory)
    assert opened == []
    async with app.router.lifespan_context(app):
        assert len(opened) == 1
        assert app.state.db is opened[0]
        with opened[0].read() as view:
            assert view.tables()
    with pytest.raises(RuntimeError, match="closed"), opened[0].read():
        pass


def test_database_factory_and_injected_handle_are_mutually_exclusive(db):
    with pytest.raises(ValueError, match="either db or db_factory"):
        build_fastapi_app(adapters={}, db=db, db_factory=lambda: db)


def test_headless_checks_extension_keys_and_uses_the_same_order_as_http():
    with pytest.raises(ValueError, match="does not match"):
        AgentRuntime(extensions={"alias": Extension("probe")}, feature_flags={"alias": False})
    with pytest.raises(ValueError, match="extension id"):
        AgentRuntime(extensions={"bad-id": Extension("bad-id")})
    extension_map = {name: Extension(name, turn=Turn(hooks=object())) for name in ("beta", "alpha")}
    runtime = AgentRuntime(extensions=extension_map)
    assert [name for name, _ in runtime.agent_space(None).turn_hooks] == ["alpha", "beta"]


async def test_http_lifespan_cannot_detach_an_already_open_runtime(tmp_path, db):
    path = tmp_path / "http.redb"
    app = build_fastapi_app(db_factory=lambda: Database.open(path), extensions={})
    runtime = app.state.lifecycle.runtime
    runtime.open(db)
    try:
        with pytest.raises(RuntimeError, match="already open"):
            async with app.router.lifespan_context(app):
                pytest.fail("overlapping startup")
        assert runtime.db is db
        assert not path.exists()
    finally:
        runtime.close()


@pytest.mark.parametrize("http", [True, False])
async def test_first_startup_owns_runtime_before_applying_schemas(tmp_path, monkeypatch, http):
    path = tmp_path / "first.redb"
    app = build_fastapi_app(db_factory=lambda: Database.open(path), extensions={})
    runtime = app.state.lifecycle.runtime
    started, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    original = lifecycle.apply_schemas

    def blocked(*args):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return original(*args)

    monkeypatch.setattr("rb2.serve.lifecycle.apply_schemas" if http else "rb2.core.runtime.apply_schemas", blocked)

    async def start():
        scope = app.router.lifespan_context(app) if http else runtime.lifespan(lambda: Database.open(path))
        async with scope:
            assert runtime.is_open

    task = asyncio.create_task(start())
    try:
        await asyncio.wait_for(started.wait(), 2)
        with pytest.raises(RuntimeError, match="already open"):
            async with runtime.lifespan(lambda: pytest.fail("opened second database")):
                pytest.fail("overlapping startup")
    finally:
        release.set()
        await task
    assert not runtime.is_open


async def test_lifespan_directory_lookup_does_not_follow_the_next_database(db):
    async def default(ids):
        return {key: "default" for key in ids}

    async def first(ids):
        return {key: "first" for key in ids}

    runtime = AgentRuntime(user_names=default)
    runtime.open(db, user_names=first)
    assert await runtime._user_names(["owner"]) == {"owner": "first"}
    runtime.close()
    runtime.open(db)
    try:
        assert await runtime._user_names(["owner"]) == {"owner": "default"}
    finally:
        runtime.close()


@pytest.mark.parametrize("http", [True, False])
def test_loop_shutdown_joins_schema_worker_before_closing_database(monkeypatch, http):
    entered, release = threading.Event(), threading.Event()
    order = []
    database = SimpleNamespace(close=lambda: order.append("close"))
    app = build_fastapi_app(db_factory=lambda: database, extensions={})
    runtime = app.state.lifecycle.runtime

    def blocked(*args):
        entered.set()
        assert release.wait(5)
        order.append("schema")
        return {}

    monkeypatch.setattr("rb2.serve.lifecycle.apply_schemas" if http else "rb2.core.runtime.apply_schemas", blocked)

    async def start():
        scope = app.router.lifespan_context(app) if http else runtime.lifespan(lambda: database)
        async with scope:
            pytest.fail("startup yielded during shutdown")

    async def main():
        task = asyncio.create_task(start())
        assert await asyncio.to_thread(entered.wait, 5)
        assert not task.done()
        # asyncio.run cancels every outstanding Task when main returns.
        asyncio.get_running_loop().call_later(0.05, release.set)

    asyncio.run(main())
    assert order == ["schema", "close"]
    assert not runtime.is_open


class _KeepPolicy:
    async def prepare(self, record):
        return record


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, False),
        ({"persistence_policy": _KeepPolicy()}, True),
        ({"persistence_policy": _KeepPolicy(), "defer_title": False}, False),
        ({"defer_title": True}, True),
    ],
)
@pytest.mark.parametrize("via_application", [True, False])
async def test_defer_title_default_propagates_to_the_runtime(db, options, expected, via_application):
    if via_application:
        app = rb2.create_app().fastapi(db=db, extensions={}, **options)
    else:
        app = build_fastapi_app(db=db, extensions={}, **options)
    async with app.router.lifespan_context(app):
        assert app.state.runtime.defer_title is expected
