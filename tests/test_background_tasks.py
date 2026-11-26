"""Background tasks (ADR 0170): started with the server, never awaited by startup, readable by handle."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import pytest
import rb2
from rb2.core.background import BackgroundTaskFailed, TaskContext, TaskState
from rb2.core.extension import Extension, Server


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    for name in ("RAGBITS_DISABLE_EXTENSIONS", "RAGBITS_AGGREGATE_URL", "RAGBITS_FRONTEND_DIST"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BASE_URL", "http://localhost:8000")
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "")
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")


async def test_startup_does_not_wait_and_a_waiter_resumes_when_the_task_says_ready(db):
    release = asyncio.Event()
    seen = {}

    async def fill(task: TaskContext) -> None:
        seen["db"] = task.runtime.db
        await release.wait()
        task.ready()
        await asyncio.Event().wait()

    application = rb2.create_app().background("fill", fill)
    handle = application.task("fill")
    app = application.fastapi(db=db, extensions={})
    async with app.router.lifespan_context(app):
        await asyncio.sleep(0)
        assert handle.state is TaskState.RUNNING
        assert not handle.is_ready
        waiter = asyncio.create_task(handle.wait(timeout=2))
        await asyncio.sleep(0)
        assert not waiter.done()
        release.set()
        await waiter
        assert handle.is_ready
        assert seen["db"] is db
    assert handle.state is TaskState.CANCELLED
    assert handle.is_ready


async def test_returning_makes_a_task_ready_and_finished(db):
    async def once(task: TaskContext) -> None:
        return None

    application = rb2.create_app().background("once", once)
    app = application.fastapi(db=db, extensions={})
    async with app.router.lifespan_context(app):
        await application.task("once").wait(timeout=2)
        assert application.task("once").state is TaskState.FINISHED


async def test_a_failure_before_ready_is_kept_and_raised_to_waiters_without_stopping_the_server(db):
    async def broken(task: TaskContext) -> None:
        raise ValueError("notion unreachable")

    application = rb2.create_app().background("broken", broken)
    handle = application.task("broken")
    app = application.fastapi(db=db, extensions={})
    async with app.router.lifespan_context(app):
        with pytest.raises(BackgroundTaskFailed) as failed:
            await handle.wait(timeout=2)
        assert failed.value.state is TaskState.FAILED
        assert isinstance(handle.error, ValueError)
        assert app.state.runtime.is_open


async def test_a_failure_after_ready_keeps_the_task_ready(db):
    async def flaky(task: TaskContext) -> None:
        task.ready()
        raise ValueError("refresh failed")

    application = rb2.create_app().background("flaky", flaky)
    handle = application.task("flaky")
    app = application.fastapi(db=db, extensions={})
    async with app.router.lifespan_context(app):
        await handle.wait(timeout=2)
        while handle.state is TaskState.RUNNING:
            await asyncio.sleep(0)
        assert handle.state is TaskState.FAILED
        assert handle.is_ready


async def test_wait_times_out_while_the_task_is_not_ready(db):
    async def slow(task: TaskContext) -> None:
        await asyncio.Event().wait()

    application = rb2.create_app().background("slow", slow)
    app = application.fastapi(db=db, extensions={})
    async with app.router.lifespan_context(app):
        with pytest.raises(asyncio.TimeoutError):
            await application.task("slow").wait(timeout=0.01)


async def test_ready_may_be_called_from_another_thread(db):
    async def threaded(task: TaskContext) -> None:
        await asyncio.to_thread(task.ready)
        await asyncio.Event().wait()

    application = rb2.create_app().background("threaded", threaded)
    app = application.fastapi(db=db, extensions={})
    async with app.router.lifespan_context(app):
        await application.task("threaded").wait(timeout=2)


async def test_tasks_start_after_extensions_and_are_cancelled_before_they_unwind(db):
    events = []

    async def work(task: TaskContext) -> None:
        events.append("task:start")
        try:
            await asyncio.Event().wait()
        finally:
            events.append("task:stop")

    @asynccontextmanager
    async def extension(ctx):
        events.append("extension:start")
        yield
        events.append("extension:stop")

    application = rb2.create_app().background("work", work)
    app = application.fastapi(db=db, extensions={"example": Extension(id="example", server=Server(lifespan=extension))})
    async with app.router.lifespan_context(app):
        await asyncio.sleep(0)
    assert events == ["extension:start", "task:start", "task:stop", "extension:stop"]


async def test_a_restarted_server_runs_the_task_afresh_and_wakes_waiters_from_before_start(db):
    runs = []

    async def count(task: TaskContext) -> None:
        runs.append(len(runs))

    application = rb2.create_app().background("count", count)
    handle = application.task("count")
    early = asyncio.create_task(handle.wait(timeout=2))
    app = application.fastapi(db=db, extensions={})
    for _ in range(2):
        async with app.router.lifespan_context(app):
            await handle.wait(timeout=2)
    await early
    assert runs == [0, 1]


@pytest.mark.parametrize("name", ["Notion", "notion-sync", "1st", ""])
def test_task_names_follow_the_extension_id_grammar(name: str) -> None:
    async def work(task: TaskContext) -> None:
        return None

    with pytest.raises(ValueError, match="invalid background task name"):
        rb2.create_app().background(name, work)


def test_a_name_is_declared_once_and_an_unknown_one_is_a_key_error() -> None:
    async def work(task: TaskContext) -> None:
        return None

    application = rb2.create_app().background("once", work)
    with pytest.raises(ValueError, match="already declared"):
        application.background("once", work)
    with pytest.raises(KeyError):
        application.task("other")
