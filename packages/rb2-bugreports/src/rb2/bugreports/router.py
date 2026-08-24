"""The ``POST /api/bug-reports`` route, moved verbatim from the core server when bug reports
became an extension."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from rb2.core.principal import Principal
from rb2.auth.config import auth_disabled
from rb2.auth.dependency import get_principal

from . import BugReportRequest, bug_reports_per_hour
from .store import BugReportStore, BugReportThrottled

router = APIRouter()


@router.post("/api/bug-reports", status_code=201)
async def api_bug_report(
    body: BugReportRequest, request: Request, principal: Principal = Depends(get_principal)
) -> dict:
    """File a bug report. ``conversation_id`` is optional — a user must be able to complain about
    the app itself, with no conversation in play. When given, it must be a conversation the caller
    owns — ``include_conversation`` grants a reviewer consent to read it later, so an unchecked id
    would let a user attach a stranger's transcript.

    Append-only and user-triggered, so it is rate-limited per user (429): nothing else stops an
    authenticated client from filling the table. The count and the insert are one transaction in
    the store — a check here followed by a write there would let a concurrent flood straight
    through the guard."""
    try:
        report_id = await BugReportStore(request.app.state.db).ainsert_bug_report(
            principal.tenant_key,
            user_id=principal.user_id,
            kind=body.kind,
            description=body.description,
            conversation_id=body.conversation_id,
            include_conversation=body.include_conversation,
            diagnostics=body.diagnostics.model_dump(exclude_none=True) if body.diagnostics else None,
            hourly_limit=bug_reports_per_hour(),
            allow_null_owner=auth_disabled(),
        )
    except BugReportThrottled:
        raise HTTPException(
            status_code=429,
            detail="too many bug reports filed recently; try again later",
            headers={"Retry-After": "3600"},
        ) from None
    if report_id is None:
        raise HTTPException(status_code=404, detail="unknown conversation")
    return {"id": report_id, "status": "new"}
