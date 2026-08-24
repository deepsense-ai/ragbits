"""The channel seam: the surface a user talks to an agent through (@nb/adr/0039).

A channel is an **extension part**, not a parallel seam: an :class:`~rb2.core.extension.Extension`
contributes at most one :class:`Channel`, identified by the extension's own id. The web channel
(``rb2.web`` — the chat SPA, ``/agui`` and ``/api/config``) is the first instance and ships
in-wheel; a Slack-style surface would be a second one, installed like any other extension.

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

    ``mount(runtime, app)`` registers routes on the HTTP app — the web SPA and ``/agui``, or an
    inbound webhook surface. ``start(runtime)`` is a long-lived task entered for the server's
    lifetime — a socket-mode style outbound connection with no public URL; it is awaited in the
    app lifespan and cancelled on shutdown. ``app_dir`` names the host SPA source this channel
    serves, which ``ragbits-ui build`` composes extension UIs into (@nb/adr/0039 — declared by the
    enabled channel, not hardcoded).

    ``FastAPI`` is a type-only name here: core defines the seam and never calls ``mount`` —
    ``rb2.serve`` does (@nb/adr/0040).
    """

    mount: Callable[[AgentRuntime, FastAPI], Any] | None = None
    start: Callable[[AgentRuntime], Awaitable[None]] | None = None
    app_dir: Path | None = None
