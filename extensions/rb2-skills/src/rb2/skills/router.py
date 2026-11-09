"""The ``/api/skills`` routes: list what the caller can invoke, and manage the caller's own bundles.

Identity comes from the ``Principal`` dependency and **never** from the payload — a personal skill
is keyed by who is asking, so nothing a client sends can reach another user's. Names ride the
query string or the JSON body, never a path segment (ADR 0054). A missing personal skill and
someone else's read the same: 404, without saying which.

Uploads ride the JSON body as base64 — the same shape chat attachments take — so a browser sends a
zip or a directory's files with one ``fetch`` and no multipart parser enters the dependency list.
"""

from __future__ import annotations

import base64
import binascii
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from rb2.ext import Principal
from rb2.ext.http import database, extension_state, get_principal
from rb2.ext.identity import held_scopes

from .bundle import FORMAT_VERSION, MAX_BODY_BYTES, MAX_BUNDLE_BYTES, MAX_BUNDLE_FILES, SkillError
from .catalog import ResolvedSkill, SkillCatalog
from .service import MAX_PERSONAL_SKILLS, LimitReached, SkillService
from .store import EXTENSION_ID

router = APIRouter()


class UploadedFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1, max_length=512)
    content_base64: str


class SaveRequest(BaseModel):
    """The editor's save: the text of ``SKILL.md`` for one of the caller's skills, new or existing."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    skill_md: str = Field(max_length=MAX_BODY_BYTES * 2)


class ImportRequest(BaseModel):
    """A bundle to import: a zip, or the files of one directory. ``name`` is required with a zip
    whose ``SKILL.md`` sits at the root, optional otherwise (a wrapping directory names it)."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, max_length=64)
    zip_base64: str | None = None
    files: list[UploadedFile] | None = None


def _identified(principal: Principal) -> str:
    """The user id rows are keyed by, refused when there isn't one: a personal skill needs a user."""
    if not principal.user_id:
        raise HTTPException(status_code=401, detail="skills need an identified user")
    return principal.user_id


def _extension(request: Request) -> Any:
    extension = extension_state(request, EXTENSION_ID, required=False)
    if extension is None:
        raise HTTPException(status_code=404, detail="skills are not installed")
    return extension


def _service(request: Request) -> SkillService:
    return _extension(request).service_for(database(request))


def _decode(field: str, value: str) -> bytes:
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"{field} is not valid base64") from exc


def skill_payload(skill: ResolvedSkill, catalog: SkillCatalog, *, record: Any = None) -> dict[str, Any]:
    """One skill as the UI lists it — everything but the body's text and the files' bytes."""
    manifest = skill.manifest
    payload: dict[str, Any] = {
        "namespace": skill.namespace,
        "name": skill.name,
        "menu_name": catalog.menu_name(skill),
        "description": skill.description,
        "when_to_use": manifest.when_to_use,
        "argument_hint": manifest.argument_hint,
        "arguments": list(manifest.arguments),
        "mode": skill.mode,
        "user_invocable": skill.user_invocable,
        "model_invocable": skill.model_invocable,
        "unavailable": [{"kind": u.kind, "detail": u.detail, "executes": u.executes} for u in skill.unavailable],
        "files": [{"path": f.path, "content_type": f.content_type, "size": f.size} for f in skill.files],
        "unknown_fields": list(manifest.unknown_fields),
        "metadata": dict(manifest.metadata),
        "revision": skill.revision,
    }
    if record is not None:
        payload["revision_number"] = record.revision_number
        payload["created_at"] = record.created_at.isoformat()
        payload["updated_at"] = record.updated_at.isoformat()
        payload["source"] = dict(record.source)
    return payload


async def _catalog(request: Request, principal: Principal) -> tuple[SkillCatalog, dict[str, Any]]:
    service = _service(request)
    user_id = _identified(principal)
    records = await service.list(principal.tenant_key, user_id)
    # The same gate the turn applies (ADR 0143): a restricted shipped skill this caller does not
    # hold is not listed, read or exported here either. A name and a description on a settings page
    # is the procedure's existence leaking past the gate that hides it from the model.
    shipped = _extension(request).skill_set.permitted(await held_scopes(request.app, principal))
    catalog = SkillCatalog.build(shipped, records, read_personal_file=service.read_file)
    return catalog, {record.name: record for record in records}


@router.get("/api/skills")
async def api_list_skills(request: Request, principal: Principal = Depends(get_principal)) -> dict:
    """Every skill this caller can see: the shipped set and their own, with mode and what is unavailable."""
    catalog, records = await _catalog(request, principal)
    return {
        "format": FORMAT_VERSION,
        "skills": [
            skill_payload(skill, catalog, record=records.get(skill.name) if skill.namespace == "personal" else None)
            for skill in catalog.skills
        ],
        "limits": {
            "max_personal_skills": MAX_PERSONAL_SKILLS,
            "max_bundle_bytes": MAX_BUNDLE_BYTES,
            "max_bundle_files": MAX_BUNDLE_FILES,
        },
    }


@router.get("/api/skills/skill")
async def api_get_skill(
    request: Request, name: str, namespace: str | None = None, principal: Principal = Depends(get_principal)
) -> dict:
    """One skill with its body text — and, for the caller's own, ``SKILL.md`` as stored, which the editor opens."""
    catalog, records = await _catalog(request, principal)
    skill = catalog.resolve(f"{namespace}/{name}" if namespace else name)
    if skill is None:
        raise HTTPException(status_code=404, detail="no such skill")
    record = records.get(skill.name) if skill.namespace == "personal" else None
    payload = skill_payload(skill, catalog, record=record)
    payload["body"] = skill.body
    payload["skill_md"] = record.skill_md if record is not None else None
    payload["frontmatter"] = {key: _jsonable(value) for key, value in skill.manifest.fields.items()}
    return payload


def _jsonable(value: Any) -> Any:
    if isinstance(value, str | int | float | bool) or value is None:
        return value
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    return str(value)


@router.post("/api/skills/import", status_code=201)
async def api_import_skill(
    body: ImportRequest, request: Request, principal: Principal = Depends(get_principal)
) -> dict:
    """Import a bundle as one of the caller's personal skills, replacing the same name as a new revision.

    Refused with 422 for anything the format does not accept, naming the reason; 409 at the
    per-user limit. Nothing in the bundle executes on import or ever (decision 6).
    """
    service = _service(request)
    user_id = _identified(principal)
    if (body.zip_base64 is None) == (body.files is None):
        raise HTTPException(status_code=422, detail="send exactly one of `zip_base64` or `files`")
    source = {"kind": "upload"}
    try:
        if body.zip_base64 is not None:
            record = await service.import_zip(
                principal.tenant_key, user_id, _decode("zip_base64", body.zip_base64), name=body.name, source=source
            )
        else:
            files = {item.path: _decode(item.path, item.content_base64) for item in body.files or []}
            if body.name is None:
                raise HTTPException(status_code=422, detail="`name` is required when importing files")
            record = await service.import_files(principal.tenant_key, user_id, body.name, files, source=source)
    except LimitReached as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SkillError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    catalog, records = await _catalog(request, principal)
    skill = catalog.resolve(f"personal/{record.name}")
    assert skill is not None
    return skill_payload(skill, catalog, record=records[record.name])


@router.put("/api/skills/personal")
async def api_save_skill(body: SaveRequest, request: Request, principal: Principal = Depends(get_principal)) -> dict:
    """Write ``SKILL.md`` for one of the caller's skills — a new one, or the next revision of an existing one.

    Bundled files beside ``SKILL.md`` are carried over untouched. The text is parsed exactly as an
    upload is, so the same 422s apply; 409 at the per-user limit for a new name.
    """
    service = _service(request)
    user_id = _identified(principal)
    try:
        record = await service.write_skill_md(
            principal.tenant_key, user_id, body.name, body.skill_md.encode("utf-8"), source={"kind": "editor"}
        )
    except LimitReached as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SkillError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    catalog, records = await _catalog(request, principal)
    skill = catalog.resolve(f"personal/{record.name}")
    assert skill is not None
    payload = skill_payload(skill, catalog, record=records[record.name])
    payload["skill_md"] = record.skill_md
    return payload


@router.get("/api/skills/export")
async def api_export_skill(request: Request, name: str, principal: Principal = Depends(get_principal)) -> Response:
    """The caller's skill as a zip wrapping ``<name>/`` — the bytes that were imported, verbatim."""
    service = _service(request)
    try:
        data = await service.export_zip(principal.tenant_key, _identified(principal), name)
    except SkillError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    if data is None:
        raise HTTPException(status_code=404, detail="no such skill")
    return Response(
        content=data,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{name}.zip"', "X-Content-Type-Options": "nosniff"},
    )


@router.delete("/api/skills/personal", status_code=204)
async def api_delete_skill(request: Request, name: str, principal: Principal = Depends(get_principal)) -> Response:
    """Remove one of the caller's skills. Not theirs and not there read the same: 404."""
    service = _service(request)
    if not await service.delete(principal.tenant_key, _identified(principal), name):
        raise HTTPException(status_code=404, detail="no such skill")
    return Response(status_code=204)


__all__ = ["ImportRequest", "SaveRequest", "UploadedFile", "router", "skill_payload"]
