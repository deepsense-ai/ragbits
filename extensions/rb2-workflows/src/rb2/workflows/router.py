"""The ``/api/console/workflows`` routes: launcher-only, one fixed operation per route.

Nothing here answers a session or a bearer. Each route requires the token the launcher mints for
*this* instance with the scope the operation needs — ``workflows-read`` for every ``GET``,
``workflows-manage`` for configuration writes, ``workflows-run`` for starting and cancelling runs
(:func:`rb2.serve.launcher.launcher_only`). The launcher checks the operator's own
``workflows.*`` permission for the project before it mints that token and relays, so the two
gates are independent: an operator without the permission never gets a token, and a token for one
scope opens no other route.

Workflow and run ids are path segments, so they are checked against the registered set and the
minted id shape before any adapter sees them.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from rb2.serve.launcher import launcher_only

from .catalog import WorkflowCatalog, WorkflowError

PREFIX = "/api/console/workflows"

#: The token scopes the launcher mints for these routes (`launcher/ragbits/src/identity.rs`).
SCOPE_READ = "workflows-read"
SCOPE_MANAGE = "workflows-manage"
SCOPE_RUN = "workflows-run"


class ConfigUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: Omitted keeps the stored switch; the console sends it with every save.
    enabled: bool | None = None
    config: dict[str, Any] = Field(default_factory=dict)


class EnabledUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    params: dict[str, Any] = Field(default_factory=dict)


def _refused(error: WorkflowError) -> JSONResponse:
    return JSONResponse({"detail": error.detail}, status_code=error.status)


def workflows_router(catalog: WorkflowCatalog) -> APIRouter:
    router = APIRouter(prefix=PREFIX, tags=["workflows"])
    read = [Depends(launcher_only(SCOPE_READ))]
    manage = [Depends(launcher_only(SCOPE_MANAGE))]
    run = [Depends(launcher_only(SCOPE_RUN))]

    @router.get("", dependencies=read)
    async def list_workflows() -> Any:
        return await catalog.describe()

    @router.get("/timeseries", dependencies=read)
    async def success_timeseries(range: str = "7d") -> Any:  # noqa: A002 — the wire name
        try:
            return await catalog.timeseries(range)
        except WorkflowError as error:
            return _refused(error)

    @router.get("/{workflow_id}/config", dependencies=read)
    async def get_config(workflow_id: str) -> Any:
        try:
            return await catalog.config(workflow_id)
        except WorkflowError as error:
            return _refused(error)

    @router.put("/{workflow_id}/config", dependencies=manage)
    async def put_config(workflow_id: str, body: ConfigUpdate) -> Any:
        try:
            await catalog.save_config(workflow_id, body.config, body.enabled)
        except WorkflowError as error:
            return _refused(error)
        return {"status": "ok"}

    @router.put("/{workflow_id}/enabled", dependencies=manage)
    async def put_enabled(workflow_id: str, body: EnabledUpdate) -> Any:
        try:
            await catalog.set_enabled(workflow_id, body.enabled)
        except WorkflowError as error:
            return _refused(error)
        return {"status": "ok"}

    @router.post("/{workflow_id}/run", dependencies=run)
    async def start_run(workflow_id: str, body: RunRequest) -> Any:
        try:
            started = await catalog.run(workflow_id, body.params)
        except WorkflowError as error:
            return _refused(error)
        return JSONResponse(catalog.wire(started), status_code=200 if started.terminal else 202)

    @router.get("/{workflow_id}/runs", dependencies=read)
    async def list_runs(workflow_id: str, limit: int = Query(20)) -> Any:
        try:
            return [catalog.wire(found) for found in await catalog.runs(workflow_id, limit)]
        except WorkflowError as error:
            return _refused(error)

    @router.get("/{workflow_id}/runs/{run_id}", dependencies=read)
    async def run_status(workflow_id: str, run_id: str) -> Any:
        try:
            return catalog.wire(await catalog.status(workflow_id, run_id))
        except WorkflowError as error:
            return _refused(error)

    @router.post("/{workflow_id}/runs/{run_id}/cancel", dependencies=run)
    async def cancel_run(workflow_id: str, run_id: str) -> Any:
        try:
            cancelled = await catalog.cancel(workflow_id, run_id)
        except WorkflowError as error:
            return _refused(error)
        return JSONResponse(catalog.wire(cancelled), status_code=200 if cancelled.terminal else 202)

    return router
