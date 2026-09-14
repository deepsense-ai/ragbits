"""Two workflow registrations an application might supply — one per executor shape.

``release-digest`` is **inline**: the run request waits, and the console shows its result at once.
``reindex`` is **background and cancellable**: :class:`ReindexJobs` owns its jobs (here asyncio
tasks in this process — a real application would hand them to the queue it already runs), and the
console polls the run until it is terminal and offers Cancel while it is not.

Nothing here imports FastAPI or knows about the launcher: registrations, schemas and executors are
plain application code; ``server.py`` composes them with storage adapters through ``app.use``.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from rb2.workflows import RunContext, RunResult, RunUpdate, Workflow, fixed

# --- release-digest: inline -------------------------------------------------------------------------

#: Demo entries, dated relative to now so the example reads the same whenever it is run.
CHANGELOG = [
    (timedelta(hours=20), "feat", "Workflow runs can be cancelled from the console"),
    (timedelta(hours=40), "fix", "Analytics layout survives a project restart"),
    (timedelta(days=3, hours=12), "feat", "Skills panel gains a SKILL.md editor"),
    (timedelta(days=12), "chore", "Dependency refresh"),
]


class DigestConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    audience: str = Field("#releases", title="Audience", min_length=1, max_length=80)
    kinds: list[Literal["feat", "fix", "chore"]] = Field(["feat", "fix"], title="Entry kinds")
    max_items: int = Field(10, title="Maximum entries", ge=1, le=50)
    source: str = fixed("changelog", title="Source")


class DigestParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    since_hours: int = Field(72, title="Look back (hours)", ge=1, le=24 * 30)


async def release_digest(context: RunContext[DigestConfig, DigestParams]) -> RunResult:
    window = timedelta(hours=context.params.since_hours)
    entries = [text for age, kind, text in CHANGELOG if kind in context.config.kinds and age <= window]
    entries = entries[: context.config.max_items]
    if not entries:
        return RunResult(status="failed", summary="Nothing to announce", error="No matching entries in the window")
    return RunResult(
        status="success",
        summary=f"{len(entries)} entries for {context.config.audience}",
        output={"entries": entries, "source": context.config.source},
    )


# --- reindex: background, cancellable -------------------------------------------------------------


class ReindexConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_size: int = Field(100, title="Batch size", ge=1, le=10_000)


class ReindexParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    collection: Literal["documents", "tickets", "people"] = Field("documents", title="Collection")
    batches: int = Field(5, title="Batches", ge=1, le=100)


class ReindexJobs:
    """A background, cancellable adapter: ``start`` hands back a handle, ``status`` and ``cancel``
    answer for it. The workflow feature never sees the task."""

    def __init__(self, *, seconds_per_batch: float = 1.0) -> None:
        self.seconds_per_batch = seconds_per_batch
        self._jobs: dict[str, asyncio.Task[int]] = {}
        self._progress: dict[str, int] = {}
        self._totals: dict[str, tuple[str, int, int]] = {}

    async def start(self, context: RunContext[ReindexConfig, ReindexParams]) -> str:
        handle = uuid.uuid4().hex
        params = context.params
        self._progress[handle] = 0
        self._totals[handle] = (params.collection, params.batches, context.config.batch_size)
        self._jobs[handle] = asyncio.create_task(self._work(handle, params.batches))
        return handle

    async def _work(self, handle: str, batches: int) -> int:
        for _ in range(batches):
            await asyncio.sleep(self.seconds_per_batch)
            self._progress[handle] += 1
        return batches

    async def status(self, handle: str) -> RunUpdate:
        task = self._jobs.get(handle)
        if task is None:
            return RunUpdate(status="failed", error="Job is unknown to this process")
        collection, batches, size = self._totals[handle]
        done = self._progress[handle]
        if task.cancelled():
            return RunUpdate(status="cancelled", summary=f"Stopped after {done}/{batches} batches of {collection}")
        if not task.done():
            return RunUpdate(status="running", summary=f"{done}/{batches} batches of {collection}")
        if task.exception() is not None:
            return RunUpdate(status="failed", error=str(task.exception()))
        return RunUpdate(
            status="success",
            summary=f"Reindexed {done * size} {collection} records",
            output={"collection": collection, "records": done * size},
        )

    async def cancel(self, handle: str) -> None:
        task = self._jobs.get(handle)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def registrations(jobs: ReindexJobs | None = None) -> list[Workflow]:
    return [
        Workflow(
            id="release-digest",
            title="Release digest",
            description="Summarize recent changelog entries for an audience.",
            config=DigestConfig,
            params=DigestParams,
            executor=release_digest,
            triggers=("manual", "weekly"),
            enabled_by_default=True,
        ),
        Workflow(
            id="reindex",
            title="Search reindex",
            description="Rebuild one search collection in batches; can be stopped mid-way.",
            config=ReindexConfig,
            params=ReindexParams,
            executor=jobs or ReindexJobs(),
            production=False,
        ),
    ]
