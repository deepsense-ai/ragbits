"""The canvas's API: read a breakdown, find the breakdown of the open conversation, start a deep dive,
and the person's own edits — the breakdown's title, goal and summary; a section's title, brief,
content (or a structured section's data) and status; adding and removing sections as far as the
breakdown's template allows.

Every route is the caller's own: a breakdown is read and changed only by the person who made it, and
one someone else owns answers 404 exactly like one that does not exist. An edit carries the
``revision`` the canvas read; when the breakdown moved on meanwhile (the model rewrote it mid-turn) it
answers 409 and the canvas reads it again rather than overwrite the newer version. A change the
breakdown refuses — data that does not fit a section's shape, removing a template's section — answers
422 with the reason.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from rb2.ext import Principal
from rb2.ext.http import database, get_principal

from .capability import launch_message
from .model import MAX_BRIEF, MAX_CONTENT, MAX_SUMMARY, MAX_TITLE, Catalog, SectionDraft, Status, section, wire
from .store import BreakdownError, BreakdownStore, Refused, StaleRevision


class StatusChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    status: Status


class BreakdownEdit(BaseModel):
    """The person's edit of the breakdown itself; fields left out stay as they are."""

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
    content: str | None = Field(default=None, max_length=MAX_CONTENT)
    data: dict[str, Any] | None = None
    status: Status | None = None


class NewSection(BaseModel):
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
        # 403, not 401: the credentials are valid, there is just no person to own a breakdown.
        raise HTTPException(403, "Breakdowns need an identified person")
    return principal


def _refused(exc: BreakdownError) -> HTTPException:
    if isinstance(exc, StaleRevision):
        return HTTPException(409, str(exc))
    return HTTPException(422 if isinstance(exc, Refused) else 404, str(exc))


def router(catalog: Catalog) -> APIRouter:
    routes = APIRouter(prefix="/api/breakdown")

    def store(request: Request, principal: Principal) -> BreakdownStore:
        return BreakdownStore(database(request), principal.tenant_key, principal.user_id, catalog)

    def answer(row: dict) -> JSONResponse:
        return _private({"breakdown": wire(row, catalog)})

    @routes.get("/conversations/{conversation_id}")
    async def for_conversation(
        conversation_id: str, request: Request, principal: Principal = Depends(_person)
    ) -> JSONResponse:
        """The breakdown the conversation is home to or deep-dives, with the conversation's role in it."""
        row, link = await store(request, principal).for_conversation(conversation_id)
        if row is None or link is None:
            return _private({"breakdown": None})
        return _private({"breakdown": wire(row, catalog), "role": link["role"], "section_id": link.get("section_id")})

    @routes.get("/breakdowns/{breakdown_id}")
    async def read(breakdown_id: str, request: Request, principal: Principal = Depends(_person)) -> JSONResponse:
        row = await store(request, principal).breakdown(breakdown_id)
        if row is None:
            raise HTTPException(404, "No such breakdown")
        return answer(row)

    @routes.post("/breakdowns/{breakdown_id}/sections/{section_id}/launch")
    async def launch(
        breakdown_id: str, section_id: str, request: Request, principal: Principal = Depends(_person)
    ) -> JSONResponse:
        """The first message of a deep dive; the canvas sends it in a child conversation of the home."""
        row = await store(request, principal).breakdown(breakdown_id)
        if row is None or section(row, section_id) is None:
            raise HTTPException(404, "No such section")
        return _private(
            {"message": launch_message(row, section_id), "parent_conversation_id": row["home_conversation_id"]}
        )

    @routes.put("/breakdowns/{breakdown_id}/sections/{section_id}/status")
    async def set_status(
        breakdown_id: str,
        section_id: str,
        body: StatusChange,
        request: Request,
        principal: Principal = Depends(_person),
    ) -> JSONResponse:
        try:
            row = await store(request, principal).edit_section(breakdown_id, section_id, status=body.status)
        except BreakdownError as exc:
            raise _refused(exc) from exc
        return answer(row)

    @routes.patch("/breakdowns/{breakdown_id}")
    async def edit_breakdown(
        breakdown_id: str, body: BreakdownEdit, request: Request, principal: Principal = Depends(_person)
    ) -> JSONResponse:
        """The person edits the breakdown's title, goal or summary on the canvas."""
        fields = body.model_dump(exclude={"revision"}, exclude_none=True)

        def edit(row: dict, _txn: object) -> None:
            row.update({key: value.strip() for key, value in fields.items()})
            if "summary" in fields:
                row["summary_edited_by"] = "user"

        try:
            row = await store(request, principal).change(breakdown_id, edit, expected_revision=body.revision)
        except BreakdownError as exc:
            raise _refused(exc) from exc
        return answer(row)

    @routes.patch("/breakdowns/{breakdown_id}/sections/{section_id}")
    async def edit_section(
        breakdown_id: str,
        section_id: str,
        body: SectionEdit,
        request: Request,
        principal: Principal = Depends(_person),
    ) -> JSONResponse:
        """The person edits a section's title, brief, content (or data) or status on the canvas."""
        fields = body.model_dump(exclude={"revision"}, exclude_none=True)
        for key in ("title", "brief", "content"):
            if key in fields:
                fields[key] = fields[key].strip()
        try:
            row = await store(request, principal).edit_section(
                breakdown_id, section_id, expected_revision=body.revision, edited_by="user", **fields
            )
        except BreakdownError as exc:
            raise _refused(exc) from exc
        return answer(row)

    @routes.post("/breakdowns/{breakdown_id}/sections")
    async def add_section(
        breakdown_id: str, body: NewSection, request: Request, principal: Principal = Depends(_person)
    ) -> JSONResponse:
        """The person adds a free section (no specialist: its deep dive runs as a generalist)."""
        draft = SectionDraft(title=body.title.strip(), brief=body.brief.strip())
        try:
            row = await store(request, principal).add_section(breakdown_id, draft, expected_revision=body.revision)
        except BreakdownError as exc:
            raise _refused(exc) from exc
        return answer(row)

    @routes.post("/breakdowns/{breakdown_id}/sections/{section_id}/remove")
    async def remove_section(
        breakdown_id: str, section_id: str, body: Revision, request: Request, principal: Principal = Depends(_person)
    ) -> JSONResponse:
        """The person removes a free section; its deep dives stay, no longer tied to the breakdown."""
        try:
            row = await store(request, principal).remove_section(
                breakdown_id, section_id, expected_revision=body.revision
            )
        except BreakdownError as exc:
            raise _refused(exc) from exc
        return answer(row)

    return routes
