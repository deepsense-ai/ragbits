"""The ``POST /api/bug-reports`` route: store the report, then hand it to the configured
deliveries in order — each best-effort, none retried (see :mod:`rb2.bugreports.delivery`)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from rb2.ext import Principal
from rb2.ext.http import database, get_principal

# Module level, not inside the factory: FastAPI resolves the route's string annotations against
# this module's globals, and a name imported inside the closure is invisible to it — the body would
# silently become a required *query* parameter. The package imports this module lazily, from
# inside ``bugreports()``, so there is no cycle.
from . import MESSAGE_IDS_MAX, BugReportRequest, bug_reports_per_hour
from .deliveries import ReviewerShare
from .delivery import FiledReport, deliver_report, first_external_ref, shared_conversation_id
from .excerpt import ExcerptEvents
from .options import BugReportOptions
from .store import BugReportStore, BugReportThrottled
from .transcript import load_transcript

ID_MAX_CHARS = 200


class ExcerptPreviewRequest(BaseModel):
    """The messages whose excerpt the filer wants to see before sending."""

    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(min_length=1, max_length=ID_MAX_CHARS)
    message_ids: list[Annotated[str, Field(min_length=1, max_length=ID_MAX_CHARS)]] = Field(
        min_length=1, max_length=MESSAGE_IDS_MAX
    )


def bugreports_router(options: BugReportOptions) -> APIRouter:
    """One router per extension object, so the deliveries the app configured are the ones this
    route runs — like ``shares_router``, the closure is the configuration."""
    router = APIRouter(tags=["bugreports"])
    excerpt_policy = next((d.excerpt for d in options.deliveries if isinstance(d, ReviewerShare)), None)

    @router.post("/api/bug-reports/excerpt-preview")
    async def api_excerpt_preview(
        body: ExcerptPreviewRequest, request: Request, principal: Principal = Depends(get_principal)
    ) -> dict:
        """What reviewers would receive for a selection, before anything is filed: the turns of the
        excerpt a report with these ``message_ids`` would share, shaped like a conversation read
        (``{turns: [{turn_index, user, events}]}``).

        It is the share's own :class:`ExcerptEvents` under the same policy, over the caller's own log,
        and it writes nothing. 404 when the conversation is not the caller's (or no longer exists) and
        when this app shares no excerpts (no ``ReviewerShare``). An id the log does not hold selects
        nothing, so a selection of unknown ids previews as no turns.
        """
        if excerpt_policy is None:
            raise HTTPException(status_code=404, detail="this application shares no excerpts")
        turns = await ExcerptEvents.preview(
            database(request),
            principal.tenant_key,
            body.conversation_id,
            principal.user_id,
            body.message_ids,
            excerpt_policy,
            allow_null_owner=principal.anonymous,
        )
        if turns is None:
            raise HTTPException(status_code=404, detail="unknown conversation")
        return {"turns": turns}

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
        through the guard.

        The row is the outcome. What follows it — the deliveries — runs after the commit and cannot
        undo it: a tracker that is down loses its copy and the report stays filed, answered 201, with
        whatever ``external_ref`` the deliveries that did succeed produced. ``shared_conversation_id``
        names the conversation a delivery shared for the report (the source after a whole-conversation
        share, a copy an application made of a selection), ``null`` when none did.
        """
        db = database(request)
        if options.policy is not None:
            await options.policy.validate(db, principal, body)
        # The transcript exists for a delivery only under consent — the same flag the row records.
        # Without it nothing is even read. It is read before the row so a selection too large to
        # deliver, or one no saved turn holds (a turn is written when it ends, so a message still
        # streaming has no log row yet), is refused (422) rather than filed and then dropped by every
        # delivery. The turns it resolved to are pinned on the report: the excerpt reads the log again
        # and copies these, so what was checked here is what is shared (ADR 0185).
        transcript = None
        if options.deliveries and body.include_conversation and body.conversation_id is not None:
            transcript = await load_transcript(
                db,
                principal.tenant_key,
                body.conversation_id,
                principal.user_id,
                max_turns=options.max_transcript_turns,
                allow_null_owner=principal.anonymous,
                message_ids=body.message_ids,
            )
            if body.message_ids and transcript is not None and not transcript.turn_indices:
                raise HTTPException(
                    status_code=422,
                    detail="no saved message matches the selection; wait for the reply to finish or select again",
                )
            if body.message_ids and transcript is not None and transcript.chars > options.max_transcript_chars:
                raise HTTPException(
                    status_code=422,
                    detail=f"the selection holds more than {options.max_transcript_chars} characters; select fewer",
                )
        store = BugReportStore(db)
        try:
            report_id = await store.ainsert_bug_report(
                principal.tenant_key,
                user_id=principal.user_id,
                kind=body.kind,
                description=body.description,
                conversation_id=body.conversation_id,
                include_conversation=body.include_conversation,
                diagnostics=body.diagnostics.model_dump(exclude_none=True) if body.diagnostics else None,
                hourly_limit=bug_reports_per_hour(),
                allow_null_owner=principal.anonymous,
                message_id=body.message_id,
                message_ids=body.message_ids,
            )
        except BugReportThrottled:
            raise HTTPException(
                status_code=429,
                detail="too many bug reports filed recently; try again later",
                headers={"Retry-After": "3600"},
            ) from None
        if report_id is None:
            raise HTTPException(status_code=404, detail="unknown conversation")

        external_ref: str | None = None
        shared_id: str | None = None
        if options.deliveries:
            row = await store.aget_report(principal.tenant_key, report_id)
            report = FiledReport(
                tenant_id=principal.tenant_key,
                report_id=report_id,
                kind=body.kind,
                description=body.description,
                conversation_id=body.conversation_id,
                message_id=body.message_id if body.conversation_id is not None else None,
                include_conversation=body.include_conversation,
                diagnostics=body.diagnostics.model_dump(exclude_none=True) if body.diagnostics else None,
                filer=principal,
                created_at=row["created_at"] if row is not None else None,  # type: ignore[arg-type]
                message_ids=tuple(body.message_ids),
                turn_indices=transcript.turn_indices if transcript is not None else (),
            )
            results = await deliver_report(options.deliveries, report, transcript)
            external_ref = first_external_ref(results)
            shared_id = shared_conversation_id(results)
            if external_ref is not None:
                await store.aset_external_ref(principal.tenant_key, report_id, external_ref)
        return {"id": report_id, "status": "new", "external_ref": external_ref, "shared_conversation_id": shared_id}

    return router
