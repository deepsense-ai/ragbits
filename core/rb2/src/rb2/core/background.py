"""Background tasks: work an application starts with the server and does not wait for (ADR 0170).

A background task is declared on the app, started once the host's lifespan has entered every
extension and mount, and cancelled before they unwind — the same window a channel runs in. Startup
never waits for one: the server answers requests while the task is still running. What a request
may need is the task's *readiness*, so every task has a handle that can be read and awaited::

    async def fill_index(task: TaskContext) -> None:
        await index.load()
        task.ready()                 # what the work promised is usable from here on
        while True:                  # a task may keep running after it is ready
            await asyncio.sleep(3600)
            await index.refresh()

    app = rb2.create_app().background("search_index", fill_index)
    index_task = app.task("search_index")

    # in a tool, a route, a hook:
    if index.is_empty():
        await index_task.wait(timeout=30)

Returning from the work makes the task ready as well, so a one-shot fill needs no ``ready()``.
Readiness latches for the run: a task that failed after it became ready stays ready, since what it
had made usable still is — its ``state`` says it stopped. ``wait()`` raises
:class:`BackgroundTaskFailed` when the task ends without having become ready.
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import logging
import re
from collections.abc import Awaitable, Callable, Iterator, Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .runtime import AgentRuntime

logger = logging.getLogger("serve")

#: A task name follows the extension id's grammar: it names log lines and asyncio tasks.
TASK_NAME_RE = re.compile(r"[a-z][a-z0-9_]*\Z")


class TaskState(str, enum.Enum):
    """Where one run of a background task is."""

    PENDING = "pending"
    RUNNING = "running"
    FINISHED = "finished"
    FAILED = "failed"
    CANCELLED = "cancelled"


class BackgroundTaskFailed(RuntimeError):
    """A background task ended before it became ready."""

    def __init__(self, task: BackgroundTask) -> None:
        super().__init__(f"background task {task.name!r} ended {task.state.value} before it became ready")
        self.task_name = task.name
        self.state = task.state
        self.error = task.error


class TaskContext:
    """What the work receives: the live runtime and the way to say it is ready."""

    def __init__(self, task: BackgroundTask, runtime: AgentRuntime) -> None:
        self._task = task
        self.runtime = runtime

    def ready(self) -> None:
        """Mark the task ready. Idempotent; callable from any thread."""
        self._task._mark_ready()


#: The work of a background task.
TaskWork = Callable[[TaskContext], Awaitable[None]]


class BackgroundTask:
    """The handle of one declared background task — its state, and a way to await readiness.

    The handle exists from declaration, before the server starts, so whatever is composed with
    the app can hold it. Each lifespan run starts the task afresh, from ``pending``.
    """

    def __init__(self, name: str, work: TaskWork) -> None:
        if not TASK_NAME_RE.fullmatch(name):
            raise ValueError(f"invalid background task name {name!r}: expected [a-z][a-z0-9_]*")
        self.name = name
        self._work = work
        self._state = TaskState.PENDING
        self._ready = False
        self._error: BaseException | None = None
        self._settled = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def state(self) -> TaskState:
        return self._state

    @property
    def is_ready(self) -> bool:
        """Whether the work said it is ready, or finished, during this run."""
        return self._ready

    @property
    def error(self) -> BaseException | None:
        """The exception the work raised, when it failed."""
        return self._error

    async def wait(self, timeout: float | None = None) -> None:
        """Return once the task is ready.

        Raises:
            BackgroundTaskFailed: The task failed or was cancelled before it became ready.
            asyncio.TimeoutError: ``timeout`` seconds passed first.
        """
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        # A restart swaps the event and sets the old one, so a waiter moves on to the new run.
        while not (settled := self._settled).is_set():
            remaining = None if deadline is None else max(0.0, deadline - loop.time())
            await asyncio.wait_for(settled.wait(), remaining)
        if not self._ready:
            raise BackgroundTaskFailed(self)

    def start(self, runtime: AgentRuntime) -> asyncio.Task[None]:
        """Run the work on the running loop — called by the host's lifespan, not by applications."""
        self._loop = asyncio.get_running_loop()
        self._state = TaskState.RUNNING
        self._ready = False
        self._error = None
        previous, self._settled = self._settled, asyncio.Event()
        previous.set()
        return asyncio.create_task(self._run(runtime), name=f"background:{self.name}")

    async def _run(self, runtime: AgentRuntime) -> None:
        try:
            await self._work(TaskContext(self, runtime))
        except asyncio.CancelledError:
            self._end(TaskState.CANCELLED)
            raise
        except Exception as exc:
            self._error = exc
            self._end(TaskState.FAILED)
            logger.error("background task %r failed", self.name, exc_info=exc)
        else:
            self._latch_ready()
            self._end(TaskState.FINISHED)

    def _mark_ready(self) -> None:
        loop = self._loop
        if loop is None:
            raise RuntimeError(f"background task {self.name!r} is not running")
        try:
            on_loop = asyncio.get_running_loop() is loop
        except RuntimeError:
            on_loop = False
        if on_loop:
            self._latch_ready()
        else:
            loop.call_soon_threadsafe(self._latch_ready)

    def _latch_ready(self) -> None:
        if self._state is TaskState.RUNNING and not self._ready:
            self._ready = True
            self._settled.set()

    def _end(self, state: TaskState) -> None:
        self._state = state
        self._settled.set()


class BackgroundTasks(Mapping[str, BackgroundTask]):
    """The app's declared background tasks by name, in declaration order."""

    def __init__(self) -> None:
        self._tasks: dict[str, BackgroundTask] = {}

    def add(self, name: str, work: TaskWork) -> BackgroundTask:
        if name in self._tasks:
            raise ValueError(f"background task {name!r} is already declared")
        task = self._tasks[name] = BackgroundTask(name, work)
        return task

    def __getitem__(self, name: str) -> BackgroundTask:
        return self._tasks[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._tasks)

    def __len__(self) -> int:
        return len(self._tasks)


@contextlib.asynccontextmanager
async def running(tasks: Mapping[str, BackgroundTask], runtime: AgentRuntime):
    """Start every task without waiting for it; cancel and join them all on exit."""
    started = [task.start(runtime) for task in tasks.values()]
    try:
        yield
    finally:
        for task in started:
            task.cancel()
        for task in started:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
