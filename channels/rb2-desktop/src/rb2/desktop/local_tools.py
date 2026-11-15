"""Bounded requests to a desktop device, scoped to the authenticated person and one turn."""

from __future__ import annotations

import asyncio
import secrets
import time
from dataclasses import dataclass, field

from rb2 import current_context


@dataclass
class Session:
    owner: tuple[str, str | None]
    capabilities: frozenset[str]
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=8))
    pending: dict[str, asyncio.Future] = field(default_factory=dict)
    created_at: float = field(default_factory=time.monotonic)
    closed: bool = False
    cancelled: asyncio.Event = field(default_factory=asyncio.Event)

    async def request(self, name: str, arguments: dict) -> dict:
        if self.closed or name not in self.capabilities:
            raise RuntimeError(f"Desktop tool {name!r} is not enabled on this device")
        if len(self.pending) >= 8:
            raise RuntimeError("Too many pending desktop requests")
        request_id = secrets.token_urlsafe(24)
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            self.queue.put_nowait({"id": request_id, "name": name, "arguments": arguments})
            try:
                return await asyncio.wait_for(future, 180)
            except asyncio.TimeoutError as exc:
                raise RuntimeError("The desktop action was not completed in time") from exc
        finally:
            self.pending.pop(request_id, None)

    def close(self) -> None:
        self.closed = True
        self.cancelled.set()
        for future in self.pending.values():
            if not future.done():
                future.cancel()


_sessions: dict[str, Session] = {}


def create_session(owner: tuple[str, str | None], capabilities: list[str]) -> str:
    if not set(capabilities) <= {"screenshot", "run_command"}:
        raise ValueError("Unknown desktop capability")
    for existing_id, session in list(_sessions.items()):
        if session.closed or time.monotonic() - session.created_at > 3600:
            close_session(existing_id)
    if sum(s.owner == owner for s in _sessions.values()) >= 8:
        raise ValueError("Too many desktop sessions")
    session_id = secrets.token_urlsafe(32)
    _sessions[session_id] = Session(owner, frozenset(capabilities))
    return session_id


def get_session(session_id: str, owner: tuple[str, str | None]) -> Session | None:
    session = _sessions.get(session_id)
    return session if session and session.owner == owner and not session.closed else None


def close_session(session_id: str) -> None:
    session = _sessions.pop(session_id, None)
    if session:
        session.close()


async def request_local_tool(name: str, arguments: dict) -> dict:
    """Request execution on this turn's attached desktop; never run anything on the server."""
    context = current_context()
    if context is None or context.channel_id != "desktop":
        raise RuntimeError("This tool needs an attached desktop app")
    session = get_session(context.forwarded_props.get("desktop_session"), (context.tenant_id, context.user_id))
    if session is None:
        raise RuntimeError("No attached desktop device for this turn")
    result = await session.request(name, arguments)
    if result.get("error"):
        raise RuntimeError(result["error"])
    return result
