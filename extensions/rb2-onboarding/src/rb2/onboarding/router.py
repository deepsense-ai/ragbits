"""``/api/onboarding/*`` — what the widget's tour and *What's new* read (ADR 0149).

A feature the application did not declare answers 404, so an installed-but-undeclared extension
serves nothing.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from rb2.core.principal import Principal
from rb2.serve.identity import get_principal

from .release_notes import latest_release_note
from .store import MilestoneStore

#: Every answer is re-read: a deployment publishes a note by adding a file, not by restarting.
_NO_STORE = {"Cache-Control": "no-store"}


@dataclass(frozen=True)
class Declared:
    """What the application turned on — ``None`` until it declared anything."""

    tour: bool = False
    release_notes: Path | None = None


def _identified(principal: Principal) -> str:
    """The user id a milestone is keyed by. An embed token can carry ``user_id=""`` for every
    anonymous visitor; keying on that would share one milestone between all of them."""
    if not principal.user_id:
        raise HTTPException(status_code=401, detail="the tour milestone needs an identified user")
    return principal.user_id


def build_router(declared: Callable[[], Declared | None]) -> APIRouter:
    router = APIRouter(prefix="/api/onboarding", tags=["onboarding"])

    def _require_tour() -> None:
        if not ((state := declared()) and state.tour):
            raise HTTPException(status_code=404, detail="the tour is not enabled")

    # A plain `def`: FastAPI runs it on a worker thread, so reading the file never blocks the loop.
    # No sign-in needed — release notes are the deployment's, not a person's.
    @router.get("/release-notes/latest", response_model=None)
    def latest_release_notes() -> Response:
        state = declared()
        if state is None or state.release_notes is None:
            raise HTTPException(status_code=404, detail="release notes are not enabled")
        note = latest_release_note(state.release_notes)
        if note is None:
            return Response(status_code=204, headers=_NO_STORE)
        return JSONResponse(note.to_payload(), headers=_NO_STORE)

    @router.get("/tour", dependencies=[Depends(_require_tour)])
    async def tour(request: Request, principal: Principal = Depends(get_principal)) -> dict[str, bool]:
        user_id = _identified(principal)
        return {"completed": await MilestoneStore(request.app.state.db).tour_completed(principal.tenant_key, user_id)}

    @router.post("/tour/completed", status_code=204, response_class=Response, dependencies=[Depends(_require_tour)])
    async def complete_tour(request: Request, principal: Principal = Depends(get_principal)) -> Response:
        user_id = _identified(principal)
        await MilestoneStore(request.app.state.db).complete_tour(principal.tenant_key, user_id)
        return Response(status_code=204)

    return router
