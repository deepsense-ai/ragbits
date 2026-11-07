"""The canvas's API: read a plan, find the plan of the open conversation, start a workstream, set a status.

Every route is the caller's own: a plan is read and changed only by the person who made it, and a
plan someone else owns answers 404 exactly like one that does not exist.
"""

from __future__ import annotations

from collections.abc import Mapping

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from rb2.core.principal import Principal
from rb2.serve.identity import get_principal

from .capability import launch_message
from .model import Specialist, Status, wire, workstream
from .store import PlanError, PlanStore


class StatusChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    status: Status


def _private(payload: object) -> JSONResponse:
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


def _person(principal: Principal = Depends(get_principal)) -> Principal:
    if not principal.user_id or principal.is_service_account:
        # 403, not 401: the credentials are valid, there is just no person to own a plan.
        raise HTTPException(403, "Plans need an identified person")
    return principal


def router(specialists: Mapping[str, Specialist]) -> APIRouter:
    routes = APIRouter(prefix="/api/planner")

    def store(request: Request, principal: Principal) -> PlanStore:
        return PlanStore(request.app.state.db, principal.tenant_key, principal.user_id)

    @routes.get("/conversations/{conversation_id}")
    async def for_conversation(
        conversation_id: str, request: Request, principal: Principal = Depends(_person)
    ) -> JSONResponse:
        """The plan the conversation is home to or works for, with the conversation's role in it."""
        plan, link = await store(request, principal).for_conversation(conversation_id)
        if plan is None or link is None:
            return _private({"plan": None})
        return _private(
            {"plan": wire(plan, dict(specialists)), "role": link["role"], "workstream_id": link.get("workstream_id")}
        )

    @routes.get("/plans/{plan_id}")
    async def read(plan_id: str, request: Request, principal: Principal = Depends(_person)) -> JSONResponse:
        plan = await store(request, principal).plan(plan_id)
        if plan is None:
            raise HTTPException(404, "No such plan")
        return _private({"plan": wire(plan, dict(specialists))})

    @routes.post("/plans/{plan_id}/workstreams/{workstream_id}/launch")
    async def launch(
        plan_id: str, workstream_id: str, request: Request, principal: Principal = Depends(_person)
    ) -> JSONResponse:
        """The first message of the workstream's conversation; the canvas sends it in a fresh conversation."""
        plan = await store(request, principal).plan(plan_id)
        if plan is None or workstream(plan, workstream_id) is None:
            raise HTTPException(404, "No such workstream")
        return _private({"message": launch_message(plan, workstream_id)})

    @routes.put("/plans/{plan_id}/workstreams/{workstream_id}/status")
    async def set_status(
        plan_id: str,
        workstream_id: str,
        body: StatusChange,
        request: Request,
        principal: Principal = Depends(_person),
    ) -> JSONResponse:
        try:
            plan = await store(request, principal).edit_workstream(plan_id, workstream_id, status=body.status)
        except PlanError as exc:
            raise HTTPException(404, str(exc)) from exc
        return _private({"plan": wire(plan, dict(specialists))})

    return routes
