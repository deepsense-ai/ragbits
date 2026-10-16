"""The channel seam: the surface a user talks to an agent through (ADR 0034).

A channel is an **extension part**, not a parallel seam: an :class:`~rb2.core.extension.Extension`
contributes at most one :class:`Channel`, identified by the extension's own id. The web channel
(``rb2.web`` — the chat SPA and ``/api/config``) is the first instance and ships
in-wheel; a Slack-style surface would be a second one. None is on by default: an application names
the channels it serves with ``RagbitsApp.add_channel`` and reads one back with ``RagbitsApp.channel(id)``
(ADR 0168). ``POST /agui`` is no channel's — ``rb2.serve`` serves it on every server.

A channel never touches ``app.state``, never imports ``build_fastapi_app`` and never reaches a
route: the :class:`~rb2.core.runtime.AgentRuntime` it is handed is its entire import surface.
Both callables take the runtime as a **parameter**, so a channel is constructible and testable
with a runtime and no ASGI app at all.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fastapi import FastAPI

    from .runtime import AgentRuntime


@dataclass
class Channel:
    """What one extension contributes as a surface. Either capability, or both.

    ``mount(runtime, app)`` registers routes on the HTTP app — the web SPA and ``/api/config``, or an
    inbound webhook surface. ``start(runtime)`` is a long-lived task entered for the server's
    lifetime — a socket-mode style outbound connection with no public URL; it is awaited in the
    app lifespan and cancelled on shutdown. ``app_dir`` names the host SPA source this channel
    serves, which ``ragbits-ui build`` composes extension UIs into (ADR 0034 — declared by the
    enabled channel, not hardcoded).

    ``FastAPI`` is a type-only name here: core defines the seam and never calls ``mount`` —
    ``rb2.serve`` does (ADR 0037).
    """

    mount: Callable[[AgentRuntime, FastAPI], Any] | None = None
    start: Callable[[AgentRuntime], Awaitable[None]] | None = None
    app_dir: Path | None = None
