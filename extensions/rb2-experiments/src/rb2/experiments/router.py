"""Fixed, launcher-signed console operations (``ragbits.experiments.v1``); no end-user route."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from rb2.ext.http import extension_state, launcher_only

from .model import ExperimentInput
from .service import ExperimentError
from .store import EXTENSION_ID

BODY_LIMIT = 64 * 1024
ID = r"^[a-f0-9]{32}$"


class Response(JSONResponse):
    def __init__(self, content, **kwargs):
        super().__init__(content, headers={"Cache-Control": "no-store"}, **kwargs)


def service(request: Request):
    """The running :class:`~rb2.experiments.service.ExperimentService` (503 while it is not)."""
    return extension_state(request, EXTENSION_ID)


async def body(request: Request) -> ExperimentInput:
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > BODY_LIMIT:
            raise ExperimentError(413, "Experiment exceeds 64 KiB")
        data.extend(chunk)
    try:
        return ExperimentInput.model_validate_json(data)
    except ValidationError as exc:
        first = exc.errors()[0] if exc.errors() else {}
        raise ExperimentError(422, f"Invalid experiment: {first.get('msg', 'invalid')}") from None


def router() -> APIRouter:
    routes = APIRouter(prefix="/api/console/experiments", default_response_class=Response)
    read = [Depends(launcher_only("experiments-read"))]
    manage = [Depends(launcher_only("experiments-manage"))]

    async def call(operation, status: int = 200):
        try:
            return Response(await operation, status_code=status)
        except ExperimentError as exc:
            return Response({"detail": exc.detail}, status_code=exc.status)

    async def save(request: Request, experiment_id: str | None = None):
        return await service(request).save(await body(request), experiment_id)

    @routes.get("", dependencies=read)
    async def describe(request: Request):
        return await call(service(request).describe())

    @routes.post("", dependencies=manage)
    async def create(request: Request):
        return await call(save(request), 201)

    @routes.put("/{experiment_id}", dependencies=manage)
    async def update(request: Request, experiment_id: str = Path(pattern=ID)):
        return await call(save(request, experiment_id))

    @routes.delete("/{experiment_id}", dependencies=manage)
    async def delete(request: Request, experiment_id: str = Path(pattern=ID)):
        return await call(service(request).delete(experiment_id))

    @routes.get("/{experiment_id}/summary", dependencies=read)
    async def summary(request: Request, experiment_id: str = Path(pattern=ID)):
        return await call(service(request).summary(experiment_id))

    return routes
