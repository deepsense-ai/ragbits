"""The owner's routes: list, download, preview. Every non-owner outcome is the 404 a missing id
gets, and every response is a forced download or an immutable image — never anything that would
render inline on the cookie-authenticated origin (the same hardening as ``GET /blobs/{id}``)."""

from __future__ import annotations

from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from rb2.ext import Principal
from rb2.ext.http import extension_state, get_principal

from .service import FilesService
from .store import EXTENSION_ID


def _content_disposition(filename: str) -> str:
    """RFC 6266: an ASCII fallback plus the UTF-8 ``filename*`` form, so a non-ASCII name survives
    every browser and a quote in it cannot break the header."""
    ascii_name = filename.encode("ascii", "replace").decode("ascii").replace('"', "_").replace("\\", "_") or "file"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename, safe='')}"


def files_router() -> APIRouter:
    """One router per extension object; the service is the extension's state, built by its
    lifespan (ADR 0256)."""
    router = APIRouter(tags=["files"])

    def _service(request: Request) -> FilesService:
        service = extension_state(request, EXTENSION_ID, required=False)
        if service is None:
            raise HTTPException(status_code=503, detail="generated files are not available")
        return service

    @router.get("/api/files")
    async def list_generated_files(
        request: Request,
        conversation_id: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
        principal: Principal = Depends(get_principal),
    ) -> dict:
        """The caller's generated files: those of one conversation (oldest first) when
        ``conversation_id`` is given, else their most recent across conversations. Owner-only in
        both shapes — a conversation shared with the caller lists nothing here."""
        service = _service(request)
        if conversation_id is not None:
            files = await service.list_conversation(principal, conversation_id)
        else:
            files = await service.list_mine(principal)
        return {"files": [f.to_payload() for f in files]}

    @router.get("/api/files/{file_id}")
    async def download_generated_file(
        file_id: str, request: Request, principal: Principal = Depends(get_principal)
    ) -> Response:
        """Download a generated file. A missing id and someone else's file are the same 404."""
        stored = await _service(request).download(principal, file_id)
        if stored is None:
            raise HTTPException(status_code=404, detail="file not found")
        file, data = stored
        return Response(
            content=data,
            media_type=file.mime_type,
            headers={
                "Content-Disposition": _content_disposition(file.filename),
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, max-age=3600",
            },
        )

    @router.get("/api/files/{file_id}/pages/{page_number}")
    async def generated_file_page(
        file_id: str, page_number: int, request: Request, principal: Principal = Depends(get_principal)
    ) -> Response:
        """One rendered page as a PNG. A stored page never changes — a revision is a new file with
        a new id — so the browser may cache it for good."""
        image = await _service(request).page(principal, file_id, page_number)
        if image is None:
            raise HTTPException(status_code=404, detail="page not found")
        return Response(
            content=image,
            media_type="image/png",
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, max-age=31536000, immutable",
            },
        )

    return router


__all__ = ["files_router"]
