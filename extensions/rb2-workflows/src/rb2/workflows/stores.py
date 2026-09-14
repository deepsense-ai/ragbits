"""The two storage seams an application fills: saved configuration and run history.

The feature declares no tables. A workflow's configuration and its runs usually already live in
the application's own database (and must be shared by every instance that serves the console), so
the application hands over adapters satisfying these protocols. The in-memory implementations are
reference adapters for examples and tests: per-process, and gone on restart.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Protocol, runtime_checkable

from .model import StoredConfig, WorkflowRun


@runtime_checkable
class WorkflowConfigStore(Protocol):
    async def get(self, workflow_id: str) -> StoredConfig | None: ...

    async def put(self, workflow_id: str, stored: StoredConfig) -> None: ...

    async def all(self) -> Mapping[str, StoredConfig]: ...


@runtime_checkable
class WorkflowRunHistory(Protocol):
    """Where runs are kept. **A terminal run is final**, and the adapter is what makes it so.

    Several callers write the same run: the request that started it, every status poll, a cancel —
    possibly on different instances sharing the store. Each read the run, awaited an executor, and
    writes what it learned, so any write may be stale. :meth:`advance` is therefore a conditional
    write that must be **atomic in the store itself** (one statement or one transaction — a
    process-local lock does not cover a second instance)::

        UPDATE workflow_runs SET status = :status, summary = :summary, ...
         WHERE workflow_id = :workflow_id AND id = :id
           AND status NOT IN ('success', 'failed', 'cancelled');
        -- then return the stored row, updated or not

    Non-terminal updates are last-writer-wins (a stale poll can show older progress); the first
    terminal write wins and every later write gets it back unchanged.
    :func:`rb2.workflows.contract.verify_run_history` checks an adapter against this.
    """

    async def add(self, run: WorkflowRun) -> None:
        """Insert a new run. Run ids are fresh ``uuid4`` values, never reused."""
        ...

    async def advance(self, run: WorkflowRun) -> WorkflowRun:
        """Atomically replace the stored run with ``run`` unless the stored one is terminal.
        Returns the run as stored afterwards."""
        ...

    async def get(self, workflow_id: str, run_id: str) -> WorkflowRun | None: ...

    async def recent(self, workflow_id: str, limit: int) -> Sequence[WorkflowRun]:
        """Newest first, at most ``limit``."""
        ...

    async def started_since(self, since: datetime) -> Sequence[WorkflowRun]:
        """Every workflow's runs started at or after ``since`` — what stats and trends fold over."""
        ...


class MemoryConfigStore:
    def __init__(self) -> None:
        self._rows: dict[str, StoredConfig] = {}

    async def get(self, workflow_id: str) -> StoredConfig | None:
        found = self._rows.get(workflow_id)
        return StoredConfig(found.enabled, dict(found.config)) if found else None

    async def put(self, workflow_id: str, stored: StoredConfig) -> None:
        self._rows[workflow_id] = StoredConfig(stored.enabled, dict(stored.config))

    async def all(self) -> Mapping[str, StoredConfig]:
        return {key: StoredConfig(row.enabled, dict(row.config)) for key, row in self._rows.items()}


class MemoryRunHistory:
    def __init__(self) -> None:
        self._runs: dict[tuple[str, str], WorkflowRun] = {}

    async def add(self, run: WorkflowRun) -> None:
        key = (run.workflow_id, run.id)
        if key in self._runs:
            raise ValueError(f"run {run.id} already exists")
        self._runs[key] = run.model_copy(deep=True)

    async def advance(self, run: WorkflowRun) -> WorkflowRun:
        # No await between the read and the write: atomic within the one process an in-memory
        # store can ever be shared by.
        key = (run.workflow_id, run.id)
        stored = self._runs.get(key)
        if stored is None:
            raise KeyError(f"unknown run {run.id}")
        if not stored.terminal:
            stored = self._runs[key] = run.model_copy(deep=True)
        return stored.model_copy(deep=True)

    async def get(self, workflow_id: str, run_id: str) -> WorkflowRun | None:
        found = self._runs.get((workflow_id, run_id))
        return found.model_copy(deep=True) if found else None

    async def recent(self, workflow_id: str, limit: int) -> Sequence[WorkflowRun]:
        runs = [run for (owner, _), run in self._runs.items() if owner == workflow_id]
        runs.sort(key=lambda run: run.started_at, reverse=True)
        return [run.model_copy(deep=True) for run in runs[:limit]]

    async def started_since(self, since: datetime) -> Sequence[WorkflowRun]:
        return [run.model_copy(deep=True) for run in self._runs.values() if run.started_at >= since]
