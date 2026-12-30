"""The ``/api/skills`` routes: list what the caller can invoke, and manage the caller's own bundles.

Identity comes from the ``Principal`` dependency and **never** from the payload — a personal skill
is keyed by who is asking, so nothing a client sends can reach another user's. Names ride the
query string or the JSON body, never a path segment. A missing personal skill and
someone else's read the same: 404, without saying which.

Uploads ride the JSON body as base64 — the same shape chat attachments take — so a browser sends a
zip or a directory's files with one ``fetch`` and no multipart parser enters the dependency list.
"""

from __future__ import annotations

import base64
import binascii
import logging
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from rb2.ext import Principal
from rb2.ext.http import database, extension_state, get_principal
from rb2.ext.identity import held_scopes

from . import submissions as submissions_module
from .bundle import (
    FORMAT_VERSION,
    MAX_BODY_BYTES,
    MAX_BUNDLE_BYTES,
    MAX_BUNDLE_FILES,
    SkillError,
    is_text_type,
    write_zip,
)
from .catalog import ResolvedSkill, SkillCatalog, from_record
from .company import CompanySkills, NameTaken, NoSuchSkill, NotAuthor
from .copies import Copies, Sync
from .responses import (
    CompanySkillResponse,
    CompanySkillsResponse,
    PublishCheckResponse,
    PublishRefusal,
    SubmissionResponse,
)
from .service import MAX_PERSONAL_SKILLS, LimitReached, SkillService
from .store import (
    EXTENSION_ID,
    InReview,
    RenameRefused,
    SkillAlreadyExists,
    SkillChanged,
    SkillRecord,
    load_company_for,
)
from .submissions import (
    MergedNotMirrored,
    NothingToSubmit,
    NotPublishable,
    PublishFailed,
    RunsCode,
    Submission,
    Submissions,
)

logger = logging.getLogger("serve")

router = APIRouter()


class UploadedFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1, max_length=512)
    content_base64: str


BundlePath = Annotated[str, Field(min_length=1, max_length=512)]


class SaveRequest(BaseModel):
    """The editor's save of one of the caller's skills, new or existing: the text of ``SKILL.md``,
    the other text files it changed (``None`` deletes one), and a new name when it is renamed."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    skill_md: str = Field(max_length=MAX_BODY_BYTES * 2)
    files: dict[BundlePath, Annotated[str, Field(max_length=MAX_BUNDLE_BYTES)] | None] | None = Field(
        default=None, max_length=MAX_BUNDLE_FILES
    )
    new_name: str | None = Field(default=None, min_length=1, max_length=64)
    #: The revision the editor loaded; the save is refused with 409 when the skill is no longer at it.
    base_revision: str | None = Field(default=None, min_length=1, max_length=64)
    #: The save of a new skill; refused with 409 when the caller already has one called ``name``.
    create: bool = False


class RenameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    new_name: str = Field(min_length=1, max_length=64)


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


def _company(request: Request) -> CompanySkills:
    return _extension(request).company_for(database(request))


def _copies(request: Request) -> Copies:
    service = _service(request)
    return Copies(service, CompanySkills(service))


def _submissions(request: Request) -> Submissions:
    """The publishing service; 404 when the app gave no publisher."""
    extension = _extension(request)
    if not extension.publishing_enabled:
        raise HTTPException(status_code=404, detail="publishing is off")
    return extension.submissions_for(database(request))


def refused(exc: SkillError) -> HTTPException:
    """The HTTP answer for a skill error: 502 publisher failed, 409 taken or in review, 403 not the author,
    404 missing, else 422."""
    if isinstance(exc, PublishFailed):
        status = 502
    elif isinstance(exc, NameTaken | SkillAlreadyExists | InReview | RenameRefused | SkillChanged):
        status = 409
    elif isinstance(exc, NotAuthor):
        status = 403
    elif isinstance(exc, NoSuchSkill):
        status = 404
    else:
        status = 422
    return HTTPException(status_code=status, detail=str(exc))


def submission_payload(submission: Submission | None) -> SubmissionResponse | None:
    return None if submission is None else SubmissionResponse.of(submission)


async def _submissions_of(request: Request, principal: Principal) -> dict[str, Submission]:
    """The caller's submissions by name; none when publishing is off."""
    if not _extension(request).publishing_enabled:
        return {}
    return await _submissions(request).for_user(principal.tenant_key, _identified(principal))


def sync_payload(sync: Sync | None) -> dict[str, Any]:
    return {"sync": None if sync is None else sync.state, "base_version": None if sync is None else sync.base_version}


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
        "tags": list(manifest.tags),
        "works_in": manifest.works_in,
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
    # The same gate the turn applies: a restricted shipped skill this caller does not
    # hold is not listed, read or exported here either. A name and a description on a settings page
    # is the procedure's existence leaking past the gate that hides it from the model.
    shipped = _extension(request).skill_set.permitted(await held_scopes(request.app, principal))
    company = await service.store.db.aread(lambda view: load_company_for(view, principal.tenant_key, user_id))
    catalog = SkillCatalog.build(shipped, records, company, read_personal_file=service.read_file)
    return catalog, {record.name: record for record in records}


@router.get("/api/skills")
async def api_list_skills(request: Request, principal: Principal = Depends(get_principal)) -> dict:
    """Every skill this caller can see: the shipped set and their own, with mode and what is unavailable.

    A personal skill carries its submission, and, when it is a copy of the caller's own company
    skill, its ``sync`` state and the ``base_version`` it was made from (both ``null`` otherwise).
    """
    catalog, records = await _catalog(request, principal)
    submissions = await _submissions_of(request, principal)
    syncs = await _copies(request).sync_states(principal.tenant_key, _identified(principal), records.values())
    return {
        "format": FORMAT_VERSION,
        "skills": [
            {
                **skill_payload(
                    skill, catalog, record=records.get(skill.name) if skill.namespace == "personal" else None
                ),
                **(
                    {
                        "submission": submission_payload(submissions.get(skill.name)),
                        **sync_payload(syncs.get(skill.name)),
                    }
                    if skill.namespace == "personal"
                    else {}
                ),
            }
            for skill in catalog.skills
        ],
        "limits": {
            "max_personal_skills": MAX_PERSONAL_SKILLS,
            "max_bundle_bytes": MAX_BUNDLE_BYTES,
            "max_bundle_files": MAX_BUNDLE_FILES,
        },
    }


async def _page_skill(
    request: Request, principal: Principal, name: str, namespace: str | None
) -> tuple[SkillCatalog, dict[str, Any], ResolvedSkill]:
    """The skill a page shows, or 404: what the caller's catalog resolves, else any company skill.

    A ``contrib`` skill the caller has not switched on is not in their catalog, but every company
    skill is listed to them, so each one has a page.
    """
    catalog, records = await _catalog(request, principal)
    skill = catalog.resolve(f"{namespace}/{name}" if namespace else name)
    if skill is None and (namespace or "").strip().lower() == "company":
        company = await _company(request).get(principal.tenant_key, name.strip().lower())
        if company is not None:
            skill = from_record("company", company.record, _service(request).read_file)
    if skill is None:
        raise HTTPException(status_code=404, detail="no such skill")
    return catalog, records, skill


@router.get("/api/skills/skill")
async def api_get_skill(
    request: Request, name: str, namespace: str | None = None, principal: Principal = Depends(get_principal)
) -> dict:
    """One skill with its body text — and, for the caller's own, ``SKILL.md`` as stored, which the editor opens."""
    catalog, records, skill = await _page_skill(request, principal, name, namespace)
    record = records.get(skill.name) if skill.namespace == "personal" else None
    payload = skill_payload(skill, catalog, record=record)
    payload["body"] = skill.body
    payload["skill_md"] = record.skill_md if record is not None else None
    payload["frontmatter"] = {key: _jsonable(value) for key, value in skill.manifest.fields.items()}
    return payload


@router.get("/api/skills/file")
async def api_get_skill_file(
    request: Request, name: str, path: str, namespace: str | None = None, principal: Principal = Depends(get_principal)
) -> dict:
    """One file beside ``SKILL.md`` of a skill the caller can open a page of, as text.

    Only a path the bundle lists is served, so nothing outside it is reachable; a file is at most
    the bundle's own limit (``MAX_BUNDLE_BYTES``). Binary files are refused with 415 (a page shows
    their name and size only); a text file that is not valid UTF-8 shows replacement characters.
    ``SKILL.md`` itself rides the skill route. 404 for a skill or path that is not there.
    """
    _, _, skill = await _page_skill(request, principal, name, namespace)
    listed = next((entry for entry in skill.files if entry.path == path), None)
    if listed is None:
        raise HTTPException(status_code=404, detail="no such file")
    if not is_text_type(listed.content_type):
        raise HTTPException(status_code=415, detail="only text files can be shown")
    data = await skill.read_file(path)
    if data is None:
        raise HTTPException(status_code=404, detail="no such file")
    return {
        "path": listed.path,
        "content_type": listed.content_type,
        "size": len(data),
        "text": data.decode("utf-8", errors="replace"),
    }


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
    per-user limit, and for a core skill's name or another person's marketplace skill's name.
    Nothing in the bundle executes on import or ever (decision 6).
    """
    service = _service(request)
    user_id = _identified(principal)
    if (body.zip_base64 is None) == (body.files is None):
        raise HTTPException(status_code=422, detail="send exactly one of `zip_base64` or `files`")
    source = {"kind": "upload"}
    try:
        if body.zip_base64 is not None:
            record = await service.import_zip(
                principal.tenant_key,
                user_id,
                _decode("zip_base64", body.zip_base64),
                name=body.name,
                source=source,
                company_names=True,
            )
        else:
            files = {item.path: _decode(item.path, item.content_base64) for item in body.files or []}
            if body.name is None:
                raise HTTPException(status_code=422, detail="`name` is required when importing files")
            record = await service.import_files(
                principal.tenant_key, user_id, body.name, files, source=source, company_names=True
            )
    except LimitReached as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SkillError as exc:
        raise refused(exc) from exc
    catalog, records = await _catalog(request, principal)
    skill = catalog.resolve(f"personal/{record.name}")
    assert skill is not None
    return skill_payload(skill, catalog, record=records[record.name])


@router.put("/api/skills/personal")
async def api_save_skill(body: SaveRequest, request: Request, principal: Principal = Depends(get_principal)) -> dict:
    """Write one of the caller's skills — a new one, or the next revision of an existing one.

    ``skill_md`` replaces ``SKILL.md``; ``files`` writes or adds the text files it names and deletes
    those set to ``null``; every other file is carried over untouched. ``new_name`` renames the skill
    in the same revision, under the rules of ``POST /api/skills/personal/rename``. The bundle is
    parsed exactly as an upload is, so the same 422s and 409s apply, plus 422 for a binary file
    written, a file deleted that is not there, ``SKILL.md`` in ``files``, and a ``metadata.works_in``
    or ``metadata.tags`` the panel cannot show; 409 at the per-user limit for a new name, and when
    ``base_revision`` is given and the skill is no longer at it (saved, renamed or deleted since), or
    ``create`` is set and the caller already has a skill called ``name``.
    """
    service = _service(request)
    user_id = _identified(principal)
    files = (
        None
        if body.files is None
        else {path: None if text is None else text.encode("utf-8") for path, text in body.files.items()}
    )
    renaming = body.new_name is not None and body.new_name != body.name
    if renaming and body.base_revision is None and await service.get(principal.tenant_key, user_id, body.name) is None:
        raise HTTPException(status_code=404, detail="no such skill")
    try:
        record = await service.write_skill_md(
            principal.tenant_key,
            user_id,
            body.name,
            body.skill_md.encode("utf-8"),
            files=files,
            new_name=body.new_name,
            source={"kind": "editor"},
            base_revision=body.base_revision,
            create=body.create,
        )
    except LimitReached as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SkillError as exc:
        raise refused(exc) from exc
    return await _saved_payload(request, principal, record)


@router.post("/api/skills/personal/rename")
async def api_rename_skill(
    body: RenameRequest, request: Request, principal: Principal = Depends(get_principal)
) -> dict:
    """Rename one of the caller's skills; the renamed skill, its ``SKILL.md`` frontmatter ``name`` changed.

    The new name follows the rules of a new skill (422 for its format or a built-in command's name,
    409 for a company skill's name, the caller's own marketplace skill's included, and for a name
    the caller's skills hold). 409 for a copy of the caller's own marketplace skill and for a skill
    with a submission in review or merged; 404 for a skill the caller does not have. The files move
    with it as one new revision; a closed submission of the old name is dropped.
    """
    service = _service(request)
    user_id = _identified(principal)
    if await service.get(principal.tenant_key, user_id, body.name) is None:
        raise HTTPException(status_code=404, detail="no such skill")
    if body.new_name == body.name:
        raise HTTPException(status_code=422, detail="the new name is the name the skill has")
    try:
        record = await service.rename(principal.tenant_key, user_id, body.name, body.new_name)
    except SkillError as exc:
        raise refused(exc) from exc
    return await _saved_payload(request, principal, record)


async def _saved_payload(request: Request, principal: Principal, record: SkillRecord) -> dict:
    """The skill just written, as the listing has it, with ``SKILL.md`` as stored."""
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
    user_id = _identified(principal)
    namespace, _, bare = name.partition("/")
    try:
        if namespace == "company" and bare:
            files = await _company(request).export(principal.tenant_key, bare)
            data = None if files is None else write_zip(bare, files)
            name = bare
        else:
            data = await service.export_zip(principal.tenant_key, user_id, name)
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
    """Remove one of the caller's skills. Not theirs and not there read the same: 404.

    409 while a pull request of it is open, has changes requested or has failed checks.
    """
    service = _service(request)
    try:
        deleted = await service.delete(principal.tenant_key, _identified(principal), name)
    except SkillError as exc:
        raise refused(exc) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="no such skill")
    return Response(status_code=204)


@router.get("/api/skills/company", response_model=CompanySkillsResponse)
async def api_company_skills(request: Request, principal: Principal = Depends(get_principal)) -> CompanySkillsResponse:
    """The company's skills, ``core`` first, each with what this caller has done with it."""
    user_id = _identified(principal)
    company = _company(request)
    skills = await company.list(principal.tenant_key)
    added = await company.added_names(principal.tenant_key, user_id)
    personal = {record.name for record in await _service(request).list(principal.tenant_key, user_id)}
    submissions = await _submissions_of(request, principal)
    installs = await company.add_counts(principal.tenant_key)
    entries = []
    for skill in sorted(skills, key=lambda s: (s.tier != "core", s.record.name)):
        name = skill.record.name
        mine = skill.author == user_id
        entries.append(
            CompanySkillResponse.of(
                skill,
                added=skill.tier == "core" or name in added,
                mine=mine,
                draft=mine and name in personal,
                submission=submissions.get(name),
                installs=installs[name] if skill.tier == "contrib" else None,
            )
        )
    return CompanySkillsResponse(format=FORMAT_VERSION, skills=entries)


class PublishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    notes: str = Field(default="", max_length=4000)


class EditRequest(BaseModel):
    """``replace`` pulls the marketplace version over an existing copy instead of refusing with 409."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    replace: bool = False


@router.post("/api/skills/personal/publish", status_code=201, response_model=SubmissionResponse)
async def api_publish_skill(
    body: PublishRequest, request: Request, principal: Principal = Depends(get_principal)
) -> SubmissionResponse:
    """Open a pull request publishing one of the caller's skills, or a new version of their company skill.

    409 when the name belongs to someone else's company skill or is already in review; 502 when
    the pull request could not be opened (the reason names the failure's type, never its message).
    The reviewers see the caller's address when the identity provider verified it.
    """
    submissions = _submissions(request)
    email = principal.email if principal.email_verified else None
    try:
        submission = await submissions.publish(
            principal.tenant_key, _identified(principal), body.name, notes=body.notes, author_email=email
        )
    except SkillError as exc:
        raise refused(exc) from exc
    return SubmissionResponse.of(submission)


def _refusal(exc: SkillError) -> PublishRefusal:
    if isinstance(exc, NoSuchSkill):
        return "not_found"
    if isinstance(exc, RunsCode):
        return "runs_code"
    if isinstance(exc, NothingToSubmit):
        return "nothing_to_submit"
    if isinstance(exc, NameTaken):
        return "name_taken"
    if isinstance(exc, MergedNotMirrored):
        return "merged"
    if isinstance(exc, SkillAlreadyExists | InReview):
        return "in_review"
    return "not_publishable"


@router.get("/api/skills/personal/publish/check", response_model=PublishCheckResponse)
async def api_check_publish(
    request: Request,
    name: str = Query(min_length=1, max_length=64),
    principal: Principal = Depends(get_principal),
) -> PublishCheckResponse:
    """What a publish of the caller's skill ``name`` would open, or why it would be refused; opens nothing.

    The refusals are the publish route's own, so the panel can say why before the person tries.
    With publishing off the answer says so instead of 404, as every skill reads the same then.
    """
    user_id = _identified(principal)
    if not _extension(request).publishing_enabled:
        return PublishCheckResponse(
            kind=None, refusal="publishing_off", reason="publishing is off", max_description_chars=_max_description()
        )
    try:
        kind = await _submissions(request).check(principal.tenant_key, user_id, name)
    except SkillError as exc:
        rule = exc.rule if isinstance(exc, NotPublishable) else None
        return PublishCheckResponse(
            kind=None, refusal=_refusal(exc), reason=str(exc), rule=rule, max_description_chars=_max_description()
        )
    return PublishCheckResponse(kind=kind, max_description_chars=_max_description())


def _max_description() -> int:
    """The company repos' limit as :func:`~.submissions.refuse_unpublishable` reads it, at call time."""
    return submissions_module.MAX_PUBLISHED_DESCRIPTION_CHARS


@router.post("/api/skills/company/edit", status_code=201)
async def api_edit_company_skill(
    body: EditRequest, request: Request, principal: Principal = Depends(get_principal)
) -> dict:
    """Copy the author's company skill into their personal skills, the working copy of a new version.

    With ``replace``, the marketplace version replaces the copy (Pull). Needs no publisher.
    """
    try:
        record = await _copies(request).edit(
            principal.tenant_key, _identified(principal), body.name, replace=body.replace
        )
    except SkillError as exc:
        raise refused(exc) from exc
    catalog, records = await _catalog(request, principal)
    skill = catalog.resolve(f"personal/{record.name}")
    assert skill is not None
    return skill_payload(skill, catalog, record=records[record.name])


class ForkRequest(BaseModel):
    """Fork the company (or shipped) skill ``name`` as the caller's new personal skill ``new_name``."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    new_name: str = Field(min_length=1, max_length=64)
    namespace: Literal["company", "shipped"] = "company"


@router.post("/api/skills/company/fork", status_code=201)
async def api_fork_skill(body: ForkRequest, request: Request, principal: Principal = Depends(get_principal)) -> dict:
    """Copy a company or shipped skill into a new personal skill, its frontmatter ``name`` set to ``new_name``.

    The name rules of a new skill apply: 422 for a name the format refuses, 409 for a name the
    caller already uses, a core skill's name or someone else's marketplace skill's name, and at
    the per-user limit. 404 for a skill the caller cannot open. Needs no publisher.
    """
    copies = _copies(request)
    user_id = _identified(principal)
    try:
        if body.namespace == "shipped":
            shipped = _extension(request).skill_set.permitted(await held_scopes(request.app, principal)).get(body.name)
            if shipped is None:
                raise HTTPException(status_code=404, detail="no such skill")
            record = await copies.fork_shipped(principal.tenant_key, user_id, shipped.bundle, body.new_name)
        else:
            record = await copies.fork_company(principal.tenant_key, user_id, body.name, body.new_name)
    except LimitReached as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SkillError as exc:
        raise refused(exc) from exc
    catalog, records = await _catalog(request, principal)
    skill = catalog.resolve(f"personal/{record.name}")
    assert skill is not None
    return skill_payload(skill, catalog, record=records[record.name])


@router.put("/api/skills/company/added", status_code=204)
async def api_add_company_skill(request: Request, name: str, principal: Principal = Depends(get_principal)) -> Response:
    """Add a ``contrib`` company skill to the caller's menu."""
    try:
        await _company(request).add(principal.tenant_key, _identified(principal), name)
    except SkillError as exc:
        raise refused(exc) from exc
    return Response(status_code=204)


@router.delete("/api/skills/company/added", status_code=204)
async def api_remove_company_skill(
    request: Request, name: str, principal: Principal = Depends(get_principal)
) -> Response:
    """Take a company skill off the caller's menu; a ``core`` one is everyone's and cannot be removed (404)."""
    if not await _company(request).remove(principal.tenant_key, _identified(principal), name):
        raise HTTPException(status_code=404, detail="not on your menu")
    return Response(status_code=204)


__all__ = [
    "EditRequest",
    "ForkRequest",
    "ImportRequest",
    "PublishRequest",
    "RenameRequest",
    "SaveRequest",
    "UploadedFile",
    "refused",
    "router",
    "skill_payload",
    "submission_payload",
    "sync_payload",
]
