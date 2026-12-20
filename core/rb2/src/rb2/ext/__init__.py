"""``rb2.ext`` — the one SDK an extension builds against.

An extension distribution imports ``rb2.ext`` (and its submodules), ``rb2.db`` and its own
declared dependencies — nothing else from ``ragbits``. Import-linter holds that line; the modules
behind these names may move, the names here may not.

This module is the authoring core: the :class:`Extension` and its parts, the turn hooks and the
capability types, and the web surface. Narrower needs live in submodules:

- :mod:`rb2.ext.http` — FastAPI dependencies for an extension's routes (``Db``,
  ``ExtensionState``, ``get_principal``, ``launcher_only``, request caps).
- :mod:`rb2.ext.record` — the core tables an extension may read, the event-log helpers and the
  erase report types.
- :mod:`rb2.ext.tools` — declaring, describing and binding tools.
- :mod:`rb2.ext.turn` — what a hook reads off a turn: settings, usage sinks, redaction.
- :mod:`rb2.ext.identity` — principals, accounts, the identity seam and scopes.
- :mod:`rb2.ext.files` — file storage.
- :mod:`rb2.ext.config` — the server's environment configuration.
- :mod:`rb2.ext.channel` — what a channel is built from (runtime-only, no HTTP layer).
- :mod:`rb2.ext.theme` — what a theme is built from: ``Theme`` and its ``Palette`` halves.

``WebSurface`` and ``WEB_CHANNEL_ID`` resolve lazily, so a channel that imports this package does
not drag the web layer in.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from rb2.core.adapter import TurnContext
from rb2.core.assignment import AgentAssignment, AgentRequest
from rb2.core.capability import Capability, CapabilityProvider, ContextBlock, Placement, current_capabilities
from rb2.core.console_permissions import ConsolePermission
from rb2.core.discovery import unique_entry_points
from rb2.core.extension import (
    Console,
    ConversationReads,
    Data,
    Erasure,
    Extension,
    ExtensionSource,
    Lifespan,
    Policy,
    Server,
    ServerContext,
    Turn,
    as_extension,
    inert,
)
from rb2.core.hooks import TurnHooks
from rb2.core.principal import Principal
from rb2.core.tools import ToolSpec

if TYPE_CHECKING:
    from rb2.web.surface import WEB_CHANNEL_ID as WEB_CHANNEL_ID
    from rb2.web.surface import WebSurface as WebSurface

_LAZY = {"WebSurface": "rb2.web.surface", "WEB_CHANNEL_ID": "rb2.web.surface"}


def __getattr__(name: str) -> Any:
    if name in _LAZY:
        return getattr(importlib.import_module(_LAZY[name]), name)
    raise AttributeError(f"module 'rb2.ext' has no attribute {name!r}")


__all__ = [
    "WEB_CHANNEL_ID",
    "AgentAssignment",
    "AgentRequest",
    "Capability",
    "CapabilityProvider",
    "Console",
    "ConsolePermission",
    "ContextBlock",
    "ConversationReads",
    "Data",
    "Erasure",
    "Extension",
    "ExtensionSource",
    "Lifespan",
    "Placement",
    "Policy",
    "Principal",
    "Server",
    "ServerContext",
    "ToolSpec",
    "Turn",
    "TurnContext",
    "TurnHooks",
    "WebSurface",
    "as_extension",
    "current_capabilities",
    "inert",
    "unique_entry_points",
]
