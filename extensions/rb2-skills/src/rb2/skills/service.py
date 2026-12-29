"""The one door for changing a personal skill: validate, then store one revision (decision 4).

Every way a bundle arrives — a zip, a set of files from the browser, the panel's editor, a test —
comes through :class:`SkillService`, so there is exactly one place a bundle is
parsed, one place the per-user limit is checked, and one place a save is made atomic. Export is
here too, so the round trip (import, export, import) is owned by the code that can promise it is
byte-for-byte.
"""

from __future__ import annotations

import builtins
from collections.abc import Mapping
from typing import Any

from rb2.db import Database
from rb2.ext.files import FileStorage

from .bundle import (
    MAX_TAGS,
    SKILL_FILE,
    WORKS_IN,
    SkillBundle,
    SkillError,
    SkillManifest,
    bundle_files,
    content_type_for,
    is_text_type,
    parse_bundle,
    read_zip,
    rename_skill_md,
    validate_name,
    write_zip,
)
from .store import (
    COMPANY_SKILLS,
    RenameRefused,
    SkillAlreadyExists,
    SkillChanged,
    SkillRecord,
    SkillStore,
    refuse_rename_in,
)

#: How many skills one user may keep. A skill is a line in the user's own menu on every turn, so
#: the ceiling is a prompt-size guard as much as a storage one.
MAX_PERSONAL_SKILLS = 200


class LimitReached(SkillError):
    """The user already holds :data:`MAX_PERSONAL_SKILLS` and this would be a new name."""


class NameTaken(SkillError):
    """A company skill already has this name (409)."""


def check_listing_fields(
    manifest: SkillManifest, allowed_tags: tuple[str, ...] = (), previous: SkillManifest | None = None
) -> None:
    """Refuse a ``metadata.works_in`` or ``metadata.tags`` the panel could not show.

    A field whose value equals the one in ``previous`` is not checked again.

    ``works_in`` is one of :data:`~.bundle.WORKS_IN`; ``tags`` is one comma-separated string of at
    most :data:`~.bundle.MAX_TAGS`, each from ``allowed_tags`` when the app configured a list.
    """
    metadata = manifest.metadata
    before = previous.metadata if previous is not None else {}
    works_in = metadata.get("works_in")
    if works_in is not None and works_in not in WORKS_IN and works_in != before.get("works_in"):
        raise SkillError(f"`metadata.works_in` must be one of {', '.join(WORKS_IN)}; got {works_in!r}")
    raw = metadata.get("tags")
    if raw is None or (previous is not None and raw == before.get("tags")):
        return
    if not isinstance(raw, str):
        raise SkillError('`metadata.tags` must be one comma-separated string, such as "Dev, Data"')
    tags = manifest.tags
    if len(tags) > MAX_TAGS:
        raise SkillError(f"a skill takes at most {MAX_TAGS} tags; this one has {len(tags)}")
    unknown = [tag for tag in tags if allowed_tags and tag not in allowed_tags]
    if unknown:
        raise SkillError(f"{unknown[0]!r} is not one of the tags here: {', '.join(allowed_tags)}")


class SkillService:
    """``commands`` are the slash commands the application's server runs itself: no skill may take one's name.

    ``tags`` is the app's list of allowed tags (``SkillsUi.tags``); empty allows any.
    """

    def __init__(
        self,
        db: Database,
        files: FileStorage,
        *,
        commands: frozenset[str] = frozenset(),
        tags: tuple[str, ...] = (),
    ) -> None:
        self.store = SkillStore(db, files)
        self.commands = commands
        self.tags = tags

    async def list(self, tenant_id: str, user_id: str) -> builtins.list[SkillRecord]:
        return await self.store.alist(tenant_id, user_id)

    async def get(self, tenant_id: str, user_id: str, name: str) -> SkillRecord | None:
        return await self.store.aget(tenant_id, user_id, name)

    async def import_files(
        self,
        tenant_id: str,
        user_id: str,
        name: str,
        files: Mapping[str, bytes],
        *,
        source: Mapping[str, Any] | None = None,
        replace_existing: bool = True,
        company_names: bool = False,
        base_revision: str | None = None,
    ) -> SkillRecord:
        """Validate ``files`` as the bundle ``name`` and store it as the user's next revision of it.

        ``company_names`` also refuses a name the company mirror holds (:meth:`refuse_company_name`),
        as a person's import and save do, but only for a name the user does not hold yet.
        ``base_revision`` stores it only over that revision (:class:`~.store.SkillChanged` otherwise).
        """
        if name in self.commands:
            raise SkillError(f"/{name} is a built-in command, so a skill cannot be called {name!r}; pick another name")
        if company_names and await self.store.aget(tenant_id, user_id, name) is None:
            await self.refuse_company_name(tenant_id, user_id, name)
        bundle = parse_bundle(validate_name(name), files, source=f"import of {name}")
        return await self.save_bundle(
            tenant_id, user_id, bundle, source=source, replace_existing=replace_existing, base_revision=base_revision
        )

    async def import_zip(
        self,
        tenant_id: str,
        user_id: str,
        data: bytes,
        *,
        name: str | None = None,
        source: Mapping[str, Any] | None = None,
        company_names: bool = False,
    ) -> SkillRecord:
        """A zipped bundle: the caller's ``name`` wins, else the zip's one wrapping directory."""
        wrapped, files = read_zip(data)
        chosen = name or wrapped
        if not chosen:
            raise SkillError("the zip has SKILL.md at its root, so the skill's name must be given")
        return await self.import_files(tenant_id, user_id, chosen, files, source=source, company_names=company_names)

    async def refuse_company_name(self, tenant_id: str, user_id: str, name: str, *, allow_own: bool = True) -> None:
        """:class:`NameTaken` for a core skill's name or another person's marketplace skill's name.

        The author's own marketplace skill is allowed (a personal skill of its name is their copy)
        unless ``allow_own`` is false: a fork must not pass for a copy.
        """
        row = await self.store.db.aread(lambda view: view.get(COMPANY_SKILLS, (tenant_id, name)))
        if row is None:
            return
        if row["tier"] == "core":
            raise NameTaken(f"{name!r} is the name of a core skill, which everyone has; pick another name")
        if row.get("author") != user_id:
            raise NameTaken(f"{name!r} is the name of someone else's skill in the marketplace; pick another name")
        if not allow_own:
            raise NameTaken(f"{name!r} is the name of your own skill in the marketplace; pick another name")

    async def save_bundle(
        self,
        tenant_id: str,
        user_id: str,
        bundle: SkillBundle,
        *,
        source: Mapping[str, Any] | None = None,
        replace_existing: bool = True,
        base_revision: str | None = None,
    ) -> SkillRecord:
        existing = await self.store.aget(tenant_id, user_id, bundle.name)
        if base_revision is not None and (existing is None or existing.revision != base_revision):
            raise SkillChanged()
        if existing is None:
            held = await self.store.alist(tenant_id, user_id)
            if len(held) >= MAX_PERSONAL_SKILLS:
                raise LimitReached(
                    f"you already keep {MAX_PERSONAL_SKILLS} skills; delete one before importing another"
                )
        return await self.store.asave(
            tenant_id, user_id, bundle, source=source, replace_existing=replace_existing, base_revision=base_revision
        )

    async def write_skill_md(
        self,
        tenant_id: str,
        user_id: str,
        name: str,
        skill_md: bytes,
        *,
        files: Mapping[str, bytes | None] | None = None,
        new_name: str | None = None,
        source: Mapping[str, Any] | None = None,
        base_revision: str | None = None,
        create: bool = False,
    ) -> SkillRecord:
        """The editor's save: ``SKILL.md`` and the changed ``files``, the rest carried over, one new revision.

        ``files`` maps a path beside ``SKILL.md`` to its new text, or to ``None`` to delete it; a
        path not in the bundle is added. Only a text file can be written this way; a binary one is
        kept, or deleted with ``None``. A new name starts a bundle of these files. The whole bundle
        goes through the same parser as an upload, so what the editor cannot save an import would
        have refused too; on top of that, the panel's own fields (``metadata.works_in``,
        ``metadata.tags``) must be ones it can show, unless they are unchanged from the stored file.

        ``new_name``, when it differs from ``name``, renames the skill in the same revision
        (:meth:`rename`). ``base_revision`` is the revision the editor loaded: the save is refused
        with :class:`~.store.SkillChanged`, and never creates a skill, unless ``name`` is still at it.
        ``create`` is the save of a new skill: :class:`~.store.SkillAlreadyExists` when the person
        has one called ``name``.
        """
        record = await self.store.aget(tenant_id, user_id, name)
        if create and record is not None:
            raise SkillAlreadyExists(f"you already have a skill called {name!r}; pick another name")
        if base_revision is not None and (record is None or record.revision != base_revision):
            raise SkillChanged()
        stored = None if record is None else await self.store.aexport(record)
        next_files = dict(stored or {})
        for path, text in (files or {}).items():
            if path.lower() == SKILL_FILE.lower():
                raise SkillError(f"{SKILL_FILE} is saved as `skill_md`, not as one of `files`")
            if text is None:
                if next_files.pop(path, None) is None:
                    raise SkillError(f"{name!r} has no file {path!r} to delete")
            elif not is_text_type(content_type_for(path)):
                raise SkillError(f"{path!r} is not a text file, so it cannot be written here")
            else:
                next_files[path] = text
        target = name if new_name is None or new_name == name else validate_name(new_name)
        renaming = target != name
        next_files[SKILL_FILE] = rename_skill_md(skill_md, target) if renaming else skill_md
        previous = parse_bundle(name, {SKILL_FILE: stored[SKILL_FILE]}).manifest if stored else None
        if not renaming:
            check_listing_fields(
                parse_bundle(validate_name(target), {SKILL_FILE: next_files[SKILL_FILE]}).manifest, self.tags, previous
            )
            return await self.import_files(
                tenant_id,
                user_id,
                name,
                next_files,
                source=source or {"kind": "editor"},
                replace_existing=not create,
                company_names=True,
                base_revision=base_revision,
            )
        if record is None:
            raise RenameRefused(f"you have no skill called {name!r}")
        if target in self.commands:
            raise SkillError(
                f"/{target} is a built-in command, so a skill cannot be called {target!r}; pick another name"
            )
        await self.refuse_company_name(tenant_id, user_id, target, allow_own=False)
        await self.store.db.aread(lambda view: refuse_rename_in(view, tenant_id, user_id, name))
        check_listing_fields(parse_bundle(target, {SKILL_FILE: next_files[SKILL_FILE]}).manifest, self.tags, previous)
        bundle = parse_bundle(target, next_files, source=f"rename of {name}")
        return await self.store.arename(
            tenant_id,
            user_id,
            name,
            record.revision,
            bundle,
            source={**(source or {"kind": "editor"}), "renamed_from": name},
        )

    async def rename(self, tenant_id: str, user_id: str, name: str, new_name: str) -> SkillRecord:
        """Give the personal skill ``name`` the name ``new_name``, as its next revision.

        ``SKILL.md``'s frontmatter ``name`` follows. The new name passes the rules of a new skill,
        and may not be the person's own marketplace skill's either, since the skill would pass for a
        copy of it. :class:`~.store.RenameRefused` for a copy of the person's own marketplace skill
        and for a skill with a submission in review or merged; :class:`~.store.SkillAlreadyExists`
        for a name the person's skills hold; :class:`NameTaken` for a company skill's name.
        """
        record = await self.store.aget(tenant_id, user_id, name)
        if record is None:
            raise RenameRefused(f"you have no skill called {name!r}")
        skill_md = await self.store.aread_file(record, SKILL_FILE)
        if skill_md is None:
            raise SkillError(f"{name}: stored {SKILL_FILE} of revision {record.revision} is missing from file storage")
        return await self.write_skill_md(
            tenant_id, user_id, name, skill_md, new_name=new_name, source={"kind": "rename"}
        )

    async def export_files(self, tenant_id: str, user_id: str, name: str) -> dict[str, bytes] | None:
        record = await self.store.aget(tenant_id, user_id, name)
        return None if record is None else await self.store.aexport(record)

    async def export_zip(self, tenant_id: str, user_id: str, name: str) -> bytes | None:
        files = await self.export_files(tenant_id, user_id, name)
        return None if files is None else write_zip(name, files)

    async def delete(self, tenant_id: str, user_id: str, name: str) -> bool:
        return await self.store.adelete(tenant_id, user_id, name)

    async def read_file(self, record: SkillRecord, path: str) -> bytes | None:
        return await self.store.aread_file(record, path)


def files_of(bundle: SkillBundle) -> dict[str, bytes]:
    """Re-exported for callers that hold a parsed bundle and want its files back."""
    return bundle_files(bundle)


__all__ = ["MAX_PERSONAL_SKILLS", "LimitReached", "NameTaken", "SkillService", "check_listing_fields", "files_of"]
