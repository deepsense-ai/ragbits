"""The desktop app's routes (ADR 0263) and its download (ADR 0275). Built per mount, so each server
holds its own turn window and its own built downloads."""

from __future__ import annotations

import asyncio
import re
from contextlib import aclosing, suppress
from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from rb2.ext import Principal
from rb2.ext.config import base_url, turns_per_hour
from rb2.ext.http import (
    ClosingStreamingResponse,
    FixedWindowLimit,
    enforce_cap,
    get_principal,
    principal_key,
    read_run_input,
    relay_turn,
)

from . import EXTENSION_ID
from .download import Downloads
from .install import install_script
from .local_tools import close_session, create_session, get_session

if TYPE_CHECKING:
    from rb2.ext.channel import AgentRuntime

    from . import DesktopChannel


class ToolResult(BaseModel):
    result: dict = Field(default_factory=dict)


def build_router(channel: DesktopChannel, runtime: AgentRuntime) -> APIRouter:
    router = APIRouter()
    turn_cap = FixedWindowLimit(turns_per_hour)
    downloads = Downloads(channel)

    @router.get("/api/desktop/config")
    async def desktop_config(principal: Principal = Depends(get_principal)) -> dict:
        """What the desktop app boots on. Behind the identity seam like everything the app calls, so
        a misconfigured token shows at start rather than at the first message. ``account`` names the
        caller (their email, when the account has one) for the app's settings, and only here: the
        installer bundles :meth:`DesktopChannel.boot_config`, which stays free of personal data."""
        return {**await channel.boot_config(runtime), "account": principal.email}

    @router.post("/api/desktop/agui")
    async def desktop_agui(request: Request, principal: Principal = Depends(get_principal)) -> StreamingResponse:
        """``POST /agui`` with the turn stamped ``desktop`` — same caps, same stream."""
        enforce_cap(turn_cap, principal_key(principal), detail="too many turns started recently; try again later")
        payload = await read_run_input(request)
        forwarded = dict(payload.forwarded_props or {}) if isinstance(payload.forwarded_props, dict) else {}
        capabilities = forwarded.pop("desktop_capabilities", [])
        forwarded.pop("desktop_session", None)
        if not isinstance(capabilities, list) or not all(isinstance(c, str) for c in capabilities):
            raise HTTPException(400, "Invalid desktop capabilities")
        try:
            session_id = create_session((principal.tenant_key, principal.user_id), capabilities)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        forwarded["desktop_session"] = session_id
        if channel.agent:
            forwarded.setdefault("agent", channel.agent)
        payload = payload.model_copy(update={"forwarded_props": forwarded})

        async def stream():
            import json

            try:
                # Sent only to this client, outside the recorded conversation's event stream.
                yield (
                    "data: "
                    + json.dumps({"type": "CUSTOM", "name": "ragbits.desktop_session", "value": {"id": session_id}})
                    + "\n\n"
                )
                session = get_session(session_id, (principal.tenant_key, principal.user_id))
                if session is None:
                    return
                stopped = asyncio.create_task(session.cancelled.wait())
                pull = None
                try:
                    async with aclosing(relay_turn(runtime, payload, principal, channel=EXTENSION_ID)) as relay:
                        try:
                            while True:
                                pull = asyncio.create_task(anext(relay))
                                done, _ = await asyncio.wait({pull, stopped}, return_when=asyncio.FIRST_COMPLETED)
                                if stopped in done:
                                    break
                                try:
                                    yield pull.result()
                                except StopAsyncIteration:
                                    break
                        finally:
                            if pull is not None and not pull.done():
                                pull.cancel()
                                with suppress(asyncio.CancelledError):
                                    await pull
                finally:
                    stopped.cancel()
            finally:
                close_session(session_id)

        return ClosingStreamingResponse(stream(), media_type="text/event-stream")

    @router.get("/api/desktop/sessions/{session_id}/request")
    async def next_request(session_id: str, principal: Principal = Depends(get_principal)) -> dict:
        session = get_session(session_id, (principal.tenant_key, principal.user_id))
        if session is None:
            raise HTTPException(404, "No attached desktop session")
        try:
            return await asyncio.wait_for(session.queue.get(), 10)
        except asyncio.TimeoutError:
            return {}

    @router.post("/api/desktop/sessions/{session_id}/results/{request_id}")
    async def tool_result(
        session_id: str, request_id: str, request: Request, principal: Principal = Depends(get_principal)
    ) -> dict:
        session = get_session(session_id, (principal.tenant_key, principal.user_id))
        if session is None:
            raise HTTPException(404, "No attached desktop session")
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 12 * 1024 * 1024:
                raise HTTPException(413, "Desktop result too large")
        try:
            result = ToolResult.model_validate_json(body).result
        except ValueError as exc:
            raise HTTPException(400, "Invalid desktop result") from exc
        future = session.pending.get(request_id)
        if future is None or future.done():
            raise HTTPException(404, "No pending desktop request")
        future.set_result(result)
        return {"ok": True}

    @router.post("/api/desktop/sessions/{session_id}/cancel")
    async def cancel_session(session_id: str, principal: Principal = Depends(get_principal)) -> dict:
        session = get_session(session_id, (principal.tenant_key, principal.user_id))
        if session is None:
            raise HTTPException(404, "No attached desktop session")
        session.close()
        return {"ok": True}

    @router.get("/api/desktop/blobs/{blob_id}")
    async def desktop_blob(blob_id: str, principal: Principal = Depends(get_principal)) -> Response:
        # Same ownership/share decision as /blobs, inside the desktop OAuth token's /api resource.
        if re.fullmatch(r"[0-9a-f]{64}", blob_id) is None:
            raise HTTPException(404, "Unknown artifact")
        found = await runtime.read_blob(principal, blob_id)
        if found is None:
            raise HTTPException(404, "Unknown artifact")
        data, media_type = found
        return Response(
            data,
            media_type=media_type,
            headers={"Content-Disposition": "attachment", "X-Content-Type-Options": "nosniff"},
        )

    @router.get("/api/desktop/install/{platform}.sh", response_class=PlainTextResponse)
    async def desktop_install_script(platform: str) -> PlainTextResponse:
        if platform not in {"linux", "macos"} or platform not in channel.downloads:
            raise HTTPException(status_code=404, detail="no desktop installer for this platform")
        url = f"{base_url().rstrip('/')}/api/desktop/download/{platform}"
        return PlainTextResponse(install_script(platform, url), headers={"Cache-Control": "no-store"})

    # Registered after the ``.sh`` route so ``linux.sh`` resolves to the script, not here. The web
    # account row links here whenever ``features.desktop.installers`` lists the platform (ADR 0281).
    @router.get("/api/desktop/install/{platform}")
    async def desktop_installer(platform: str) -> FileResponse:
        if platform != "linux" or platform not in channel.downloads:
            raise HTTPException(status_code=404, detail="no desktop installer for this platform")
        path = await downloads.installer_for(platform, base_url().rstrip("/"))
        return FileResponse(path, media_type="application/octet-stream", filename=f"ragbits-desktop-{platform}.run")

    @router.get("/api/desktop/download/{platform}")
    async def desktop_download(platform: str) -> FileResponse:
        """The app for ``platform``, zipped with settings that name this server. Public: the zip
        carries the binary and what ``/api/desktop/config`` says — never a credential — and the person
        downloading it signs in from the app."""
        if platform not in channel.downloads:
            raise HTTPException(status_code=404, detail=f"no desktop app download for {platform!r}")
        path = await downloads.zip_for(platform, base_url().rstrip("/"))
        return FileResponse(path, media_type="application/zip", filename=f"ragbits-desktop-{platform}.zip")

    return router
