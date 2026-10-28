"""The channels an application added, for the launcher console's Channels page (ADR 0181).

Core's, not a channel's: served on every server, listing every extension with a channel part in
id order — each with the :class:`~rb2.core.channel.ChannelDescription` it gives of itself, or
only its id and parts when it gives none. One launcher-only route, relayed by the launcher under
the operator's ``channels.read``:

    GET  /api/console/channels   ``{"channels": [{id, title, summary, parts, described, facts,
                                 endpoints, files, links, problems, places, actions, options}]}``
    POST /api/console/channels/{id}/actions   ``{name, by, place?, arguments?}`` → ``{"result": …}``

The action route (ADR 0198) is relayed under ``channels.manage`` with the operator's subject stamped
by the launcher; a channel that does not administer anything is a 404, an action it refuses is a 422
carrying its sentence.

Three place reads (ADR 0209), each its own launcher scope so no other console permission opens it:

    GET  /api/console/channels/{id}/places/{place}/conversations   ``channels-conversations``
    GET  /api/console/channels/{id}/places/{place}/memory          ``channels-memory-read``
    POST /api/console/channels/{id}/places/{place}/memory/forget   ``channels-memory-manage``
         ``{memory_id, by}``

The channel answers for the place's own tenant and account, read from its records — the route takes
neither.

A channel whose ``describe`` raises is still listed, with the failure (credential-screened) as its
problem: the page is where an operator looks when a channel does not work.
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from rb2.core.channel import ChannelAction, ChannelActionRefused, ChannelDescription, PlacePage, PlaceReads
from rb2.core.extension import Extension
from rb2.core.redaction import redact_value
from rb2.core.runtime import AgentRuntime

from .launcher import launcher_only

logger = logging.getLogger(__name__)

PREFIX = "/api/console/channels"

#: Launcher token scope: reading the channels an application added (``channels.read``).
SCOPE_CHANNELS_READ = "channels-read"
#: Launcher token scope: changing a channel's administration (``channels.manage``, ADR 0198).
SCOPE_CHANNELS_MANAGE = "channels-manage"
#: Launcher token scopes of the place reads (ADR 0209): a place's conversation index, its memory, and
#: forgetting one memory entry — three console permissions, three credentials.
SCOPE_CHANNELS_CONVERSATIONS = "channels-conversations"
SCOPE_CHANNELS_MEMORY_READ = "channels-memory-read"
SCOPE_CHANNELS_MEMORY_MANAGE = "channels-memory-manage"
#: The most rows one place read answers.
PLACE_PAGE_MAX = 100


class ChannelActionBody(BaseModel):
    """One operator action, as the launcher relays it — ``by`` is the launcher's stamp."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    by: str = Field(min_length=1, max_length=320)
    place: str | None = Field(default=None, max_length=64)
    arguments: dict[str, Any] = Field(default_factory=dict)


class ForgetMemoryBody(BaseModel):
    """Forget one memory entry of a place, as the launcher relays it — ``by`` is its stamp."""

    model_config = ConfigDict(extra="forbid")

    memory_id: str = Field(min_length=1, max_length=64)
    by: str = Field(min_length=1, max_length=320)


async def describe_channel(runtime: AgentRuntime, extension: Extension) -> dict[str, Any]:
    """One channel as the console lists it."""
    channel = extension.channel
    assert channel is not None
    parts = [name for name, part in (("routes", channel.mount), ("task", channel.start)) if part is not None]
    listed: dict[str, Any] = {"id": extension.id, "parts": parts, "described": channel.describe is not None}
    description = ChannelDescription(title=extension.id)
    if channel.describe is not None:
        try:
            description = await channel.describe(runtime)
        except Exception as exc:
            logger.warning("Describing channel %s failed", extension.id, exc_info=exc)
            message, _ = redact_value(str(exc))
            description = ChannelDescription(
                title=extension.id, problems=(f"Describing the channel failed: {type(exc).__name__}: {message}",)
            )
    return listed | asdict(description)


def channel_console_router() -> APIRouter:
    """The console's channel list, launcher-only."""
    router = APIRouter(prefix=PREFIX, tags=["console"])

    @router.get("", dependencies=[Depends(launcher_only(SCOPE_CHANNELS_READ))])
    async def list_channels(request: Request) -> JSONResponse:
        runtime: AgentRuntime = request.app.state.runtime
        channels = [ext for _, ext in sorted(runtime.extensions.items()) if ext.channel is not None]
        listed = [await describe_channel(runtime, ext) for ext in channels]
        return JSONResponse({"channels": listed}, headers={"Cache-Control": "no-store"})

    @router.post("/{channel_id}/actions", dependencies=[Depends(launcher_only(SCOPE_CHANNELS_MANAGE))])
    async def channel_action(channel_id: str, body: ChannelActionBody, request: Request) -> JSONResponse:
        runtime: AgentRuntime = request.app.state.runtime
        extension = runtime.extensions.get(channel_id)
        channel = extension.channel if extension is not None else None
        if channel is None or channel.administer is None:
            raise HTTPException(status_code=404, detail=f"channel {channel_id!r} administers nothing")
        action = ChannelAction(name=body.name, by=body.by, place=body.place, arguments=body.arguments)
        try:
            result = await channel.administer(runtime, action)
        except ChannelActionRefused as refused:
            raise HTTPException(status_code=422, detail=str(refused)) from refused
        logger.info("Channel %s: %s by %s (place=%s)", channel_id, body.name, body.by, body.place)
        return JSONResponse({"result": dict(result)}, headers={"Cache-Control": "no-store"})

    def place_reads(request: Request, channel_id: str) -> tuple[AgentRuntime, PlaceReads]:
        runtime: AgentRuntime = request.app.state.runtime
        extension = runtime.extensions.get(channel_id)
        channel = extension.channel if extension is not None else None
        reads = channel.place_reads if channel is not None else None
        if reads is None:
            raise HTTPException(status_code=404, detail=f"channel {channel_id!r} has no places to read")
        return runtime, reads

    async def answered(call: Any) -> JSONResponse:
        try:
            result = await call
        except ChannelActionRefused as refused:
            raise HTTPException(status_code=422, detail=str(refused)) from refused
        return JSONResponse(dict(result), headers={"Cache-Control": "no-store"})

    @router.get(
        "/{channel_id}/places/{place}/conversations",
        dependencies=[Depends(launcher_only(SCOPE_CHANNELS_CONVERSATIONS))],
    )
    async def place_conversations(
        request: Request,
        channel_id: str,
        place: str,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=25, ge=1, le=PLACE_PAGE_MAX),
    ) -> JSONResponse:
        """The place's own conversations, newest first — the index, never a transcript."""
        runtime, reads = place_reads(request, channel_id)
        if reads.conversations is None:
            raise HTTPException(status_code=404, detail="this channel lists no place conversations")
        return await answered(reads.conversations(runtime, place, PlacePage(offset=offset, limit=limit)))

    @router.get(
        "/{channel_id}/places/{place}/memory", dependencies=[Depends(launcher_only(SCOPE_CHANNELS_MEMORY_READ))]
    )
    async def place_memory(
        request: Request,
        channel_id: str,
        place: str,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=25, ge=1, le=PLACE_PAGE_MAX),
        search: str = Query(default="", max_length=200),
    ) -> JSONResponse:
        """What the place remembers — the place's own corpus, never a person's."""
        runtime, reads = place_reads(request, channel_id)
        if reads.memory is None:
            raise HTTPException(status_code=404, detail="this channel shows no place memory")
        return await answered(reads.memory(runtime, place, PlacePage(offset=offset, limit=limit, search=search)))

    @router.post(
        "/{channel_id}/places/{place}/memory/forget",
        dependencies=[Depends(launcher_only(SCOPE_CHANNELS_MEMORY_MANAGE))],
    )
    async def forget_place_memory(
        request: Request, channel_id: str, place: str, body: ForgetMemoryBody
    ) -> JSONResponse:
        """Forget one entry of the place's memory, stamped with the operator."""
        runtime, reads = place_reads(request, channel_id)
        if reads.forget_memory is None:
            raise HTTPException(status_code=404, detail="this channel forgets no place memory")
        response = await answered(reads.forget_memory(runtime, place, body.memory_id, body.by))
        logger.info("Channel %s: memory %s of place %s forgotten by %s", channel_id, body.memory_id, place, body.by)
        return response

    return router
