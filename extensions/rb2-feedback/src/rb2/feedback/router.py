"""The ``/api/feedback`` routes, moved verbatim from the core server when feedback became an
extension. Identity comes from the ``Principal`` dependency; the database is the app's one
embedded :class:`rb2.db.Database` (``database(request)``)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from rb2.ext import Principal
from rb2.ext.http import database, extension_state, get_principal

from . import FeedbackRequest, FeedbackState, notify_sinks
from .store import EXTENSION_ID, FeedbackStore

router = APIRouter()


@router.post("/api/feedback")
async def api_feedback(body: FeedbackRequest, request: Request, principal: Principal = Depends(get_principal)) -> dict:
    """Record the user's thumbs up/down on one assistant message (idempotent — re-voting
    overwrites). Sending ``category``/``comment`` writes them (a null clears); omitting them rates
    the message and leaves any note the user already wrote alone — see ``FeedbackRequest``.

    403 when the app's config disables this rating (``like``/``dislike`` ``enabled: false``): the
    widget hides a disabled thumb, and the endpoint must not take what the UI does not offer.
    Checked before the conversation lookup, so the refusal says nothing about ownership.

    404 when the conversation isn't this tenant's, or isn't this caller's — and only then."""
    state: FeedbackState = extension_state(request, EXTENSION_ID)
    if body.rating not in state.ratings:
        raise HTTPException(status_code=403, detail=f"{body.rating!r} ratings are disabled")
    recorded = await FeedbackStore(database(request)).aupsert_feedback(
        principal.tenant_key,
        body.conversation_id,
        body.message_id,
        user_id=principal.user_id,
        rating=body.rating,
        category=body.category,
        comment=body.comment,
        apply_detail=body.detail_provided,
        allow_null_owner=principal.anonymous,
    )
    if not recorded:
        raise HTTPException(status_code=404, detail="unknown conversation")
    # The rating is stored; anything downstream (a mounted v1 ChatInterface's save_feedback, an
    # analytics pipeline) hears about it off the request path and best-effort — see `FeedbackSink`.
    notify_sinks(request.app, body, principal)
    return {"status": "ok"}


@router.delete("/api/feedback", status_code=204)
async def api_clear_feedback(
    conversation_id: str,
    message_id: str,
    request: Request,
    principal: Principal = Depends(get_principal),
) -> None:
    """Un-vote. The ids ride in the QUERY STRING, not the path: a conversation id is whatever the
    client sent as ``threadId`` and may legally contain a ``/``, which no path segment will match —
    a rating you can set but never clear is worse than a slightly longer URL.

    Idempotent by design: clearing a rating that was never there — or isn't this caller's
    conversation — is a 204, not a 404 or 403; the caller's intent (``no rating on this message``)
    is satisfied either way, and a non-owner's request must not even reveal whether a rating
    exists."""
    await FeedbackStore(database(request)).adelete_feedback(
        principal.tenant_key,
        conversation_id,
        message_id,
        principal.user_id,
        allow_null_owner=principal.anonymous,
    )
