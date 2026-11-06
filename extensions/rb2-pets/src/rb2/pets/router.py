"""Own-collection APIs and separately signed launcher administration."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from rb2.core.identity import DirectoryUser, user_directory
from rb2.core.principal import Principal
from rb2.serve.identity import get_principal
from rb2.serve.launcher import launcher_only
from rb2.ext.identity import DirectoryUser, user_directory

from .catalog import PETS, Achievement, Pet
from .store import PetStore

LegacyVisibility = Callable[[Database, Principal], Awaitable[bool]]


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    selected: str = Field(min_length=1, max_length=64)
    enabled: bool


class Access(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    user_id: str = Field(min_length=1, max_length=320)
    pet_id: str = Field(min_length=1, max_length=64)
    access: Literal["grant", "revoke", "automatic"]
    invoked_by: str = Field(min_length=1, max_length=320)


def private(payload: dict) -> JSONResponse:
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


def person(principal: Principal = Depends(get_principal)) -> Principal:
    if not principal.user_id or principal.is_service_account:
        # 403, not 401: the credentials are valid (an anonymous embed, a service account), there is
        # just no person behind them. A 401 reads as an expired session to the chat, which then
        # blocks the conversation behind a refresh that cannot help.
        raise HTTPException(403, "Pets need an identified person")
    return principal


async def target(request: Request, user_id: str) -> DirectoryUser:
    directory = user_directory(request.app)
    user = (await directory.get_users_by_ids([user_id])).get(user_id) if directory else None
    if user is None and directory and "@" in user_id:
        user = await directory.get_user_by_email(user_id)
    if user is None or not user.tenant_key:
        raise HTTPException(404, "No person with a known tenant")
    return user


def router(
    legacy_visibility: LegacyVisibility | None = None,
    achievements: Mapping[str, Achievement] | None = None,
    pets: Sequence[Pet] = PETS,
) -> APIRouter:
    routes = APIRouter()
    hints = {pet_id: achievement.hint for pet_id, achievement in (achievements or {}).items()}

    def hinted(payload: dict) -> dict:
        """Each pet with how this application lets a person earn it (``None``: turns or an admin)."""
        return {**payload, "pets": [{**pet, "unlock_hint": hints.get(pet["id"])} for pet in payload["pets"]]}

    @routes.get("/api/pets")
    async def collection(request: Request, principal: Principal = Depends(person)) -> JSONResponse:
        store = PetStore(request.app.state.db, pets)
        if legacy_visibility:
            enabled = await legacy_visibility(request.app.state.db, principal)
            await store.initialize_visibility(principal.tenant_key, principal.user_id, enabled)
        return private(hinted(await store.read(principal.tenant_key, principal.user_id)))

    @routes.put("/api/pets")
    async def select(body: Selection, request: Request, principal: Principal = Depends(person)) -> JSONResponse:
        try:
            return private(
                hinted(
                    await PetStore(request.app.state.db, pets).select(
                        principal.tenant_key, principal.user_id, body.selected, body.enabled
                    )
                )
            )
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @routes.get("/api/console/pets", dependencies=[Depends(launcher_only("pets-read"))])
    async def catalog() -> JSONResponse:
        return private(hinted({"pets": [pet.wire() for pet in pets]}))

    @routes.get("/api/console/pets/users/{user_id}", dependencies=[Depends(launcher_only("pets-read"))])
    async def user_collection(user_id: str, request: Request) -> JSONResponse:
        user = await target(request, user_id)
        return private(hinted(await PetStore(request.app.state.db, pets).read(user.tenant_key, user.user_id)))

    @routes.post("/api/console/pets/access", dependencies=[Depends(launcher_only("pets-manage"))])
    async def access(body: Access, request: Request) -> JSONResponse:
        user = await target(request, body.user_id)
        try:
            return private(
                await PetStore(request.app.state.db, pets).access(
                    user.tenant_key, user.user_id, body.pet_id, body.access, body.invoked_by
                )
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    return routes
