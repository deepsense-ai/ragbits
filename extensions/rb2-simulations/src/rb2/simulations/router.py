"""The ``/api/console/simulations`` routes: launcher-only, one fixed operation per route.

Nothing here answers a session or a bearer. Each route requires the token the launcher mints for
*this* instance with the scope the operation needs — ``simulations-read`` for every ``GET``,
``simulations-run`` for starting and cancelling runs (:func:`rb2.serve.launcher.launcher_only`).
The launcher checks the operator's own ``simulations.read`` / ``simulations.run`` permission for the
project before it mints that token and relays, so the two gates are independent.

The token is checked before the body is read: an unauthenticated caller cannot make the server
buffer or parse anything. The ``POST /runs`` body is then read with a hard size bound and
validated without echoing rejected input back.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from rb2.serve.launcher import launcher_only

from .model import BODY_MAX, RunRequest
from .service import SimulationError, SimulationService

PREFIX = "/api/console/simulations"

#: The token scopes the launcher mints for these routes.
SCOPE_READ = "simulations-read"
SCOPE_RUN = "simulations-run"


class SimulationResponse(JSONResponse):
    """Simulation diagnostics can contain sensitive transcripts; never cache their responses."""

    def __init__(self, content: Any, **kwargs: Any) -> None:
        headers = dict(kwargs.pop("headers", {}) or {})
        headers["Cache-Control"] = "no-store"
        super().__init__(content, headers=headers, **kwargs)


def _refused(status: int, detail: Any) -> JSONResponse:
    return SimulationResponse({"detail": detail}, status_code=status)


def _errors(exc: ValidationError) -> list[dict[str, Any]]:
    """Validation errors without the rejected input."""
    return [
        {"loc": list(error["loc"]), "msg": error["msg"], "type": error["type"]}
        for error in exc.errors(include_url=False, include_input=False, include_context=False)
    ]


async def _bounded_body(request: Request) -> bytes | None:
    """The request body, or ``None`` when it is larger than ``BODY_MAX`` bytes."""
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > BODY_MAX:
                return None
        except ValueError:
            return None
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > BODY_MAX:
            return None
        body += chunk
    return bytes(body)


def simulations_router(service: SimulationService) -> APIRouter:
    router = APIRouter(prefix=PREFIX, tags=["simulations"], default_response_class=SimulationResponse)
    read = [Depends(launcher_only(SCOPE_READ))]
    run = [Depends(launcher_only(SCOPE_RUN))]

    @router.get("", dependencies=read)
    async def describe() -> Any:
        return service.describe()

    @router.post("/runs", dependencies=run)
    async def start_run(request: Request) -> Any:
        body = await _bounded_body(request)
        if body is None:
            return _refused(413, f"Request body exceeds {BODY_MAX} bytes")
        try:
            parsed = RunRequest.model_validate_json(body or b"null")
        except ValidationError as exc:
            return _refused(422, _errors(exc))
        try:
            started = await service.submit(parsed)
        except SimulationError as error:
            return _refused(error.status, error.detail)
        return SimulationResponse(started.wire(), status_code=202)

    @router.get("/runs", dependencies=read)
    async def list_runs(limit: int = Query(20)) -> Any:
        try:
            return [found.wire() for found in await service.recent(limit)]
        except SimulationError as error:
            return _refused(error.status, error.detail)

    @router.get("/runs/{run_id}", dependencies=read)
    async def get_run(run_id: str) -> Any:
        try:
            return (await service.get(run_id)).wire()
        except SimulationError as error:
            return _refused(error.status, error.detail)

    @router.post("/runs/{run_id}/cancel", dependencies=run)
    async def cancel_run(run_id: str) -> Any:
        try:
            return (await service.cancel(run_id)).wire()
        except SimulationError as error:
            return _refused(error.status, error.detail)

    return router
