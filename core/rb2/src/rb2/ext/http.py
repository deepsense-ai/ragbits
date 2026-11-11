"""FastAPI dependencies for an extension's routes (ADR 0255, ADR 0256).

    from rb2.ext.http import Db, ExtensionState, get_principal

    @router.get("/pets")
    async def list_pets(db: Db, pets: PetsService = ExtensionState(EXTENSION_ID),
                        principal: Principal = Depends(get_principal)) -> list[dict]: ...

``ExtensionState(id)`` is what that extension's lifespan yielded; ``Db`` is the server's one
embedded database. Neither reads ``app.state`` by name in extension code any more.

A channel that speaks AG-UI over a route of its own — so its turns are stamped with its id rather
than ``web`` — reads the body with ``read_run_input`` and answers with
``ClosingStreamingResponse(relay_turn(runtime, payload, principal, channel=<id>))``: the relay
``POST /agui`` uses, with its heartbeat, cancel-on-disconnect and typed refusals (ADR 0263).
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request
from rb2.db import Database

from rb2.core.limits import FixedWindowLimit
from rb2.serve.agui import ClosingStreamingResponse, read_run_input, relay_turn
from rb2.serve.identity import LauncherIdentityProvider, get_principal
from rb2.serve.launcher import SCOPE_ADMIN, launcher_only, require_launcher
from rb2.serve.limits import enforce_cap, principal_key


def database(request: Request) -> Database:
    """The server's one embedded database, read off a request."""
    db = getattr(request.app.state, "db", None)
    if db is None:
        raise HTTPException(status_code=503, detail="the server's database is not open")
    return db


def runtime(request: Request) -> Any:
    """The server's :class:`~rb2.core.runtime.AgentRuntime`, read off a request."""
    found = getattr(request.app.state, "runtime", None)
    if found is None:
        raise HTTPException(status_code=503, detail="the server's runtime is not running")
    return found


#: The server's one embedded :class:`rb2.db.Database`, as a route parameter type.
Db = Annotated[Database, Depends(database)]


def extension_state(request: Request, extension_id: str, *, required: bool = True) -> Any:
    """What ``extension_id``'s lifespan yielded, read off a request. While it has none (the server
    is starting or stopping, the extension is not installed or yields nothing): 503, or ``None``
    when ``required`` is false."""
    states = getattr(request.app.state, "extension_states", None) or {}
    if extension_id in states:
        return states[extension_id]
    if not required:
        return None
    raise HTTPException(status_code=503, detail=f"{extension_id} is not running")


def ExtensionState(extension_id: str) -> Any:  # noqa: N802 — reads as a dependency marker, like Depends
    """A route parameter default: the state ``extension_id``'s lifespan yielded."""

    def dependency(request: Request) -> Any:
        return extension_state(request, extension_id)

    return Depends(dependency)


__all__ = [
    "SCOPE_ADMIN",
    "ClosingStreamingResponse",
    "Db",
    "ExtensionState",
    "FixedWindowLimit",
    "LauncherIdentityProvider",
    "database",
    "enforce_cap",
    "extension_state",
    "get_principal",
    "launcher_only",
    "principal_key",
    "read_run_input",
    "relay_turn",
    "require_launcher",
    "runtime",
]
