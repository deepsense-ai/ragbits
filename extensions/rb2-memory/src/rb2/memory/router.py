"""The ``/api/memory`` routes: the calling user's corpus and the two switches.

Identity comes from the ``Principal`` dependency and **never** from the payload — every row is
keyed by who is asking, so there is nothing a client could send to reach another user's memory.
An entry id travels in the query or the JSON body, never a path segment (ADR 0054). A missing
entry and someone else's entry answer the same 404. When the extension is installed but memory
is not enabled — no cipher was configured — every route here answers 404 too: a panel write
against a server that would store plaintext must not land.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from rb2.history.tables import now_utc
from rb2.serve.identity import Principal, get_principal

from .model import MAX_CONTENT_CHARS, MemoryEntry, MemoryRefused, MemoryType
from .service import MemoryService
from .store import EXTENSION_ID

router = APIRouter()


class MemoryCreate(BaseModel):
    """A note typed into the panel. No type is asked for: an entry the user wrote by hand is
    durable by definition, so it defaults to the one taxonomy entry without a TTL."""

    model_config = ConfigDict(extra="forbid")

    content: str = Field(min_length=1, max_length=MAX_CONTENT_CHARS)
    type: MemoryType = MemoryType.FACT


class MemoryUpdate(BaseModel):
    """An edit; omitted fields are untouched. ``confidence`` is what the panel shows as priority."""

    model_config = ConfigDict(extra="forbid")

    memory_id: str = Field(min_length=1, max_length=64)
    content: str | None = Field(default=None, min_length=1, max_length=MAX_CONTENT_CHARS)
    type: MemoryType | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)


class UserSwitch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True


class ConversationSwitch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(min_length=1, max_length=200)
    disabled: bool = False


def _service(request: Request) -> MemoryService:
    extension = getattr(request.app.state, "extensions", {}).get(EXTENSION_ID)
    if extension is None or not getattr(extension, "enabled", False):
        raise HTTPException(status_code=404, detail="memory is not enabled on this server")
    return extension.service_for(request.app.state.db)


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


@router.get("/api/memory")
async def api_list_memory(request: Request, principal: Principal = Depends(get_principal)) -> dict:
    """The caller's whole corpus, newest first, with their own switch folded in."""
    service = _service(request)
    user_id = _identified(principal)
    entries = await service.store.alist(principal.tenant_key, user_id)
    return {
        "enabled": await service.store.auser_enabled(principal.tenant_key, user_id),
        "memories": await _payloads(service, principal.tenant_key, user_id, entries),
    }


@router.post("/api/memory", status_code=201)
async def api_create_memory(
    body: MemoryCreate, request: Request, principal: Principal = Depends(get_principal)
) -> dict:
    """Add an entry by hand. 422 when the corpus is full and nothing could be evicted."""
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
    """Edit an entry's text, type or priority. Rewritten text re-authors the entry as the user's
    own; a priority change alone leaves authorship as it was."""
    service = _service(request)
    user_id = _identified(principal)
    entry = await service.store.aupdate(
        principal.tenant_key,
        user_id,
        body.memory_id,
        content=body.content.strip() if body.content is not None else None,
        memory_type=body.type,
        confidence=body.confidence,
        reauthor=body.content is not None,
    )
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
    """Wipe the caller's corpus. A POST to a named action rather than a bare DELETE, so a client
    that forgot the ``memory_id`` query cannot erase everything by accident."""
    service = _service(request)
    await service.store.adelete_all(principal.tenant_key, _identified(principal))
    return Response(status_code=204)


@router.put("/api/memory/switch")
async def api_user_switch(body: UserSwitch, request: Request, principal: Principal = Depends(get_principal)) -> dict:
    """Turn memory on or off for the caller, across conversations. Off stops both injection and
    extraction; the entries are kept, not deleted."""
    service = _service(request)
    user_id = _identified(principal)
    await service.store.aset_user_enabled(principal.tenant_key, user_id, body.enabled)
    return {"enabled": body.enabled}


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


__all__ = ["ConversationSwitch", "MemoryCreate", "MemoryUpdate", "UserSwitch", "router"]
