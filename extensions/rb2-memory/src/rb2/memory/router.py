"""The ``/api/memory`` routes: the calling user's corpus, the two switches and the proposals.

Identity comes from the ``Principal`` dependency and **never** from the payload — every row is
keyed by who is asking, so there is nothing a client could send to reach another user's memory.
An entry id travels in the query or the JSON body, never a path segment (ADR 0054). A missing
entry and someone else's entry answer the same 404, and so do a missing, lapsed or someone else's
proposal; one being saved answers 409 to a second save or a dismissal, and one that can never be
saved answers 410 and is gone. When the extension is installed but memory
is not enabled — no cipher was configured — every route here answers 404 too: a panel write
against a server that would store plaintext must not land.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from rb2.ext import Principal
from rb2.ext.http import database, extension_state, get_principal
from rb2.ext.record import now_utc

from .model import (
    MAX_CONTENT_CHARS,
    ConsentMode,
    MemoryEntry,
    MemoryProposal,
    MemoryProposalBusy,
    MemoryProposalGone,
    MemoryRefused,
    MemorySwitch,
    MemoryType,
)
from .service import MemoryService
from .store import EXTENSION_ID

router = APIRouter()


class MemoryCreate(BaseModel):
    """A note typed into the panel. The panel offers a type; without one, an entry the user wrote
    by hand is a fact, which is kept until the user deletes it."""

    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=MAX_CONTENT_CHARS)
    type: MemoryType = MemoryType.FACT


class MemoryUpdate(BaseModel):
    """An edit; omitted fields are untouched. ``confidence`` is what the panel shows as priority,
    and ``shareable`` lets group turns use the entry (ADR 0193)."""

    model_config = ConfigDict(extra="forbid")

    memory_id: str = Field(min_length=1, max_length=64)
    content: str | None = Field(default=None, min_length=1, max_length=MAX_CONTENT_CHARS)
    type: MemoryType | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    shareable: bool | None = None


class UserSwitch(BaseModel):
    """``enabled`` (on or off, keeping the chosen consent mode), ``consent`` (ask or auto, kept
    while memory is off), or both. An empty body turns memory on, as it did before consent modes."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    consent: ConsentMode | None = None

    @property
    def turns_on(self) -> bool:
        """An empty body; a field sent as ``null`` changes nothing."""
        return not self.model_fields_set


class ProposalAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proposal_id: str = Field(min_length=1, max_length=64)


class ConversationSwitch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(min_length=1, max_length=200)
    disabled: bool = False


def _service(request: Request) -> MemoryService:
    feature = extension_state(request, EXTENSION_ID, required=False)
    if feature is None or not getattr(feature, "enabled", False):
        raise HTTPException(status_code=404, detail="memory is not enabled on this server")
    return feature.service_for(database(request))


def _identified(principal: Principal) -> str:
    """A per-user resource needs a user: an embed token can carry ``user_id=""`` for every
    anonymous visitor, and keying private content on that would make one shared corpus."""
    if not principal.user_id:
        raise HTTPException(status_code=401, detail="memory needs an identified user")
    return principal.user_id


def _payload(entry: MemoryEntry, *, inactive_after_days: int, source_available: bool) -> dict[str, Any]:
    now = now_utc()
    expires = entry.expires_at
    return {
        "id": entry.id,
        "type": entry.type.value,
        "layer": entry.layer.value,
        "content": entry.content,
        "provenance": entry.provenance.value,
        "source_conversation_id": entry.source_conversation_id,
        "source_available": source_available,
        "confidence": entry.confidence,
        "use_count": entry.use_count,
        "last_used_at": entry.last_used_at.isoformat(),
        "reinforce_count": entry.reinforce_count,
        "last_reinforced_at": entry.last_reinforced_at.isoformat() if entry.last_reinforced_at else None,
        "inactive": entry.is_inactive(now, inactive_after_days),
        "expires_at": expires.isoformat() if expires else None,
        "valid_from": entry.valid_from.isoformat(),
        "created_at": entry.created_at.isoformat(),
        "updated_at": entry.updated_at.isoformat(),
        "shareable": entry.shareable,
    }


async def _payloads(service: MemoryService, tenant_id: str, user_id: str, entries: list[MemoryEntry]) -> list[dict]:
    sources = {e.source_conversation_id for e in entries if e.source_conversation_id is not None}
    alive = await service.store.alive_conversations(tenant_id, user_id, sources)
    days = service.policy.inactive_after_days
    return [
        _payload(
            entry,
            inactive_after_days=days,
            source_available=entry.source_conversation_id is None or entry.source_conversation_id in alive,
        )
        for entry in entries
    ]


def _proposal_payload(proposal: MemoryProposal) -> dict[str, Any]:
    candidate = proposal.candidate
    return {
        "id": proposal.id,
        "conversation_id": proposal.conversation_id,
        "action": candidate.action,
        "type": candidate.type.value,
        "content": candidate.content,
        "target_id": candidate.target_id,
        "previous": proposal.previous,
        "created_at": proposal.created_at.isoformat(),
        "expires_at": proposal.expires_at.isoformat(),
    }


def _switch_payload(switch: MemorySwitch) -> dict[str, Any]:
    return {"enabled": switch.enabled, "consent": switch.consent.value}


@router.get("/api/memory")
async def api_list_memory(request: Request, principal: Principal = Depends(get_principal)) -> dict:
    """The caller's whole corpus, newest first, with their own switch folded in: ``enabled`` and
    ``consent`` (ask or auto: the consent mode that applies while memory is on, also reported while
    it is off)."""
    service = _service(request)
    user_id = _identified(principal)
    entries = await service.store.alist(principal.tenant_key, user_id)
    switch = await service.switch(principal.tenant_key, user_id)
    return {**_switch_payload(switch), "memories": await _payloads(service, principal.tenant_key, user_id, entries)}


@router.post("/api/memory", status_code=201)
async def api_create_memory(
    body: MemoryCreate, request: Request, principal: Principal = Depends(get_principal)
) -> dict:
    """Add an entry by hand. 422 when the corpus is full and nothing could be evicted, for text
    memory never keeps, or when the policy's screen refuses it."""
    service = _service(request)
    user_id = _identified(principal)
    try:
        entry = await service.create_note(principal.tenant_key, user_id, body.content.strip(), body.type)
    except MemoryRefused as refused:
        raise HTTPException(status_code=422, detail=str(refused)) from refused
    return (await _payloads(service, principal.tenant_key, user_id, [entry]))[0]


@router.patch("/api/memory")
async def api_update_memory(
    body: MemoryUpdate, request: Request, principal: Principal = Depends(get_principal)
) -> dict:
    """Edit an entry's text, type, priority or sharing. Rewritten text re-authors the entry as the
    user's own; the other fields leave authorship as it was. New text is checked like a new
    entry's: 422 for text memory never keeps or the policy's screen refuses. Text equal to the
    stored one is no change of text."""
    service = _service(request)
    user_id = _identified(principal)
    content = body.content.strip() if body.content is not None else None
    if content is not None:
        current = await service.store.aget(principal.tenant_key, user_id, body.memory_id)
        if current is None:
            raise HTTPException(status_code=404, detail="unknown memory")
        if current.content == content:
            content = None
    try:
        if content is not None:
            await service.admit_typed_text(content)
        entry = await service.store.aupdate(
            principal.tenant_key,
            user_id,
            body.memory_id,
            content=content,
            memory_type=body.type,
            confidence=body.confidence,
            shareable=body.shareable,
            reauthor=content is not None,
        )
    except MemoryRefused as refused:
        raise HTTPException(status_code=422, detail=str(refused)) from refused
    if entry is None:
        raise HTTPException(status_code=404, detail="unknown memory")
    return (await _payloads(service, principal.tenant_key, user_id, [entry]))[0]


@router.delete("/api/memory", status_code=204)
async def api_delete_memory(
    request: Request,
    memory_id: str = Query(min_length=1, max_length=64),
    principal: Principal = Depends(get_principal),
) -> Response:
    """Forget one entry."""
    service = _service(request)
    if not await service.store.adelete(principal.tenant_key, _identified(principal), memory_id):
        raise HTTPException(status_code=404, detail="unknown memory")
    return Response(status_code=204)


@router.post("/api/memory/clear", status_code=204)
async def api_clear_memory(request: Request, principal: Principal = Depends(get_principal)) -> Response:
    """Wipe the caller's corpus and their waiting proposals. A POST to a named action rather than a
    bare DELETE, so a client that forgot the ``memory_id`` query cannot erase everything by accident."""
    service = _service(request)
    user_id = _identified(principal)
    await service.store.adelete_all(principal.tenant_key, user_id)
    await service.store.adelete_proposals(principal.tenant_key, user_id)
    return Response(status_code=204)


@router.put("/api/memory/switch")
async def api_user_switch(body: UserSwitch, request: Request, principal: Principal = Depends(get_principal)) -> dict:
    """Set the caller's switch across conversations: on or off, the consent mode, or both. Off
    stops both injection and extraction; the entries are kept, not deleted. Answers the switch as
    ``GET /api/memory`` reports it. 422 for a consent mode the deployment does not offer."""
    service = _service(request)
    user_id = _identified(principal)
    try:
        switch = await service.set_switch(
            principal.tenant_key, user_id, enabled=True if body.turns_on else body.enabled, consent=body.consent
        )
    except ValueError as refused:
        raise HTTPException(status_code=422, detail=str(refused)) from refused
    return _switch_payload(switch)


@router.get("/api/memory/proposals")
async def api_list_proposals(
    request: Request,
    conversation_id: str | None = Query(default=None, min_length=1, max_length=200),
    principal: Principal = Depends(get_principal),
) -> dict:
    """The caller's proposals still waiting for an answer, oldest first; only one conversation's
    when ``conversation_id`` is given."""
    service = _service(request)
    user_id = _identified(principal)
    proposals = await service.store.alist_proposals(principal.tenant_key, user_id, conversation_id)
    return {"proposals": [_proposal_payload(proposal) for proposal in proposals]}


@router.post("/api/memory/proposals/accept")
async def api_accept_proposal(
    body: ProposalAnswer, request: Request, principal: Principal = Depends(get_principal)
) -> dict:
    """Save a proposal. ``memory`` is the stored entry, or ``null`` when the save only reinforced
    one already stored. 409 while another save of it is in progress, 410 with a message for the
    user when it can never be saved (it is gone then), 422 when it cannot be saved now (it keeps
    waiting)."""
    service = _service(request)
    user_id = _identified(principal)
    try:
        saved = await service.save_proposal(principal.tenant_key, user_id, body.proposal_id)
    except LookupError as missing:
        raise HTTPException(status_code=404, detail="unknown proposal") from missing
    except MemoryProposalBusy as busy:
        raise HTTPException(status_code=409, detail="proposal is being saved") from busy
    except MemoryProposalGone as gone:
        raise HTTPException(status_code=410, detail=str(gone)) from gone
    except MemoryRefused as refused:
        raise HTTPException(status_code=422, detail=str(refused)) from refused
    entry = None if saved is None else await service.store.aget(principal.tenant_key, user_id, saved.memory_id)
    if entry is None:
        return {"memory": None}
    return {"memory": (await _payloads(service, principal.tenant_key, user_id, [entry]))[0]}


@router.post("/api/memory/proposals/dismiss", status_code=204)
async def api_dismiss_proposal(
    body: ProposalAnswer, request: Request, principal: Principal = Depends(get_principal)
) -> Response:
    """Drop a proposal without saving it. 409 while a save of it is in progress."""
    service = _service(request)
    try:
        await service.dismiss_proposal(principal.tenant_key, _identified(principal), body.proposal_id)
    except LookupError as missing:
        raise HTTPException(status_code=404, detail="unknown proposal") from missing
    except MemoryProposalBusy as busy:
        raise HTTPException(status_code=409, detail="proposal is being saved") from busy
    return Response(status_code=204)


@router.get("/api/memory/conversation")
async def api_get_conversation_switch(
    request: Request,
    conversation_id: str = Query(min_length=1, max_length=200),
    principal: Principal = Depends(get_principal),
) -> dict:
    service = _service(request)
    user_id = _identified(principal)
    disabled = await service.store.aconversation_disabled(principal.tenant_key, user_id, conversation_id)
    return {"conversation_id": conversation_id, "disabled": disabled}


@router.put("/api/memory/conversation")
async def api_set_conversation_switch(
    body: ConversationSwitch, request: Request, principal: Principal = Depends(get_principal)
) -> dict:
    """Turn memory off (or back on) for one conversation. A conversation that is not the
    caller's stores nothing and 404s — reporting success would tell the panel the switch is set
    when it is not."""
    service = _service(request)
    user_id = _identified(principal)
    stored = await service.store.aset_conversation_disabled(
        principal.tenant_key, user_id, body.conversation_id, body.disabled, allow_null_owner=principal.anonymous
    )
    if not stored:
        raise HTTPException(status_code=404, detail="unknown conversation")
    return {"conversation_id": body.conversation_id, "disabled": body.disabled}


__all__ = ["ConversationSwitch", "MemoryCreate", "MemoryUpdate", "ProposalAnswer", "UserSwitch", "router"]
