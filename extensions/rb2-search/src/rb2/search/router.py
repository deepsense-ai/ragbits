"""``GET /api/search?q=…`` — the one route."""

from __future__ import annotations

from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from rb2.serve.identity import Principal, get_principal

from .search import EXTENSION_ID, ConversationSearch, searchable_rows

router = APIRouter()

#: A query longer than this is not a keyword; refusing it keeps the per-request scan bounded.
MAX_QUERY_CHARS = 200


def _extension(request: Request):
    extension = getattr(request.app.state, "extensions", {}).get(EXTENSION_ID)
    if extension is None:
        raise HTTPException(status_code=404, detail="search is not enabled on this server")
    return extension


@router.get("/api/search")
async def api_search(
    request: Request,
    q: str = Query(min_length=1, max_length=MAX_QUERY_CHARS),
    principal: Principal = Depends(get_principal),
) -> dict:
    """The first content match in each of the caller's most recent conversations — what they
    own and what is shared with them, as ``GET /api/conversations`` lists them: the flat list plus
    the rows of each sidebar section marked ``searchable`` (ADR 0183)."""
    extension = _extension(request)
    listing = await request.app.state.runtime.list_conversations(principal)
    search = ConversationSearch(
        request.app.state.db,
        conversation_limit=extension.conversation_limit,
        result_limit=extension.result_limit,
    )
    hits = await search.search(principal.tenant_key, q, searchable_rows(listing), principal.user_id)
    return {"query": q, "results": [asdict(hit) for hit in hits]}


__all__ = ["MAX_QUERY_CHARS", "router"]
