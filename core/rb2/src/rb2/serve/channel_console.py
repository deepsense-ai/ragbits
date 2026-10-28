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

A channel whose ``describe`` raises is still listed, with the failure (credential-screened) as its
problem: the page is where an operator looks when a channel does not work.
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from rb2.core.channel import ChannelAction, ChannelActionRefused, ChannelDescription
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


class ChannelActionBody(BaseModel):
    """One operator action, as the launcher relays it — ``by`` is the launcher's stamp."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    by: str = Field(min_length=1, max_length=320)
    place: str | None = Field(default=None, max_length=64)
    arguments: dict[str, Any] = Field(default_factory=dict)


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

    return router
