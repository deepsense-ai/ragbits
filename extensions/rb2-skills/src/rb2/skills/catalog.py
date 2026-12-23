"""What one turn can see: the shipped set and the caller's personal set, resolved by name.

Three namespaces, one lookup. A name is spelled ``personal/<name>``, ``company/<name>``,
``shipped/<name>`` or bare; a bare name resolves personal, then company, then shipped, because a user who imported
``refund_policy`` means theirs, and a shipped skill of the same name is still reachable by its
qualified spelling. The catalog is built once per turn from a snapshot of the user's rows, so
the menu, invocations and file reads refer to the same revision of each skill. Personal files
are read lazily against an execution pin, taken on the turn's first read of that skill's files: an
edit or deletion retires the previous revision, but its files stay until the last pinned reader
finishes; only a tenant erasure revokes a pin mid-turn.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from .bundle import BundleFile, InvocationMode, SkillManifest, UnavailableBehaviour
from .loader import Skill, SkillSet
from .store import SkillRecord

Namespace = Literal["shipped", "personal", "company"]

#: How a skill dir is spelled for ``${CLAUDE_SKILL_DIR}`` — a label, not a path: there is no
#: filesystem behind a personal skill, and the read tool is what opens its files.
SKILL_DIR_SCHEME = "skill://"


@dataclass(frozen=True)
class ResolvedSkill:
    """One skill as a turn sees it, whichever namespace it came from."""

    namespace: Namespace
    name: str
    description: str
    body: str
    manifest: SkillManifest
    mode: InvocationMode
    unavailable: tuple[UnavailableBehaviour, ...]
    files: tuple[BundleFile, ...]
    #: ``None`` for a shipped skill (its revision is the deployment's), the row's for a personal one.
    revision: str | None
    #: Reads one bundle file's bytes, or ``None`` when the bundle holds no such path.
    read_file: Callable[[str], Awaitable[bytes | None]]

    @property
    def qualified(self) -> str:
        return f"{self.namespace}/{self.name}"

    @property
    def skill_dir(self) -> str:
        return f"{SKILL_DIR_SCHEME}{self.qualified}"

    @property
    def user_invocable(self) -> bool:
        return self.mode in ("both", "user")

    @property
    def model_invocable(self) -> bool:
        return self.mode in ("both", "agent")


def _from_shipped(skill: Skill) -> ResolvedSkill:
    bundle = skill.bundle

    async def read_file(path: str) -> bytes | None:
        return bundle.files.get(path)

    return ResolvedSkill(
        namespace="shipped",
        name=skill.name,
        description=bundle.description,
        body=bundle.body,
        manifest=bundle.manifest,
        mode=bundle.mode,
        unavailable=bundle.unavailable,
        files=bundle.listing,
        revision=None,
        read_file=read_file,
    )


def from_record(
    namespace: Namespace, record: SkillRecord, read: Callable[[SkillRecord, str], Awaitable[bytes | None]]
) -> ResolvedSkill:
    async def read_file(path: str) -> bytes | None:
        return await read(record, path)

    return ResolvedSkill(
        namespace=namespace,
        name=record.name,
        description=record.description,
        body=record.body,
        manifest=record.manifest,
        mode=record.mode,
        unavailable=record.unavailable,
        files=record.files,
        revision=record.revision,
        read_file=read_file,
    )


@dataclass(frozen=True)
class SkillCatalog:
    """The turn's snapshot: shipped skills, then the caller's, then the company's, each in name order."""

    skills: tuple[ResolvedSkill, ...] = ()

    @classmethod
    def build(
        cls,
        shipped: SkillSet,
        personal: Sequence[SkillRecord] = (),
        company: Sequence[SkillRecord] = (),
        *,
        read_personal_file: Callable[[SkillRecord, str], Awaitable[bytes | None]] | None = None,
    ) -> SkillCatalog:
        async def _none(record: SkillRecord, path: str) -> bytes | None:
            return None

        read = read_personal_file or _none
        return cls(
            tuple(_from_shipped(skill) for skill in shipped.skills)
            + tuple(from_record("personal", record, read) for record in sorted(personal, key=lambda r: r.name))
            + tuple(from_record("company", record, read) for record in sorted(company, key=lambda r: r.name))
        )

    def __bool__(self) -> bool:
        return bool(self.skills)

    def resolve(self, name: str) -> ResolvedSkill | None:
        """``personal/x``, ``company/x``, ``shipped/x`` or bare ``x`` (personal, company, shipped)."""
        name = name.strip().lower()
        if "/" in name:
            namespace, _, bare = name.partition("/")
            return next((s for s in self.skills if s.namespace == namespace and s.name == bare), None)
        for namespace in ("personal", "company", "shipped"):
            found = next((s for s in self.skills if s.namespace == namespace and s.name == name), None)
            if found is not None:
                return found
        return None

    @property
    def model_menu(self) -> tuple[ResolvedSkill, ...]:
        """What the model is offered: every skill the model may invoke."""
        return tuple(s for s in self.skills if s.model_invocable)

    @property
    def user_menu(self) -> tuple[ResolvedSkill, ...]:
        """What the slash pick lists: every skill the user may invoke."""
        return tuple(s for s in self.skills if s.user_invocable)

    def menu_name(self, skill: ResolvedSkill) -> str:
        """How the menu spells a skill: bare when unambiguous, qualified when more than one namespace holds
        the name — so the model is never told a name that resolves to the other one."""
        clash = any(o.name == skill.name and o.namespace != skill.namespace for o in self.skills)
        return skill.qualified if clash else skill.name


__all__ = ["SKILL_DIR_SCHEME", "Namespace", "ResolvedSkill", "SkillCatalog", "from_record"]
