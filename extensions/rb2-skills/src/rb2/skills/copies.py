"""A person's copies of company skills: making one, pulling the marketplace version over it, and
whether it still matches that version; and forks, a copy of any company or shipped skill under a
new name.

A **copy** is a personal skill that has the name of the person's own company skill: the working
copy of a new version. A **fork** is a new personal skill of another name, made from a company or
shipped skill, that the person may change and submit as a new skill. The row's ``source`` keeps
what each was made from — ``company_version``, and for a fork ``from`` and ``from_namespace`` —
through every save and import (:data:`~.store.SOURCE_LINK`).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal

from .bundle import SKILL_FILE, SkillBundle, bundle_files, rename_skill_md, validate_name
from .company import CompanySkills, NotAuthor, NotPublished
from .service import SkillService
from .store import SkillRecord

logger = logging.getLogger("serve")

#: How a copy relates to the marketplace version of its name.
SyncState = Literal["in_sync", "personal_ahead", "marketplace_newer", "both_changed"]


@dataclass(frozen=True)
class Sync:
    state: SyncState
    #: The company version the copy was made from; ``None`` when it was not made from one.
    base_version: int | None
    #: The marketplace's version now.
    version: int


class Copies:
    """Copies of company skills over one service's store and its company mirror; no publisher needed."""

    def __init__(self, service: SkillService, company: CompanySkills) -> None:
        self.service = service
        self.company = company
        self.store = service.store

    async def edit(self, tenant_id: str, user_id: str, name: str, *, replace: bool = False) -> SkillRecord:
        """Copy the author's company skill into their personal skill of that name, their working copy.

        :class:`NotAuthor` for anyone else. Without ``replace``, :class:`~.store.SkillAlreadyExists`
        when the personal skill is there already (it is their draft); with it, the marketplace
        version replaces the copy as its next revision (Pull).
        """
        skill = await self.company.get(tenant_id, name)
        if skill is None:
            raise NotPublished(f"no company skill is called {name!r}")
        if skill.author != user_id:
            raise NotAuthor(f"only the author of {name!r} may work on a new version of it")
        files = await self.store.aexport(skill.record)
        return await self.service.import_files(
            tenant_id,
            user_id,
            name,
            files,
            source={"kind": "edit", "company_version": skill.version},
            replace_existing=replace,
        )

    async def fork_company(self, tenant_id: str, user_id: str, name: str, new_name: str) -> SkillRecord:
        """A new personal skill ``new_name`` with the files of the company skill ``name``, core or not."""
        skill = await self.company.get(tenant_id, name)
        if skill is None:
            raise NotPublished(f"no company skill is called {name!r}")
        files = await self.store.aexport(skill.record)
        source = {"kind": "fork", "from": name, "from_namespace": "company", "company_version": skill.version}
        return await self._fork(tenant_id, user_id, new_name, files, source)

    async def fork_shipped(self, tenant_id: str, user_id: str, bundle: SkillBundle, new_name: str) -> SkillRecord:
        """A new personal skill ``new_name`` with the files of a shipped skill the caller may see."""
        source = {"kind": "fork", "from": bundle.name, "from_namespace": "shipped"}
        return await self._fork(tenant_id, user_id, new_name, bundle_files(bundle), source)

    async def _fork(
        self, tenant_id: str, user_id: str, new_name: str, files: Mapping[str, bytes], source: Mapping[str, object]
    ) -> SkillRecord:
        """Store the fork under the name rules of a new skill; :class:`~.store.SkillAlreadyExists` for a name in use."""
        renamed = {**files, SKILL_FILE: rename_skill_md(files[SKILL_FILE], validate_name(new_name))}
        await self.service.refuse_company_name(tenant_id, user_id, new_name, allow_own=False)
        return await self.service.import_files(
            tenant_id, user_id, new_name, renamed, source=source, replace_existing=False
        )

    async def _same_files(self, record: SkillRecord, other: SkillRecord) -> bool:
        if record.skill_md != other.skill_md or record.files != other.files:
            return False
        return await self.store.aexport(record) == await self.store.aexport(other)

    async def sync_states(self, tenant_id: str, user_id: str, records: Iterable[SkillRecord]) -> dict[str, Sync]:
        """The sync state of each record that is a copy of the person's own company skill, by name.

        The files are compared byte for byte with the marketplace version; the text and the file
        listing are compared first, and the stored bytes are read only when both match. When they differ, the
        copy is behind if the marketplace moved past the version it was made from, and changed if
        it was saved or imported since it was made (its ``source.kind`` is no longer ``edit``).
        A copy with no recorded version is taken as changed, since nothing says it is behind; a
        fork's version is another skill's, so it counts as none.
        """
        mine = {skill.record.name: skill for skill in await self.company.authored(tenant_id, user_id)}
        states: dict[str, Sync] = {}
        for record in records:
            skill = mine.get(record.name)
            if skill is None:
                continue
            raw = None if "from" in record.source else record.source.get("company_version")
            base = raw if isinstance(raw, int) else None
            try:
                same = await self._same_files(record, skill.record)
            except Exception:
                logger.warning("[skills] could not compare %r with its company version", record.name, exc_info=True)
                continue
            if same:
                state: SyncState = "in_sync"
            elif base is None or base >= skill.version:
                state = "personal_ahead"
            elif record.source.get("kind") == "edit":
                state = "marketplace_newer"
            else:
                state = "both_changed"
            states[record.name] = Sync(state, base, skill.version)
        return states


__all__ = ["Copies", "Sync", "SyncState"]
