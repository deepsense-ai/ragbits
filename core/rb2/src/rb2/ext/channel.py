"""What a channel is built from. Runtime-only: nothing here reaches the HTTP
layer, so a channel that imports only this module never imports FastAPI's half of ragbits."""

from __future__ import annotations

from rb2.core.artifacts import UploadLimits
from rb2.core.channel import (
    Channel,
    ChannelAction,
    ChannelActionRefused,
    ChannelDescription,
    ChannelEndpoint,
    ChannelFact,
    ChannelFile,
    ChannelKey,
    ChannelLink,
    ChannelLocation,
    LocationPage,
    LocationReads,
)
from rb2.core.events import new_id
from rb2.core.extension import CHANNEL_GROUP
from rb2.core.limits import FixedWindowLimit
from rb2.core.runtime import AgentRuntime, ConversationBusy, RuntimeClosing, TurnHandle

__all__ = [
    "CHANNEL_GROUP",
    "AgentRuntime",
    "Channel",
    "ChannelAction",
    "ChannelActionRefused",
    "ChannelDescription",
    "ChannelEndpoint",
    "ChannelFact",
    "ChannelFile",
    "ChannelKey",
    "ChannelLink",
    "ChannelLocation",
    "ConversationBusy",
    "FixedWindowLimit",
    "LocationPage",
    "LocationReads",
    "RuntimeClosing",
    "TurnHandle",
    "UploadLimits",
    "new_id",
]
