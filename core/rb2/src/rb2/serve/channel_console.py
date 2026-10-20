"""The channels an application added, for the launcher console's Channels page (ADR 0181).

Core's, not a channel's: served on every server, listing every extension with a channel part in
id order — each with the :class:`~rb2.core.channel.ChannelDescription` it gives of itself, or
only its id and parts when it gives none. One launcher-only route, relayed by the launcher under
the operator's ``channels.read``:

    GET  /api/console/channels   ``{"channels": [{id, title, summary, parts, described, facts,
                                 endpoints, files, links, problems}]}``

A channel whose ``describe`` raises is still listed, with the failure (credential-screened) as its
problem: the page is where an operator looks when a channel does not work.
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from rb2.core.channel import ChannelDescription
from rb2.core.extension import Extension
from rb2.core.redaction import redact_value
from rb2.core.runtime import AgentRuntime

from .launcher import launcher_only

logger = logging.getLogger(__name__)

PREFIX = "/api/console/channels"

#: Launcher token scope: reading the channels an application added (``channels.read``).
SCOPE_CHANNELS_READ = "channels-read"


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

    return router
