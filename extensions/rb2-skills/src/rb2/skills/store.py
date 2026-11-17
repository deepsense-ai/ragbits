"""Personal skills: one row per ``(tenant, user, name)``, the bundle's bytes in file storage.

This extension owns ``skills/personal_skills`` (ADR 0118). The row is the **record** — what the
menu, the slash pick and the invocation read: the ``SKILL.md`` text, the derived description,
mode and unavailable behaviours, a listing of the other files, and the revision they all belong
to. The **bytes** — ``SKILL.md`` verbatim and every file beside it — live in the app's
:class:`~rb2.core.files.FileStorage` under ``skills/<name>/<revision>/<path>``, owned by the
user, so a bundle is exported byte-for-byte and a reference file is read on demand without the
record carrying it.

**A revision is immutable and a save is atomic** (decision 7). Every save mints a new revision
id, writes its files under that id *first*, and only then replaces the row in one transaction
pointing at it. A turn that read the row sees one revision's files or the other's, never a mix;
the previous revision is retired after the row moves. Execution pins protect it until the last
reader finishes; collection retries failed deletion (ADR 0278). A turn pins a revision on its
first read of that skill's files, not when it selects the skills (ADR 0284).

There is deliberately no ``on_erase``: a skill is the user's, per tenant, not a conversation's.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from rb2.db import Context, Database, ModuleHandle, ReadView, Schema, WriteView
from rb2.ext.files import FileRef, FileStorage
from rb2.ext.record import now_utc

from .bundle import (
    SKILL_FILE,
    BundleFile,
    InvocationMode,
    SkillBundle,
    SkillError,
    SkillManifest,
    UnavailableBehaviour,
    content_type_for,
    split_frontmatter,
)

logger = logging.getLogger("serve")


class SkillAlreadyExists(SkillError):
    """A create-only import found a skill stored under the same owner and name."""


#: The extension id — durable, spelled once (ADR 0020): the entry point, ``Extension.id``, the
#: storage module handle and the tool qualifier all read it from here.
EXTENSION_ID = "skills"
SKILLS_MODULE = ModuleHandle(EXTENSION_ID)

# -> {revision, revision_number, skill_md, description, body, mode, unavailable, files, source,
#     created_at, updated_at}
PERSONAL_SKILLS = SKILLS_MODULE.table("personal_skills", key=("tenant_id", "user_id", "name"))

PINS = SKILLS_MODULE.table("pins", key=("token", "name"), replicate=False)
RETIRED = SKILLS_MODULE.table("retired", key=("tenant_id", "user_id", "name", "revision"), replicate=False)

SCHEMA = Schema(version=1, tables=[PERSONAL_SKILLS, PINS, RETIRED])

#: Where a revision's bytes live in file storage, under the owning user.
FILE_PREFIX = "skills"


def revision_prefix(name: str, revision: str) -> str:
    return f"{FILE_PREFIX}/{name}/{revision}/"


@dataclass(frozen=True)
class SkillRecord:
    """One personal skill as the row describes it — everything but the bundle's bytes."""

    tenant_id: str
    user_id: str
    name: str
    revision: str
    revision_number: int
    skill_md: str
    description: str
    body: str
    mode: InvocationMode
    unavailable: tuple[UnavailableBehaviour, ...]
    files: tuple[BundleFile, ...]
    source: Mapping[str, Any]
    created_at: datetime
    updated_at: datetime
    manifest: SkillManifest = field(default_factory=SkillManifest)

    def file_ref(self, path: str) -> FileRef:
        listed = next((entry for entry in self.files if entry.path == path), None)
        if listed is None:
            if path == SKILL_FILE:
                return FileRef(
                    self.tenant_id, self.user_id, revision_prefix(self.name, self.revision) + path, "text/markdown", 0
                )
            raise KeyError(path)
        return FileRef(
            self.tenant_id,
            self.user_id,
            revision_prefix(self.name, self.revision) + path,
            listed.content_type,
            listed.size,
        )


def _row_to_record(tenant_id: str, user_id: str, name: str, row: Mapping[str, Any]) -> SkillRecord:
    fields, _ = split_frontmatter(str(row.get("skill_md", "")), source=f"{name}/{SKILL_FILE}")
    return SkillRecord(
        tenant_id=tenant_id,
        user_id=user_id,
        name=name,
        revision=str(row["revision"]),
        revision_number=int(row.get("revision_number", 1)),
        skill_md=str(row.get("skill_md", "")),
        description=str(row.get("description", "")),
        body=str(row.get("body", "")),
        mode=row.get("mode", "both"),
        unavailable=tuple(
            UnavailableBehaviour(str(item.get("kind")), str(item.get("detail")), bool(item.get("executes", False)))
            for item in row.get("unavailable", [])
        ),
        files=tuple(
            BundleFile(
                str(item["path"]), str(item.get("content_type", "application/octet-stream")), int(item.get("size", 0))
            )
            for item in row.get("files", [])
        ),
        source=dict(row.get("source") or {}),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        manifest=SkillManifest(fields),
    )


def load_record(view: ReadView, tenant_id: str, user_id: str, name: str) -> SkillRecord | None:
    row = view.get(PERSONAL_SKILLS, (tenant_id, user_id, name))
    return None if row is None else _row_to_record(tenant_id, user_id, name, row)


def load_records(view: ReadView, tenant_id: str, user_id: str) -> list[SkillRecord]:
    return [
        _row_to_record(tenant_id, user_id, key[2], row) for key, row in view.prefix(PERSONAL_SKILLS, tenant_id, user_id)
    ]


def _put_record(
    txn: WriteView,
    tenant_id: str,
    user_id: str,
    bundle: SkillBundle,
    revision: str,
    source: Mapping[str, Any],
    replace_existing: bool = True,
) -> tuple[SkillRecord, str | None]:
    """Replace the row for this name with ``revision``; returns the record and the revision it replaced."""
    previous = txn.get(PERSONAL_SKILLS, (tenant_id, user_id, bundle.name))
    if previous is not None and not replace_existing:
        raise SkillAlreadyExists(f"skill {bundle.name!r} already exists")
    now = now_utc()
    row = {
        "revision": revision,
        "revision_number": (int(previous.get("revision_number", 0)) + 1) if previous else 1,
        "skill_md": bundle.skill_md.decode("utf-8-sig"),
        "description": bundle.description,
        "body": bundle.body,
        "mode": bundle.mode,
        "unavailable": [{"kind": u.kind, "detail": u.detail, "executes": u.executes} for u in bundle.unavailable],
        "files": [{"path": f.path, "content_type": f.content_type, "size": f.size} for f in bundle.listing],
        "source": dict(source),
        "created_at": previous["created_at"] if previous else now,
        "updated_at": now,
    }
    if previous:
        txn.put(RETIRED, (tenant_id, user_id, bundle.name, str(previous["revision"])), {})
    txn.put(PERSONAL_SKILLS, (tenant_id, user_id, bundle.name), row)
    return _row_to_record(tenant_id, user_id, bundle.name, row), (str(previous["revision"]) if previous else None)


@dataclass
class _Execution:
    """One turn's open execution, in process memory: which skills it has pinned so far."""

    tenant_id: str
    user_id: str
    pinned: set[str] = field(default_factory=set)
    pending: asyncio.Future[bool] | None = None


class SkillStore:
    """Takes the app's :class:`rb2.db.Database` and the app's :class:`FileStorage`."""

    def __init__(self, db: Database, files: FileStorage) -> None:
        self.db = db
        self.files = files
        self._executions: dict[str, _Execution] = {}

    async def pin(self, tenant_id: str, user_id: str) -> tuple[str, list[SkillRecord]]:
        """Open an execution over the user's current revisions: a read, no write (ADR 0284).

        A revision is pinned lazily, on the execution's first file read of that skill
        (:meth:`read_pinned`), so a turn that never opens a personal skill's file costs no write
        transaction. The calling task's completion releases the execution.
        """
        token = uuid.uuid4().hex
        records = await self.db.aread(lambda view: load_records(view, tenant_id, user_id))
        self._executions[token] = _Execution(tenant_id, user_id)
        task = asyncio.current_task()
        if task is not None:
            task.add_done_callback(lambda _: self.release(token))
        return token, records

    def release(self, token: str) -> None:
        """Release or explicitly revoke an execution; subsequent reads are refused.

        Writes only when the execution pinned something; a pin write still in flight releases
        once it settles, so a release can never be overtaken by its own pin.
        """
        execution = self._executions.pop(token, None)
        if execution is None:
            return
        if execution.pending:
            execution.pending.add_done_callback(lambda _: self._delete_pins(token))
        elif execution.pinned:
            self._delete_pins(token)

    def _delete_pins(self, token: str) -> None:
        with self.db.write_sync(SKILLS_MODULE.module_id, replicate=False) as txn:
            txn.delete_prefix(PINS, token)

    def recover(self) -> None:
        """At exclusive database startup, terminate pins from the former process.

        This runtime does not resume interrupted turns. The database's process ownership
        prevents the former worker from continuing through this instance.
        """
        with self.db.write_sync(SKILLS_MODULE.module_id, replicate=False) as txn:
            for key, _ in txn.range(PINS):
                txn.delete(PINS, key)

    async def _pin_revision(self, token: str, execution: _Execution, record: SkillRecord) -> None:
        """Pin ``record``'s revision for this execution, unless collection or erasure took it."""

        def take(txn: WriteView) -> bool:
            current = txn.get(PERSONAL_SKILLS, (record.tenant_id, record.user_id, record.name))
            if current is None or current["revision"] != record.revision:
                retired = txn.get(RETIRED, (record.tenant_id, record.user_id, record.name, record.revision))
                if retired is None or retired.get("collecting") or retired.get("revoked"):
                    return False
            txn.put(
                PINS,
                (token, record.name),
                {"revision": record.revision, "tenant_id": record.tenant_id, "user_id": record.user_id},
            )
            return True

        # Shielded and tracked: cancelling the reader must not orphan a pin that commits after
        # the execution's release (``release`` waits for it).
        write = asyncio.ensure_future(self.db.awrite(take, SKILLS_MODULE.module_id, replicate=False))
        execution.pending = write
        try:
            taken = await asyncio.shield(write)
        finally:
            if execution.pending is write and write.done():
                execution.pending = None
        if not taken:
            raise SkillError("skill execution has ended or was revoked")
        execution.pinned.add(record.name)

    async def read_pinned(self, token: str, record: SkillRecord, path: str) -> bytes | None:
        execution = self._executions.get(token)
        if execution is None:
            raise SkillError("skill execution has ended or was revoked")
        if record.name not in execution.pinned:
            if execution.pending is not None:
                await asyncio.shield(execution.pending)
            if record.name not in execution.pinned:
                await self._pin_revision(token, execution, record)

        async def valid():
            row = await self.db.aread(lambda view: view.get(PINS, (token, record.name)))
            if token not in self._executions or row is None or row["revision"] != record.revision:
                raise SkillError("skill execution has ended or was revoked")

        await valid()
        data = await self.aread_file(record, path)
        await valid()
        return data

    async def collect(self) -> None:
        """Delete retired revisions no execution holds.

        A revision is marked ``collecting`` in the transaction that finds it unpinned, and a lazy
        pin refuses a revision so marked: no pin can land on files being swept, across processes.
        """

        def select(txn: WriteView):
            held = {(r["tenant_id"], r["user_id"], key[1], r["revision"]) for key, r in txn.range(PINS)}
            chosen = []
            for key, row in txn.range(RETIRED):
                if tuple(key) in held:
                    continue
                if not row.get("collecting"):
                    txn.put(RETIRED, key, {**row, "collecting": True})
                chosen.append(key)
            return chosen

        retired = await self.db.awrite(select, SKILLS_MODULE.module_id, replicate=False)
        for key in retired:
            if await self._sweep(*key):
                await self.db.awrite(lambda txn: txn.delete(RETIRED, key), SKILLS_MODULE.module_id, replicate=False)

    async def aget(self, tenant_id: str, user_id: str, name: str) -> SkillRecord | None:
        return await self.db.aread(lambda view: load_record(view, tenant_id, user_id, name))

    async def alist(self, tenant_id: str, user_id: str) -> list[SkillRecord]:
        return await self.db.aread(lambda view: load_records(view, tenant_id, user_id))

    async def asave(
        self,
        tenant_id: str,
        user_id: str,
        bundle: SkillBundle,
        *,
        source: Mapping[str, Any] | None = None,
        replace_existing: bool = True,
    ) -> SkillRecord:
        """Store ``bundle`` as this user's skill of that name, as one new revision (module docstring).

        Files first, row second, old files last. A failure writing files leaves the row on the
        previous revision and the half-written new one is swept; a failure writing the row does
        the same. Only once the row points at the new revision is anything of the old one touched.
        """
        revision = uuid.uuid4().hex
        prefix = revision_prefix(bundle.name, revision)
        try:
            await self.files.put(tenant_id, user_id, prefix + SKILL_FILE, bundle.skill_md, content_type="text/markdown")
            for path, data in bundle.files.items():
                await self.files.put(tenant_id, user_id, prefix + path, data, content_type=content_type_for(path))
            record, replaced = await self.db.awrite(
                lambda txn: _put_record(txn, tenant_id, user_id, bundle, revision, source or {}, replace_existing),
                PERSONAL_SKILLS.module_id,
                replicate=Context(tenant_id),
            )
        except BaseException:
            await self._sweep(tenant_id, user_id, bundle.name, revision)
            raise
        if replaced is not None and replaced != revision:
            await self.collect()
        return record

    async def adelete(self, tenant_id: str, user_id: str, name: str) -> bool:
        """Remove the row, then its files. ``False`` when there was nothing under that name."""

        def remove(txn: WriteView) -> str | None:
            row = txn.get(PERSONAL_SKILLS, (tenant_id, user_id, name))
            if row is None:
                return None
            txn.put(RETIRED, (tenant_id, user_id, name, str(row["revision"])), {})
            txn.delete(PERSONAL_SKILLS, (tenant_id, user_id, name))
            return str(row["revision"])

        revision = await self.db.awrite(remove, PERSONAL_SKILLS.module_id, replicate=Context(tenant_id))
        if revision is None:
            return False
        await self.collect()
        return True

    async def aread_file(self, record: SkillRecord, path: str) -> bytes | None:
        """One file of the record's revision, or ``None`` for a path the bundle does not hold."""
        try:
            ref = record.file_ref(path)
        except KeyError:
            return None
        return await self.files.get(ref)

    async def aexport(self, record: SkillRecord) -> dict[str, bytes]:
        """Every file of the record's revision, ``SKILL.md`` first, verbatim from storage."""
        out: dict[str, bytes] = {}
        for path in (SKILL_FILE, *(entry.path for entry in record.files)):
            data = await self.files.get(record.file_ref(path))
            if data is None:
                raise SkillError(
                    f"{record.name}: stored file {path!r} of revision {record.revision} is missing from file storage"
                )
            out[path] = data
        return out

    async def _sweep(self, tenant_id: str, user_id: str, name: str, revision: str) -> bool:
        """Delete one revision's files, best-effort: an orphan is storage, never a wrong answer."""
        try:
            for ref in await self.files.list(tenant_id, user_id, revision_prefix(name, revision)):
                await self.files.delete(ref)
            return True
        except Exception:
            logger.exception("[skills] could not sweep revision %s of %s for %s/%s", revision, name, tenant_id, user_id)
            return False


def on_tenant_erase(txn: WriteView, tenant_id: str) -> dict[str, int]:
    """Revoke the tenant's executions and retire its revisions in the erase transaction."""
    for key, row in txn.prefix(PERSONAL_SKILLS, tenant_id):
        txn.put(RETIRED, (*key, str(row["revision"])), {"revoked": True})
    for key, row in txn.prefix(RETIRED, tenant_id):
        txn.put(RETIRED, key, {**row, "revoked": True})
    for key, row in txn.range(PINS):
        if row["tenant_id"] == tenant_id:
            txn.delete(PINS, key)
    return {"personal_skills": txn.delete_prefix(PERSONAL_SKILLS, tenant_id)}


__all__ = [
    "EXTENSION_ID",
    "FILE_PREFIX",
    "PERSONAL_SKILLS",
    "SCHEMA",
    "SkillRecord",
    "SkillStore",
    "load_record",
    "load_records",
    "on_tenant_erase",
    "revision_prefix",
]
