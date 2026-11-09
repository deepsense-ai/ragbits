"""The canvas's API: read a plan, find the plan of the open conversation, start a deep dive, and the
person's own edits — the plan's title, goal and summary; a section's title, brief, content and status;
adding and removing sections.

Every route is the caller's own: a plan is read and changed only by the person who made it, and a
plan someone else owns answers 404 exactly like one that does not exist. An edit carries the
``revision`` the canvas read; when the plan moved on meanwhile (the model rewrote it mid-turn) it
answers 409 and the canvas reads the plan again rather than overwrite the newer version.
"""

from __future__ import annotations

from collections.abc import Mapping

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from rb2.core.principal import Principal
from rb2.serve.identity import get_principal

from .capability import launch_message
from .model import (
    MAX_BRIEF,
    MAX_FINDINGS,
    MAX_SUMMARY,
    MAX_TITLE,
    Specialist,
    Status,
    WorkstreamDraft,
    wire,
    workstream,
)
from .store import PlanError, PlanStore, StaleRevision


class StatusChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    status: Status


class PlanEdit(BaseModel):
    """The person's edit of the plan itself; fields left out stay as they are."""

    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int
    title: str | None = Field(default=None, min_length=1, max_length=MAX_TITLE)
    goal: str | None = Field(default=None, max_length=MAX_BRIEF)
    summary: str | None = Field(default=None, max_length=MAX_SUMMARY)


class SectionEdit(BaseModel):
    """The person's edit of one section; fields left out stay as they are."""

    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int
    title: str | None = Field(default=None, min_length=1, max_length=MAX_TITLE)
    brief: str | None = Field(default=None, max_length=MAX_BRIEF)
    findings: str | None = Field(default=None, max_length=MAX_FINDINGS)
    status: Status | None = None


class SectionDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int
    title: str = Field(min_length=1, max_length=MAX_TITLE)
    brief: str = Field(default="", max_length=MAX_BRIEF)


class Revision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int


def _private(payload: object) -> JSONResponse:
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


def _person(principal: Principal = Depends(get_principal)) -> Principal:
    if not principal.user_id or principal.is_service_account:
        # 403, not 401: the credentials are valid, there is just no person to own a plan.
        raise HTTPException(403, "Plans need an identified person")
    return principal


def _refused(exc: PlanError) -> HTTPException:
    return HTTPException(409 if isinstance(exc, StaleRevision) else 404, str(exc))


def router(specialists: Mapping[str, Specialist]) -> APIRouter:
    routes = APIRouter(prefix="/api/planner")

    def store(request: Request, principal: Principal) -> PlanStore:
        return PlanStore(request.app.state.db, principal.tenant_key, principal.user_id)

    def answer(plan: dict) -> JSONResponse:
        return _private({"plan": wire(plan, dict(specialists))})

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
        return answer(plan)

    @routes.patch("/plans/{plan_id}")
    async def edit_plan(
        plan_id: str, body: PlanEdit, request: Request, principal: Principal = Depends(_person)
    ) -> JSONResponse:
        """The person edits the plan's title, goal or summary on the canvas."""
        fields = body.model_dump(exclude={"revision"}, exclude_none=True)

        def edit(row: dict, _txn: object) -> None:
            row.update({key: value.strip() for key, value in fields.items()})
            if "summary" in fields:
                row["summary_edited_by"] = "user"

        try:
            plan = await store(request, principal).change(plan_id, edit, expected_revision=body.revision)
        except PlanError as exc:
            raise _refused(exc) from exc
        return answer(plan)

    @routes.patch("/plans/{plan_id}/workstreams/{workstream_id}")
    async def edit_section(
        plan_id: str, workstream_id: str, body: SectionEdit, request: Request, principal: Principal = Depends(_person)
    ) -> JSONResponse:
        """The person edits a section's title, brief, content or status on the canvas."""
        fields = body.model_dump(exclude={"revision"}, exclude_none=True)
        for key in ("title", "brief", "findings"):
            if key in fields:
                fields[key] = fields[key].strip()
        try:
            plan = await store(request, principal).edit_workstream(
                plan_id, workstream_id, expected_revision=body.revision, edited_by="user", **fields
            )
        except PlanError as exc:
            raise _refused(exc) from exc
        return answer(plan)

    @routes.post("/plans/{plan_id}/workstreams")
    async def add_section(
        plan_id: str, body: SectionDraft, request: Request, principal: Principal = Depends(_person)
    ) -> JSONResponse:
        """The person adds a section on the canvas (no specialist: its deep dive runs as a generalist)."""
        draft = WorkstreamDraft(title=body.title.strip(), brief=body.brief.strip())
        try:
            plan = await store(request, principal).add_workstream(
                plan_id, draft, frozenset(specialists), expected_revision=body.revision
            )
        except PlanError as exc:
            raise _refused(exc) from exc
        return answer(plan)

    @routes.post("/plans/{plan_id}/workstreams/{workstream_id}/remove")
    async def remove_section(
        plan_id: str, workstream_id: str, body: Revision, request: Request, principal: Principal = Depends(_person)
    ) -> JSONResponse:
        """The person removes a section; its deep-dive conversations stay, no longer tied to the plan."""
        try:
            plan = await store(request, principal).remove_workstream(
                plan_id, workstream_id, expected_revision=body.revision
            )
        except PlanError as exc:
            raise _refused(exc) from exc
        return answer(plan)

    return routes
