"""The ``/api/settings`` routes: read and replace the calling user's answers.

Identity comes from the ``Principal`` dependency and **never** from the payload — the row is keyed
by who is asking, so there is nothing a client could send to reach another user's settings.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from rb2.ext import Principal
from rb2.ext.http import Db, get_principal, runtime

from . import EXTENSION_ID
from .schema import SettingsValidationError, coerce_values, salvage_values
from .store import SettingsStore

router = APIRouter()


class SettingsRequest(BaseModel):
    """The whole form, as the panel submits it."""

    model_config = ConfigDict(extra="forbid")

    values: dict[str, Any]


def _identified(principal: Principal) -> str:
    """The user id this row is keyed by, refused when there isn't one.

    ``Principal.user_id`` is typed ``str`` but is not guaranteed non-empty: an embed token is minted
    from whatever ``user_id`` the host sends (``EmbedTokenRequest`` sets no minimum length), so a
    host embedding the widget for anonymous visitors can mint ``user_id=""`` for all of them. These
    rows are *private user content* — a nickname, preferences — and keying them on ``""`` would put
    every such visitor in one tenant into a single shared row, where each reads the last one's
    answers.

    Storing them per-tenant-only is not a sane fallback either, so the honest answer is to refuse:
    a per-user resource needs a user.
    """
    if not principal.user_id:
        raise HTTPException(status_code=401, detail="settings need an identified user")
    return principal.user_id


def _declared_form(request: Request) -> dict[str, Any] | None:
    """The form this app declared, read off the extension the app resolved at build time.

    The resolved extension is the single source of truth — the same object whose ``configure`` hook
    read the application's ``settings(form=...)`` (or deprecated ``register()``) — so the write path
    validates against exactly the form the panel was rendered from.
    """
    extension = runtime(request).extensions.get(EXTENSION_ID)
    hooks = extension.turn.hooks if extension is not None else None
    return getattr(hooks, "form", None)


@router.get("/api/settings")
async def api_get_settings(request: Request, db: Db, principal: Principal = Depends(get_principal)) -> dict:
    """This user's stored answers. ``{}`` when they have saved none — never a 404: "no answers yet"
    is a normal state the panel renders as the form's defaults.

    Salvaged against the declared form on the way out, exactly as the turn path does
    (``_SettingsHooks.before_turn``) — the two readers of this row must not disagree about what it
    contains. That also makes a row the *current* rules would refuse recoverable rather than
    terminal: a value stored under looser validation would otherwise be re-served on every GET, and
    one that cannot be rendered as JSON (a ``NaN``, before ``_coerce`` refused those) took the panel
    down with it, leaving the user no way in to correct it. Dropping it here hands them back a form
    they can save over.
    """
    values = await SettingsStore(db).aload(principal.tenant_key, _identified(principal))
    return {"values": salvage_values(_declared_form(request), values)}


@router.put("/api/settings")
async def api_put_settings(
    body: SettingsRequest, request: Request, db: Db, principal: Principal = Depends(get_principal)
) -> dict:
    """Replace this user's answers.

    Refused with 422 unless every field is one the declared form accepts, in the type it declares:
    the payload is client-supplied and ends up in a served agent's prompt, so this is a trust
    boundary rather than a formality. An app that declared no form accepts nothing.
    """
    user_id = _identified(principal)
    form = _declared_form(request)
    if form is None:
        raise HTTPException(status_code=404, detail="this server declares no settings form")
    try:
        values = coerce_values(form, body.values)
    except SettingsValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    await SettingsStore(db).asave(principal.tenant_key, user_id, values)
    return {"values": values}


@router.patch("/api/settings")
async def api_patch_settings(
    body: SettingsRequest, request: Request, db: Db, principal: Principal = Depends(get_principal)
) -> dict:
    """Atomically update supplied fields, preserving settings owned by other UI surfaces."""
    user_id = _identified(principal)
    form = _declared_form(request)
    if form is None:
        raise HTTPException(status_code=404, detail="this server declares no settings form")
    try:
        values = coerce_values(form, body.values)
    except SettingsValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await SettingsStore(db).apatch(principal.tenant_key, user_id, values)
    return {"values": values}
