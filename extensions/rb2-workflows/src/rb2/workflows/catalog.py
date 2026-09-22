"""The workflow catalogue: every operation behind the console routes, framework-free.

The router is a thin HTTP face over this class, and an application's own triggers (a Slack
mention, a cron job it already runs) call :meth:`WorkflowCatalog.run` with another ``trigger`` so
their runs land in the same history under the same enabled/configuration rules.

Failures are :class:`WorkflowError` with the HTTP status the console contract assigns them.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from pydantic import ValidationError

from .model import (
    RUN_ID_RE,
    TERMINAL_STATUSES,
    NoConfig,
    RunContext,
    RunResult,
    RunUpdate,
    StoredConfig,
    Workflow,
    WorkflowRun,
)
from .stores import WorkflowConfigStore, WorkflowRunHistory

logger = logging.getLogger("rb2.workflows")

#: The wire contract version the catalogue serves; the console treats a descriptor without it as
#: the legacy synchronous contract.
CONTRACT = "ragbits.workflows/v1"

#: Range preset -> (bucket width in seconds, bucket count) for the success-rate trend.
TIMESERIES_RANGES: dict[str, tuple[int, int]] = {"24h": (3600, 24), "7d": (86400, 7), "30d": (86400, 30)}
MAX_RUNS_LIMIT = 100
_MESSAGE_MAX = 4_000


class WorkflowError(Exception):
    def __init__(self, status: int, detail: Any) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _errors(exc: ValidationError) -> list[dict[str, Any]]:
    """Validation errors without the rejected input: a refused secret is not echoed back."""
    return [
        {"loc": list(error["loc"]), "msg": error["msg"], "type": error["type"]}
        for error in exc.errors(include_url=False, include_input=False, include_context=False)
    ]


def _message(exc: BaseException) -> str:
    text = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
    return text[:_MESSAGE_MAX]


@dataclass(frozen=True)
class _Window:
    successful: int = 0
    failed: int = 0

    def add(self, status: str) -> _Window:
        if status == "success":
            return _Window(self.successful + 1, self.failed)
        if status == "failed":
            return _Window(self.successful, self.failed + 1)
        return self

    def wire(self) -> dict[str, int]:
        return {"successful": self.successful, "failed": self.failed}


class WorkflowCatalog:
    def __init__(
        self,
        registrations: Iterable[Workflow[Any, Any]],
        *,
        configs: WorkflowConfigStore,
        history: WorkflowRunHistory,
        clock: Callable[[], datetime] | None = None,
        source: Callable[[], Awaitable[Iterable[Workflow[Any, Any]]]] | None = None,
    ) -> None:
        self._workflows: dict[str, Workflow[Any, Any]] = {}
        for workflow in registrations:
            if not isinstance(workflow, Workflow):
                raise TypeError(f"workflows() takes Workflow registrations, got {type(workflow).__name__}")
            if workflow.id in self._workflows:
                raise ValueError(f"workflow id {workflow.id!r} is registered twice")
            self._workflows[workflow.id] = workflow
        for label, store, protocol in (
            ("configs", configs, WorkflowConfigStore),
            ("history", history, WorkflowRunHistory),
        ):
            if not isinstance(store, protocol):
                raise TypeError(f"workflows({label}=...) must implement {protocol.__name__}, got {store!r}")
        self._static = dict(self._workflows)
        self._source = source
        self.configs = configs
        self.history = history
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    async def refresh(self) -> None:
        """Atomically replace dynamic descriptors from the application's authoritative source."""
        if self._source is None:
            return
        resolved = dict(self._static)
        for workflow in await self._source():
            if not isinstance(workflow, Workflow):
                raise TypeError("workflow source must return Workflow registrations")
            if workflow.id in resolved:
                raise ValueError(f"workflow id {workflow.id!r} is registered twice")
            resolved[workflow.id] = workflow
        self._workflows = resolved

    # --- lookup ------------------------------------------------------------------------------

    @property
    def workflows(self) -> Mapping[str, Workflow[Any, Any]]:
        return dict(self._workflows)

    def workflow(self, workflow_id: str) -> Workflow[Any, Any]:
        found = self._workflows.get(workflow_id)
        if found is None:
            raise WorkflowError(404, "Unknown workflow")
        return found

    async def _stored(self, workflow: Workflow[Any, Any]) -> StoredConfig:
        stored = await self.configs.get(workflow.id)
        return stored if stored is not None else StoredConfig(workflow.enabled_by_default, {})

    # --- catalogue -----------------------------------------------------------------------------

    async def describe(self) -> list[dict[str, Any]]:
        await self.refresh()
        now = self._clock()
        stored = await self.configs.all()
        recent = await self.history.started_since(now - timedelta(days=7))
        day, week = {}, {}
        for run in recent:
            week[run.workflow_id] = week.get(run.workflow_id, _Window()).add(run.status)
            if run.started_at >= now - timedelta(days=1):
                day[run.workflow_id] = day.get(run.workflow_id, _Window()).add(run.status)
        described = []
        for workflow in self._workflows.values():
            latest = await self.history.recent(workflow.id, 1)
            row = stored.get(workflow.id)
            described.append(
                {
                    "contract": CONTRACT,
                    "id": workflow.id,
                    "title": workflow.title,
                    # The legacy console reads `name`; kept so an older console build still renders.
                    "name": workflow.title,
                    "description": workflow.description,
                    "production": workflow.production,
                    "triggers": list(workflow.triggers),
                    "enabled": row.enabled if row is not None else workflow.enabled_by_default,
                    "config_schema": workflow.config_schema(),
                    "run_params_schema": workflow.params_schema(),
                    "capabilities": {
                        "manual_run": workflow.params is not None,
                        "execution": workflow.execution,
                        "cancel": workflow.cancellable,
                    },
                    "stats": {
                        "last_run_at": latest[0].started_at.isoformat() if latest else None,
                        "last_status": latest[0].status if latest else None,
                        "window_24h": day.get(workflow.id, _Window()).wire(),
                        "window_7d": week.get(workflow.id, _Window()).wire(),
                    },
                }
            )
        return described

    async def timeseries(self, range_: str) -> dict[str, Any]:
        preset = TIMESERIES_RANGES.get(range_)
        if preset is None:
            raise WorkflowError(422, f"Unknown range; choose one of {sorted(TIMESERIES_RANGES)}")
        width, count = preset
        now = self._clock()
        last = int(now.timestamp()) // width * width
        first = last - (count - 1) * width
        buckets = [_Window() for _ in range(count)]
        for run in await self.history.started_since(datetime.fromtimestamp(first, timezone.utc)):
            if run.workflow_id not in self._workflows:
                continue
            index = (int(run.started_at.timestamp()) - first) // width
            if 0 <= index < count:
                buckets[index] = buckets[index].add(run.status)
        return {
            "range": range_,
            "bucket_seconds": width,
            "buckets": [
                {"start": datetime.fromtimestamp(first + i * width, timezone.utc).isoformat(), **bucket.wire()}
                for i, bucket in enumerate(buckets)
            ],
        }

    # --- configuration -------------------------------------------------------------------------

    async def config(self, workflow_id: str) -> dict[str, Any]:
        await self.refresh()
        stored = await self._stored(self.workflow(workflow_id))
        return {"enabled": stored.enabled, "config": stored.config}

    async def save_config(self, workflow_id: str, config: Mapping[str, Any], enabled: bool | None) -> None:
        await self.refresh()
        workflow = self.workflow(workflow_id)
        fixed = workflow.fixed_fields()
        clean = {key: value for key, value in config.items() if key not in fixed}
        try:
            validated = workflow.config.model_validate(clean)
        except ValidationError as exc:
            raise WorkflowError(422, _errors(exc)) from exc
        current = await self._stored(workflow)
        await self.configs.put(
            workflow.id,
            StoredConfig(
                enabled=current.enabled if enabled is None else enabled,
                config=validated.model_dump(mode="json", exclude_unset=True, exclude=set(fixed)),
            ),
        )

    async def set_enabled(self, workflow_id: str, enabled: bool) -> None:
        await self.refresh()
        workflow = self.workflow(workflow_id)
        current = await self._stored(workflow)
        await self.configs.put(workflow.id, StoredConfig(enabled=enabled, config=current.config))

    # --- runs ----------------------------------------------------------------------------------

    async def run(self, workflow_id: str, params: Mapping[str, Any], *, trigger: str = "manual") -> WorkflowRun:
        """Start one run. An inline run is finished when this returns; a background one is queued
        or running (or failed, when the adapter refused to start it)."""
        await self.refresh()
        workflow = self.workflow(workflow_id)
        if workflow.params is None and trigger == "manual":
            raise WorkflowError(400, "This workflow cannot be run manually")
        stored = await self._stored(workflow)
        if not stored.enabled:
            raise WorkflowError(409, "Workflow is disabled")
        try:
            # A run from the application's own trigger on a workflow with no run schema gets the
            # empty model, so an executor always receives validated parameters.
            params_model = workflow.params if workflow.params is not None else NoConfig
            validated_params = params_model.model_validate(dict(params))
        except ValidationError as exc:
            raise WorkflowError(422, _errors(exc)) from exc
        fixed = workflow.fixed_fields()
        try:
            config = workflow.config.model_validate({k: v for k, v in stored.config.items() if k not in fixed})
        except ValidationError as exc:
            raise WorkflowError(409, {"message": "Workflow configuration is invalid", "errors": _errors(exc)}) from exc

        run = WorkflowRun(
            id=uuid.uuid4().hex,
            workflow_id=workflow.id,
            trigger_source=trigger,
            status="running" if workflow.execution == "inline" else "queued",
            started_at=self._clock(),
        )
        context = RunContext(workflow.id, run.id, config, validated_params, trigger)
        await self.history.add(run)
        if workflow.execution == "inline":
            return await self._run_inline(workflow, run, context)
        try:
            handle = await workflow.executor.start(context)
        except Exception as exc:
            logger.exception("workflow %s refused to start run %s", workflow.id, run.id)
            return await self._finish(run, RunUpdate(status="failed", error=_message(exc)))
        if not isinstance(handle, str) or not handle:
            return await self._finish(run, RunUpdate(status="failed", error="Executor returned no run handle"))
        return await self.history.advance(run.model_copy(update={"handle": handle}))

    async def _run_inline(self, workflow: Workflow[Any, Any], run: WorkflowRun, context: RunContext) -> WorkflowRun:
        try:
            result = await workflow.executor(context)
            if not isinstance(result, RunResult):
                raise TypeError(f"executor returned {type(result).__name__}, expected RunResult")
        except asyncio.CancelledError:
            # The request went away mid-run; the record must not stay `running` forever.
            await asyncio.shield(self._finish(run, RunUpdate(status="failed", error="Run interrupted")))
            raise
        except Exception as exc:
            logger.exception("workflow %s run %s raised", workflow.id, run.id)
            return await self._finish(run, RunUpdate(status="failed", error=_message(exc)))
        return await self._finish(run, RunUpdate(**result.model_dump()))

    async def _finish(self, run: WorkflowRun, update: RunUpdate) -> WorkflowRun:
        """Record what a run became, through the history's conditional write.

        ``run`` may already be stale: another request (a cancel, a poll on another instance) can
        have finished the run between our read and this write. ``advance`` refuses to replace a
        terminal record, and what it returns — not ``run`` — is the answer.
        """
        terminal = update.status in TERMINAL_STATUSES
        changed = run.model_copy(
            update={
                **update.model_dump(),
                "finished_at": (run.finished_at or self._clock()) if terminal else None,
            }
        )
        return await self.history.advance(changed)

    async def _run(self, workflow_id: str, run_id: str) -> tuple[Workflow[Any, Any], WorkflowRun]:
        await self.refresh()
        workflow = self.workflow(workflow_id)
        if not RUN_ID_RE.fullmatch(run_id):
            raise WorkflowError(404, "Unknown run")
        run = await self.history.get(workflow.id, run_id)
        if run is None:
            raise WorkflowError(404, "Unknown run")
        return workflow, run

    async def status(self, workflow_id: str, run_id: str) -> WorkflowRun:
        """The run, refreshed from its background adapter while it is not terminal."""
        workflow, run = await self._run(workflow_id, run_id)
        if run.terminal or workflow.execution != "background" or not run.handle:
            return run
        try:
            update = await workflow.executor.status(run.handle)
            if not isinstance(update, RunUpdate):
                raise TypeError(f"status() returned {type(update).__name__}, expected RunUpdate")
        except Exception as exc:
            logger.exception("workflow %s status of run %s failed", workflow.id, run.id)
            raise WorkflowError(502, f"Run status unavailable: {_message(exc)}") from exc
        return await self._finish(run, update)

    async def cancel(self, workflow_id: str, run_id: str) -> WorkflowRun:
        workflow, run = await self._run(workflow_id, run_id)
        if not workflow.cancellable:
            raise WorkflowError(409, "This workflow does not support cancellation")
        if run.terminal:
            raise WorkflowError(409, "Run already finished")
        if not run.handle:
            raise WorkflowError(409, "Run has not started yet")
        try:
            await workflow.executor.cancel(run.handle)
        except Exception as exc:
            logger.exception("workflow %s cancel of run %s failed", workflow.id, run.id)
            raise WorkflowError(502, f"Cancellation failed: {_message(exc)}") from exc
        return await self.status(workflow_id, run_id)

    async def runs(self, workflow_id: str, limit: int) -> list[WorkflowRun]:
        await self.refresh()
        workflow = self.workflow(workflow_id)
        if not 1 <= limit <= MAX_RUNS_LIMIT:
            raise WorkflowError(422, f"limit must be between 1 and {MAX_RUNS_LIMIT}")
        return list(await self.history.recent(workflow.id, limit))

    def wire(self, run: WorkflowRun) -> dict[str, Any]:
        workflow = self._workflows.get(run.workflow_id)
        return {
            "id": run.id,
            "run_id": run.id,
            "workflow_id": run.workflow_id,
            "trigger_source": run.trigger_source,
            "status": run.status,
            "summary": run.summary,
            "error": run.error,
            "output": run.output,
            "started_at": run.started_at.isoformat(),
            "finished_at": run.finished_at.isoformat() if run.finished_at else None,
            "terminal": run.terminal,
            "cancellable": bool(workflow and workflow.cancellable and not run.terminal and run.handle),
        }
