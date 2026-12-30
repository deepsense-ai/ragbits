"""Company skills: a mirror of the company's skill repos on GitHub, the source of truth.

Two repos feed it, each a **tier**: ``core`` (every person has these) and ``contrib`` (a person adds
the ones they want). A poller reads each repo's ``main`` and hands its skills to
:meth:`CompanySkills.sync`, which makes that tier's mirror match.

A company skill is a skill row owned by :data:`~.store.COMPANY_OWNER` — the same revisions, files
and pins as a personal one — plus a :data:`~.store.COMPANY_SKILLS` row naming its tier, the commit
and folder it came from, its author and its version, and a :data:`~.store.COMPANY_ADDS` row for each
person who added a ``contrib`` one. The row and its metadata land in one transaction
(``SkillStore.asave(also=...)``).

**Core wins a name clash**: a ``contrib`` skill named like a ``core`` one is not mirrored, and a
``core`` skill replaces a ``contrib`` one of its name, dropping the adds of it.
"""

from __future__ import annotations

import builtins
import logging
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from rb2.db import Context, ReadView, WriteView
from rb2.ext.record import now_utc

from .bundle import SkillError, parse_bundle
from .service import NameTaken, SkillService
from .store import COMPANY_ADDS, COMPANY_OWNER, COMPANY_SKILLS, SkillRecord, load_company_for, load_record, retire_row

logger = logging.getLogger("serve")

Tier = Literal["core", "contrib"]


class NoSuchSkill(SkillError):
    """There is no skill of that name to act on (404)."""


class NotPublished(NoSuchSkill):
    """No company skill has that name (404)."""


class NotAuthor(SkillError):
    """Only the author may change a company skill (403)."""


class _TierChanged(SkillError):
    """The name moved to the other tier while this sync was saving it."""


@dataclass(frozen=True)
class MirroredSkill:
    """One skill as read from a repo: its files, ``SKILL.md`` included, and the folder holding them.

    ``url`` is where a person reads the skill's source (a web page of that folder), when the app
    knows one. It is stored with a new or changed skill, and with an unchanged one whose stored
    URL differs; on an unchanged skill ``None`` keeps the stored URL.

    ``updated_at`` is when the skill's folder last changed on the repo's default branch: the app
    should pass the date of the last commit that touched the folder. It is stored with a new or
    changed skill, and with an unchanged one whose stored date differs; ``None`` keeps the stored date.
    """

    name: str
    files: Mapping[str, bytes]
    path: str
    url: str | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True)
class CompanySkill:
    record: SkillRecord
    tier: Tier
    commit: str
    author: str | None
    version: int
    #: When the mirror last wrote this skill's row: a new or changed skill, not every poll.
    synced_at: datetime | None = None
    #: Where a person reads the source, as the mirror was given it (``MirroredSkill.url``).
    url: str | None = None
    #: When the skill's folder last changed in the repo (``MirroredSkill.updated_at``), if the app said.
    updated_at: datetime | None = None


@dataclass(frozen=True)
class SyncResult:
    added: tuple[str, ...]
    changed: tuple[str, ...]
    removed: tuple[str, ...]
    clashes: tuple[str, ...]


class CompanySkills:
    """The company mirror over one :class:`SkillService`'s store."""

    def __init__(self, service: SkillService) -> None:
        self.service = service
        self.store = service.store

    async def sync(self, tenant_id: str, tier: Tier, commit: str, skills: Sequence[MirroredSkill]) -> SyncResult:
        """Make ``tier``'s mirror hold exactly ``skills`` (module docstring).

        A skill whose files equal the stored revision's byte for byte is left alone, ``commit``
        included, except that a new ``url`` or ``updated_at`` is stored; a new or changed one is stored as a new
        revision. A skill that does not parse is logged and skipped, keeping whatever was mirrored
        under its name. Names of this tier missing from ``skills`` are retired with every add of them.
        The other tier is never touched, except that a ``core`` skill replaces a ``contrib`` one of
        its name.
        """
        rows = await self.store.db.aread(
            lambda view: {key[1]: row for key, row in view.prefix(COMPANY_SKILLS, tenant_id)}
        )
        mirrored = {name: row["tier"] for name, row in rows.items()}
        added: builtins.list[str] = []
        changed: builtins.list[str] = []
        clashes: builtins.list[str] = []
        for skill in skills:
            current_tier = mirrored.get(skill.name)
            if current_tier == "core" and tier == "contrib":
                clashes.append(skill.name)
                continue
            try:
                bundle = parse_bundle(skill.name, skill.files, source=f"{tier} {skill.path}")
                if current_tier == tier and await self._unchanged(tenant_id, skill):
                    stored = rows[skill.name]
                    given = {"url": skill.url, "updated_at": skill.updated_at}
                    new = {key: value for key, value in given.items() if value not in (None, stored.get(key))}
                    if new:
                        await self._set_details(tenant_id, tier, skill.name, new)
                    continue
                await self.store.asave(
                    tenant_id,
                    COMPANY_OWNER,
                    bundle,
                    source={"kind": "sync", "tier": tier, "commit": commit},
                    also=self._mirror_row(tenant_id, tier, commit, skill.path, skill.url, skill.updated_at),
                )
            except _TierChanged:
                clashes.append(skill.name)
                continue
            except SkillError:
                logger.warning("[skills] skipped %s company skill %r at %s", tier, skill.name, commit, exc_info=True)
                continue
            (changed if current_tier == tier else added).append(skill.name)
            if current_tier is not None and current_tier != tier:
                clashes.append(skill.name)

        present = {skill.name for skill in skills}
        gone = [name for name, row_tier in mirrored.items() if row_tier == tier and name not in present]
        removed = await self.store.db.awrite(
            lambda txn: [name for name in gone if self._retire(txn, tenant_id, tier, name)],
            COMPANY_SKILLS.module_id,
            replicate=Context(tenant_id),
        )
        if removed:
            await self.store.collect()
        return SyncResult(tuple(added), tuple(changed), tuple(removed), tuple(clashes))

    async def set_author(self, tenant_id: str, name: str, author: str) -> None:
        """Name the person who authored a mirrored skill; later syncs keep it."""

        def write(txn: WriteView) -> None:
            row = txn.get(COMPANY_SKILLS, (tenant_id, name))
            if row is None:
                raise NotPublished(f"no company skill is called {name!r}")
            txn.put(COMPANY_SKILLS, (tenant_id, name), {**row, "author": author})

        await self.store.db.awrite(write, COMPANY_SKILLS.module_id, replicate=Context(tenant_id))

    async def get(self, tenant_id: str, name: str) -> CompanySkill | None:
        return await self.store.db.aread(lambda view: self._load(view, tenant_id, name))

    async def list(self, tenant_id: str) -> builtins.list[CompanySkill]:
        def load(view: ReadView) -> builtins.list[CompanySkill]:
            found = (self._load(view, tenant_id, key[1]) for key, _ in view.prefix(COMPANY_SKILLS, tenant_id))
            return [skill for skill in found if skill is not None]

        return await self.store.db.aread(load)

    async def authored(self, tenant_id: str, user_id: str) -> builtins.list[CompanySkill]:
        """The company skills this person wrote; no other skill's record is loaded."""

        def load(view: ReadView) -> builtins.list[CompanySkill]:
            names = [key[1] for key, row in view.prefix(COMPANY_SKILLS, tenant_id) if row.get("author") == user_id]
            return [skill for name in names if (skill := self._load(view, tenant_id, name)) is not None]

        return await self.store.db.aread(load)

    async def add(self, tenant_id: str, user_id: str, name: str) -> None:
        """Add a ``contrib`` skill to this person's menu; ``core`` ones are everyone's already."""

        def write(txn: WriteView) -> None:
            meta = txn.get(COMPANY_SKILLS, (tenant_id, name))
            if meta is None or meta["tier"] != "contrib":
                raise NotPublished(f"no contrib company skill is called {name!r}")
            txn.put(COMPANY_ADDS, (tenant_id, user_id, name), {"added_at": now_utc()})

        await self.store.db.awrite(write, COMPANY_ADDS.module_id, replicate=Context(tenant_id))

    async def remove(self, tenant_id: str, user_id: str, name: str) -> bool:
        return await self.store.db.awrite(
            lambda txn: txn.delete(COMPANY_ADDS, (tenant_id, user_id, name)),
            COMPANY_ADDS.module_id,
            replicate=Context(tenant_id),
        )

    async def added_names(self, tenant_id: str, user_id: str) -> set[str]:
        """Every ``core`` skill's name plus the ``contrib`` ones this person added."""
        records = await self.store.db.aread(lambda view: load_company_for(view, tenant_id, user_id))
        return {record.name for record in records}

    async def add_counts(self, tenant_id: str) -> Counter[str]:
        """How many people have added each ``contrib`` skill; a skill nobody added counts 0."""
        return await self.store.db.aread(
            lambda view: Counter(key[2] for key, _ in view.prefix(COMPANY_ADDS, tenant_id))
        )

    async def export(self, tenant_id: str, name: str) -> dict[str, bytes] | None:
        skill = await self.get(tenant_id, name)
        return None if skill is None else await self.store.aexport(skill.record)

    async def _unchanged(self, tenant_id: str, skill: MirroredSkill) -> bool:
        """Whether the stored revision's files equal ``skill``'s byte for byte."""
        record = await self.store.aget(tenant_id, COMPANY_OWNER, skill.name)
        if record is None:
            return False
        try:
            return await self.store.aexport(record) == dict(skill.files)
        except SkillError:
            return False  # a stored file went missing: store the repo's copy again

    async def _set_details(self, tenant_id: str, tier: Tier, name: str, details: Mapping[str, object]) -> None:
        """Store the ``url`` or repo date of an unchanged skill, leaving its version and ``synced_at`` alone."""

        def write(txn: WriteView) -> None:
            meta = txn.get(COMPANY_SKILLS, (tenant_id, name))
            if meta is not None and meta["tier"] == tier:
                txn.put(COMPANY_SKILLS, (tenant_id, name), {**meta, **details})

        await self.store.db.awrite(write, COMPANY_SKILLS.module_id, replicate=Context(tenant_id))

    @staticmethod
    def _mirror_row(
        tenant_id: str,
        tier: Tier,
        commit: str,
        path: str,
        url: str | None = None,
        updated_at: datetime | None = None,
    ) -> Callable[[WriteView, SkillRecord, str | None], None]:
        """The ``also`` of a sync's save: the metadata row, in the skill row's transaction."""

        def also(txn: WriteView, record: SkillRecord, _replaced: str | None) -> None:
            meta = txn.get(COMPANY_SKILLS, (tenant_id, record.name))
            same_tier = meta is not None and meta["tier"] == tier
            if meta is not None and not same_tier:
                if tier == "contrib":
                    raise _TierChanged(f"{record.name!r} is a core skill")
                CompanySkills._drop_adds(txn, tenant_id, record.name)
            txn.put(
                COMPANY_SKILLS,
                (tenant_id, record.name),
                {
                    "tier": tier,
                    "commit": commit,
                    "path": path,
                    "url": url,
                    "author": meta.get("author") if same_tier else None,
                    "version": int(meta["version"]) + 1 if same_tier else 1,
                    "synced_at": now_utc(),
                    "updated_at": updated_at or (meta.get("updated_at") if same_tier else None),
                },
            )

        return also

    @staticmethod
    def _retire(txn: WriteView, tenant_id: str, tier: Tier, name: str) -> bool:
        """Retire a mirrored skill and every add of it, unless it is no longer ``tier``'s."""
        meta = txn.get(COMPANY_SKILLS, (tenant_id, name))
        if meta is None or meta["tier"] != tier:
            return False
        retire_row(txn, tenant_id, COMPANY_OWNER, name)
        txn.delete(COMPANY_SKILLS, (tenant_id, name))
        CompanySkills._drop_adds(txn, tenant_id, name)
        return True

    @staticmethod
    def _drop_adds(txn: WriteView, tenant_id: str, name: str) -> None:
        for key, _ in builtins.list(txn.prefix(COMPANY_ADDS, tenant_id)):
            if key[2] == name:
                txn.delete(COMPANY_ADDS, key)

    @staticmethod
    def _load(view: ReadView, tenant_id: str, name: str) -> CompanySkill | None:
        meta = view.get(COMPANY_SKILLS, (tenant_id, name))
        record = None if meta is None else load_record(view, tenant_id, COMPANY_OWNER, name)
        if meta is None or record is None:
            return None
        return CompanySkill(
            record,
            meta["tier"],
            str(meta["commit"]),
            meta.get("author"),
            int(meta["version"]),
            meta.get("synced_at"),
            meta.get("url"),
            meta.get("updated_at"),
        )


__all__ = [
    "CompanySkill",
    "CompanySkills",
    "MirroredSkill",
    "NameTaken",
    "NoSuchSkill",
    "NotAuthor",
    "NotPublished",
    "SyncResult",
    "Tier",
]
