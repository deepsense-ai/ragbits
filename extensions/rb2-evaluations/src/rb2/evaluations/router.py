"""Fixed, launcher-signed console operations; no end-user tenant selector."""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from rb2.serve.launcher import launcher_only

from .model import Definition, Start
from .service import EvaluationError

BODY_LIMIT = 64 * 1024


class Response(JSONResponse):
    def __init__(self, content, **kwargs):
        super().__init__(content, headers={"Cache-Control": "no-store"}, **kwargs)


async def body(request, model):
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > BODY_LIMIT:
            raise EvaluationError(413, "Evaluation request exceeds 64 KiB")
        data.extend(chunk)
    try:
        return model.model_validate_json(data)
    except ValidationError:
        raise EvaluationError(422, "Invalid evaluation definition or request") from None


def router():
    routes = APIRouter(prefix="/api/console/evaluations", default_response_class=Response)
    read = [Depends(launcher_only("evaluations-read"))]
    manage = [Depends(launcher_only("evaluations-manage"))]
    run = [Depends(launcher_only("evaluations-run"))]

    async def call(operation):
        try:
            return await operation
        except EvaluationError as exc:
            return Response({"detail": exc.detail}, status_code=exc.status)

    @routes.get("", dependencies=read)
    async def describe(request: Request):
        return request.app.state.evaluations.describe()

    @routes.get("/definitions", dependencies=read)
    async def definitions(request: Request):
        return await call(request.app.state.evaluations.definitions())

    async def save(request, definition_id=None):
        try:
            definition = await body(request, Definition)
            return await request.app.state.evaluations.save(definition, definition_id)
        except EvaluationError as exc:
            return Response({"detail": exc.detail}, status_code=exc.status)

    @routes.post("/definitions", dependencies=manage)
    async def create(request: Request):
        return await save(request)

    @routes.put("/definitions/{definition_id}", dependencies=manage)
    async def update(request: Request, definition_id: str):
        return await save(request, definition_id)

    @routes.post("/runs", dependencies=run)
    async def submit(request: Request):
        try:
            parsed = await body(request, Start)
            result = await request.app.state.evaluations.submit(parsed.definition_id)
            return Response(result, status_code=202)
        except EvaluationError as exc:
            return Response({"detail": exc.detail}, status_code=exc.status)

    @routes.get("/runs", dependencies=read)
    async def recent(request: Request):
        return await call(request.app.state.evaluations.recent())

    @routes.get("/runs/{run_id}", dependencies=read)
    async def get(request: Request, run_id: str):
        return await call(request.app.state.evaluations.get(run_id))

    @routes.post("/runs/{run_id}/cancel", dependencies=run)
    async def cancel(request: Request, run_id: str):
        return await call(request.app.state.evaluations.cancel(run_id))

    return routes
