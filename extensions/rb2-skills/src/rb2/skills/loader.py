"""Shipped skills: bundles on disk, discovered and parsed at boot.

The **shipped** namespace (ADR 0118) is the deployment's own: every directory under the skills
root is one bundle — a ``SKILL.md`` and whatever sits beside it — reviewed like code because it
is a behaviour change like code (ADR 0075). Everything here is pure: a directory in, a
:class:`SkillSet` out. A malformed bundle never raises past :func:`load_skills` — it lands in
:attr:`SkillSet.errors`, which the extension turns into a boot failure naming every problem at
once, rather than a turn that quietly serves a menu one entry short.

The parsing itself is :mod:`.bundle`'s, the same code the personal namespace's imports go
through, so a bundle that loads from disk is a bundle that imports, and vice versa.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from .bundle import (
    MAX_BODY_BYTES,
    MAX_BUNDLE_BYTES,
    MAX_BUNDLE_FILES,
    MAX_LISTING_CHARS,
    NAME_RE,
    SKILL_FILE,
    SkillBundle,
    SkillError,
    parse_bundle,
)

#: Kept as the description ceiling's public name; the format's own figure (see ``bundle``).
MAX_DESCRIPTION_CHARS = MAX_LISTING_CHARS

#: The most bytes a ``SKILL.md`` can legitimately hold: the body cap, the listing cap at four
#: bytes a character, and slack for the fences and the other fields. Checked with ``stat`` before
#: the file is read, so a runaway file is refused for its size rather than read whole first.
_MAX_SKILL_FILE_BYTES = MAX_BODY_BYTES + MAX_LISTING_CHARS * 4 + 16 * 1024


def skill_scope(skill_name: str) -> str:
    """The scope gating one restricted shipped skill (ADR 0143): ``skills:{name}``.

    Derived from the skill's own name — its identity, which is the directory name — so the name the
    gate reads and the name an operator grants cannot drift apart. Every name
    :data:`~rb2.skills.bundle.NAME_RE` admits makes a valid scope id, which is what lets this be
    derived rather than declared.

    Spelled here rather than imported from ``rb2.permissions``: this package must not depend on
    that one. The shared vocabulary between them is :mod:`rb2.core.scopes`, which declares the id
    rule and deliberately not the namespaces.
    """
    return f"skills:{skill_name}"


@dataclass(frozen=True)
class Skill:
    """One loaded shipped skill: the parsed bundle, and where it came from."""

    bundle: SkillBundle
    #: Where it was loaded from, for log lines and error messages.
    source: Path

    @property
    def name(self) -> str:
        return self.bundle.name

    @property
    def description(self) -> str:
        return self.bundle.description

    @property
    def body(self) -> str:
        return self.bundle.body

    @property
    def restricted(self) -> bool:
        """Declared by ``metadata: {restricted: true}`` (ADR 0143): offered — and readable — only to
        a caller holding ``skills:{name}``. Every other skill is offered to anyone the agent already
        serves, which is what every skill was before."""
        return self.bundle.manifest.restricted


def parse_skill(text: str, *, name: str, source: Path) -> Skill:
    """Parse one ``SKILL.md``'s text as a bundle with no other files — the single-file case."""
    return Skill(parse_bundle(name, {SKILL_FILE: text.encode("utf-8")}, source=str(source)), source)


@dataclass(frozen=True)
class SkillSet:
    """Every skill one directory defines, plus every reason one of them did not load.

    ``root`` is ``None`` for a deployment that declared no skills directory at all — the
    extension's installed-but-unconfigured state, which contributes nothing to a turn.
    """

    root: Path | None = None
    skills: tuple[Skill, ...] = ()
    errors: tuple[str, ...] = ()

    def get(self, name: str) -> Skill | None:
        """The skill by that name, or ``None``. Linear by design: a set is a handful of bundles."""
        return next((skill for skill in self.skills if skill.name == name), None)

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(skill.name for skill in self.skills)

    @property
    def restricted(self) -> tuple[Skill, ...]:
        """The skills this set gates, in load order — what the app declares to the scope catalog."""
        return tuple(skill for skill in self.skills if skill.restricted)

    def permitted(self, scopes: Collection[str] | None) -> SkillSet:
        """The subset this caller may see — every open skill, plus the restricted ones they hold.

        Answers ``self`` unchanged when nothing is restricted, which is the overwhelmingly common
        case and the one that must cost nothing: this runs in series before the first token of every
        turn.

        ``None`` — nobody answered, because no extension decides scopes here — sees the open skills
        alone, which is the fail-closed direction and matches what the connections gate does with the
        same answer.
        """
        if not any(skill.restricted for skill in self.skills):
            return self
        held = frozenset(scopes or ())
        allowed = tuple(skill for skill in self.skills if not skill.restricted or skill_scope(skill.name) in held)
        return SkillSet(root=self.root, skills=allowed, errors=self.errors)

    def __bool__(self) -> bool:
        return bool(self.skills)


def _read_bundle_dir(directory: Path) -> dict[str, bytes]:
    """Every regular file under one skill directory, relative path -> bytes.

    Dotted and ``__``-prefixed entries (``.git``, ``__pycache__``) are not part of a bundle and
    are passed over. Sizes are checked before a file is read, so a runaway file is refused for
    its size rather than read whole first.
    """
    files: dict[str, bytes] = {}
    total = 0
    for path in sorted(directory.rglob("*")):
        rel_parts = path.relative_to(directory).parts
        if any(part.startswith((".", "__")) for part in rel_parts):
            continue
        if not path.is_file():
            continue
        size = path.stat().st_size
        if rel_parts == (SKILL_FILE,) and size > _MAX_SKILL_FILE_BYTES:
            raise SkillError(
                f"{path}: is {size} bytes on disk, more than any valid skill can be ({_MAX_SKILL_FILE_BYTES}) — "
                f"not read; the body limit is {MAX_BODY_BYTES} bytes"
            )
        total += size
        if total > MAX_BUNDLE_BYTES:
            raise SkillError(f"{directory}: the bundle is over {MAX_BUNDLE_BYTES} bytes on disk — not read")
        if len(files) >= MAX_BUNDLE_FILES:
            raise SkillError(f"{directory}: more than {MAX_BUNDLE_FILES} files — not read")
        files["/".join(rel_parts)] = path.read_bytes()
    return files


def load_skills(root: Path | None) -> SkillSet:
    """Load every bundle under ``root``, collecting failures instead of raising on the first one.

    A directory that holds no ``SKILL.md`` is an error, not a silent skip: the only reason for one
    to sit here is a misplaced or misspelled file, and skipping it means a skill the author
    believes is live simply is not.
    """
    if root is None:
        return SkillSet()
    root = Path(root).expanduser()
    if not root.is_dir():
        problem = "is not a directory" if root.exists() else "does not exist"
        return SkillSet(root=root, errors=(f"{root}: skills directory {problem}",))

    skills: list[Skill] = []
    errors: list[str] = []
    try:
        entries = sorted(root.iterdir())
    except OSError as exc:
        return SkillSet(root=root, errors=(f"{root}: skills directory cannot be listed ({exc})",))

    for entry in entries:
        if not entry.is_dir() or entry.name.startswith((".", "__")):
            continue
        if not NAME_RE.fullmatch(entry.name):
            errors.append(
                f"{entry}: {entry.name!r} is not a usable skill name — lower-case letters, digits, "
                "`_` and `-`, starting and ending with a letter or digit, at most 64 characters"
            )
            continue
        try:
            files = _read_bundle_dir(entry)
            # The listing decides, not ``is_file()``: on a case-insensitive filesystem a
            # ``skill.md`` answers to ``SKILL.md``, and the same tree would then load on one
            # developer's machine and be one skill short in the Linux container.
            if SKILL_FILE not in files:
                present = ", ".join(sorted(files)) or "nothing"
                errors.append(f"{entry}: no {SKILL_FILE} — a skill is a directory holding that file (found: {present})")
                continue
            skills.append(Skill(parse_bundle(entry.name, files, source=str(entry)), entry / SKILL_FILE))
        except SkillError as exc:
            errors.append(str(exc))
        except OSError as exc:
            errors.append(f"{entry}: cannot be read ({exc})")
    return SkillSet(root=root, skills=tuple(skills), errors=tuple(errors))


__all__ = [
    "MAX_BODY_BYTES",
    "MAX_DESCRIPTION_CHARS",
    "Skill",
    "SkillError",
    "SkillSet",
    "load_skills",
    "parse_skill",
    "skill_scope",
]
