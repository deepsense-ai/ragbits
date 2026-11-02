"""The one door for changing a personal skill: validate, then store one revision (decision 4).

Every way a bundle arrives — a zip, a set of files from the browser, the panel's editor, the
saved-question importer, a test — comes through :class:`SkillService`, so there is exactly one place a bundle is
parsed, one place the per-user limit is checked, and one place a save is made atomic. Export is
here too, so the round trip (import, export, import) is owned by the code that can promise it is
byte-for-byte.
"""

from __future__ import annotations

import builtins
from collections.abc import Mapping
from typing import Any

from rb2.core.files import FileStorage
from rb2.ext.files import FileStorage

from .bundle import SKILL_FILE, SkillBundle, SkillError, bundle_files, parse_bundle, read_zip, validate_name, write_zip
from .store import SkillRecord, SkillStore

#: How many skills one user may keep. A skill is a line in the user's own menu on every turn, so
#: the ceiling is a prompt-size guard as much as a storage one.
MAX_PERSONAL_SKILLS = 200


class LimitReached(SkillError):
    """The user already holds :data:`MAX_PERSONAL_SKILLS` and this would be a new name."""


class SkillService:
    """``commands`` are the slash commands the application's server runs itself: no skill may take one's name."""

    def __init__(self, db: Database, files: FileStorage, *, commands: frozenset[str] = frozenset()) -> None:
        self.store = SkillStore(db, files)
        self.commands = commands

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
    ) -> SkillRecord:
        """Validate ``files`` as the bundle ``name`` and store it as the user's next revision of it."""
        if name in self.commands:
            raise SkillError(f"/{name} is a built-in command, so a skill cannot be called {name!r}; pick another name")
        bundle = parse_bundle(validate_name(name), files, source=f"import of {name}")
        return await self.save_bundle(tenant_id, user_id, bundle, source=source, replace_existing=replace_existing)

    async def import_zip(
        self,
        tenant_id: str,
        user_id: str,
        data: bytes,
        *,
        name: str | None = None,
        source: Mapping[str, Any] | None = None,
    ) -> SkillRecord:
        """A zipped bundle: the caller's ``name`` wins, else the zip's one wrapping directory."""
        wrapped, files = read_zip(data)
        chosen = name or wrapped
        if not chosen:
            raise SkillError("the zip has SKILL.md at its root, so the skill's name must be given")
        return await self.import_files(tenant_id, user_id, chosen, files, source=source)

    async def save_bundle(
        self,
        tenant_id: str,
        user_id: str,
        bundle: SkillBundle,
        *,
        source: Mapping[str, Any] | None = None,
        replace_existing: bool = True,
    ) -> SkillRecord:
        existing = await self.store.aget(tenant_id, user_id, bundle.name)
        if existing is None:
            held = await self.store.alist(tenant_id, user_id)
            if len(held) >= MAX_PERSONAL_SKILLS:
                raise LimitReached(
                    f"you already keep {MAX_PERSONAL_SKILLS} skills; delete one before importing another"
                )
        return await self.store.asave(tenant_id, user_id, bundle, source=source, replace_existing=replace_existing)

    async def write_skill_md(
        self,
        tenant_id: str,
        user_id: str,
        name: str,
        skill_md: bytes,
        *,
        source: Mapping[str, Any] | None = None,
    ) -> SkillRecord:
        """The editor's save: ``SKILL.md`` replaced, every other bundled file carried over, one new revision.

        A new name starts a bundle of that one file. The text goes through the same parser as an
        upload, so what the editor cannot save an import would have refused too.
        """
        files = dict(await self.export_files(tenant_id, user_id, name) or {})
        files[SKILL_FILE] = skill_md
        return await self.import_files(tenant_id, user_id, name, files, source=source or {"kind": "editor"})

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


__all__ = ["MAX_PERSONAL_SKILLS", "LimitReached", "SkillService", "files_of"]
