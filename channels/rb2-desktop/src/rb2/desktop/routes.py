"""The desktop app's two routes (ADR 0263). Built per mount, so each server holds its own turn window."""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from rb2.ext import Principal
from rb2.ext.config import turns_per_hour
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

if TYPE_CHECKING:
    from rb2.ext.channel import AgentRuntime

    from . import DesktopChannel


def build_router(channel: DesktopChannel, runtime: AgentRuntime) -> APIRouter:
    router = APIRouter()
    turn_cap = FixedWindowLimit(turns_per_hour)

    @router.get("/api/desktop/config")
    async def desktop_config(principal: Principal = Depends(get_principal)) -> dict:
        """What the desktop app boots on. Behind the identity seam like everything the app calls, so
        a misconfigured token shows at start rather than at the first message."""
        return await channel.boot_config(runtime)

    @router.post("/api/desktop/agui")
    async def desktop_agui(request: Request, principal: Principal = Depends(get_principal)) -> StreamingResponse:
        """``POST /agui`` with the turn stamped ``desktop`` — same caps, same stream."""
        enforce_cap(turn_cap, principal_key(principal), detail="too many turns started recently; try again later")
        payload = await read_run_input(request)
        if channel.agent:
            forwarded = dict(payload.forwarded_props or {}) if isinstance(payload.forwarded_props, dict) else {}
            forwarded.setdefault("agent", channel.agent)
            payload = payload.model_copy(update={"forwarded_props": forwarded})
        return ClosingStreamingResponse(
            relay_turn(runtime, payload, principal, channel=EXTENSION_ID), media_type="text/event-stream"
        )

    return router
