"""Skills as files on disk: discovery, parsing and lookup.

A **skill** is a directory holding one ``SKILL.md``: YAML frontmatter carrying the ``description``
the model chooses on, and a markdown body carrying the procedure itself. The
directory name is the skill's identity — it is what the model passes to the read tool — and a
``name`` in the frontmatter, when present, must agree with it.

    skills/
      refund_policy/
        SKILL.md          # --- name: refund_policy / description: ... --- + the body

Everything here is pure: a directory in, a :class:`SkillSet` out. A malformed skill never
raises past :func:`load_skills` — it lands in :attr:`SkillSet.errors`, which the extension
turns into a boot failure naming every problem at once, rather than a turn that quietly serves a
menu one entry short.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

#: The one file a skill directory must hold. Spelled upper-case, as Anthropic's Agent Skills do;
#: a differently-cased file is reported rather than picked up, because a case-insensitive
#: filesystem (macOS) would accept what Linux then silently ignores.
SKILL_FILE = "SKILL.md"

#: Ceiling on one skill's body. A body is read whole into the model's context by the read tool, so
#: an accidentally huge file is a context blow-up (and a bill) discovered mid-conversation. The
#: limit is generous for prose — roughly 15 000 words — and refuses at boot, where it is cheap.
MAX_BODY_BYTES = 64 * 1024

#: Ceiling on one skill's description, in characters, after whitespace is collapsed. The stricter
#: of the two limits, because it guards the more expensive field: a body enters the context only on
#: the turns the model asks for it, a description is a line in the system prompt of *every* turn of
#: every conversation. The figure is the one Anthropic's Agent Skills spec uses for the same field.
MAX_DESCRIPTION_CHARS = 1024

#: What a skill may be called. It travels as a tool argument and as a directory name, so it is kept
#: to the intersection: lower-case, digits, ``_`` and ``-``, no leading or trailing separator.
_NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?\Z")

#: ``---\n<yaml>\n---\n<body>`` — the frontmatter convention, matched whole so a file missing the
#: closing fence is an error rather than a body silently parsed as metadata. The meta group is
#: optional so an empty block (``---\n---``) still matches and is refused for what it actually
#: lacks — a description — rather than for "no frontmatter".
_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(?:(?P<meta>.*?)\r?\n)?---[ \t]*(?:\r?\n(?P<body>.*))?\Z", re.DOTALL)

#: The most bytes a ``SKILL.md`` can legitimately hold: the body cap, the description cap at four
#: bytes a character, and slack for the fences and a ``name:``. Checked with ``stat`` before the
#: file is read, so a runaway file is refused for its size rather than read whole first.
_MAX_FILE_BYTES = MAX_BODY_BYTES + MAX_DESCRIPTION_CHARS * 4 + 4096


class SkillError(ValueError):
    """One skill file could not be loaded. Carries the reason, phrased for whoever wrote the file."""


@dataclass(frozen=True)
class Skill:
    """One loaded skill: what the model selects on, and what it gets when it selects."""

    #: The directory name — the identity the read tool takes and the menu lists.
    name: str
    #: The one line the model chooses on. Required: a skill nobody can tell apart from another is
    #: worse than no skill, and this is the only text the model sees before it reads the body.
    description: str
    #: The markdown body, verbatim minus the frontmatter — what the read tool returns.
    body: str
    #: Where it was loaded from, for log lines and error messages.
    source: Path


def _yaml_reason(exc: yaml.YAMLError) -> str:
    """One line saying what PyYAML choked on, and where.

    ``str(exc)`` is four lines of quoted source with a caret under the offending column — fine at a
    prompt, unreadable inside a boot failure that lists every broken skill at once. The marked
    exceptions carry the same facts as fields, so the line and column survive the flattening.
    """
    problem = getattr(exc, "problem", None)
    mark = getattr(exc, "problem_mark", None)
    if problem and mark is not None:
        return f"line {mark.line + 1}, column {mark.column + 1}: {problem}"
    return " ".join(str(exc).split())


def parse_skill(text: str, *, name: str, source: Path) -> Skill:
    """Parse one ``SKILL.md``'s text into a :class:`Skill`, or raise :class:`SkillError`.

    ``name`` is the directory's name, which *is* the skill's identity; a ``name`` key in the
    frontmatter is optional and must agree with it. Two spellings of one identity would otherwise
    diverge the moment a directory is renamed, and the model would be told a name the read tool
    does not answer to.
    """
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        raise SkillError(
            f"{source}: no YAML frontmatter — a skill starts with a `---` line, `name:`/`description:`, "
            "then a closing `---` line, then the instructions"
        )
    try:
        meta = yaml.safe_load(match.group("meta") or "") or {}
    except yaml.YAMLError as exc:
        raise SkillError(f"{source}: frontmatter is not valid YAML ({_yaml_reason(exc)})") from exc
    if not isinstance(meta, dict):
        raise SkillError(f"{source}: frontmatter must be a mapping of keys to values, got {type(meta).__name__}")

    declared = meta.get("name")
    if declared is not None and not isinstance(declared, str):
        # YAML types a bare `2024` as an integer and a bare `yes` as a boolean, so a directory
        # called `2024` could never declare its own name. Asking for quotes is the honest answer;
        # coercing would paper over `name: yes` becoming True.
        raise SkillError(
            f'{source}: frontmatter `name` must be a string, got {type(declared).__name__} — quote it (name: "{name}")'
        )
    if declared is not None and declared != name:
        raise SkillError(
            f"{source}: frontmatter name {declared!r} does not match the directory name {name!r} — "
            "the directory name is the skill's identity; rename one of them"
        )

    description = meta.get("description")
    if not isinstance(description, str) or not description.strip():
        raise SkillError(
            f"{source}: `description` is missing or empty — it is the only text the model sees when "
            "it decides whether this skill applies"
        )
    # One line, whatever YAML shape it was written in: the menu renders it as `- name: description`,
    # and a block scalar's interior newlines would break the next skill off the list.
    description = " ".join(description.split())
    if len(description) > MAX_DESCRIPTION_CHARS:
        raise SkillError(
            f"{source}: the description is {len(description)} characters, over the "
            f"{MAX_DESCRIPTION_CHARS}-character limit — it is a line in every turn's prompt, so say when "
            "the skill applies and leave the rest to the body"
        )

    body = (match.group("body") or "").strip()
    if not body:
        raise SkillError(f"{source}: the skill has no body — the instructions go after the closing `---` line")
    if (size := len(body.encode("utf-8"))) > MAX_BODY_BYTES:
        raise SkillError(
            f"{source}: the body is {size} bytes, over the {MAX_BODY_BYTES}-byte limit — a skill is read "
            "whole into the model's context, so split it or shorten it"
        )
    return Skill(name=name, description=description, body=body, source=source)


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
        """The skill by that name, or ``None``. Linear by design: a set is a handful of files."""
        return next((skill for skill in self.skills if skill.name == name), None)

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(skill.name for skill in self.skills)

    def __bool__(self) -> bool:
        return bool(self.skills)


def load_skills(root: Path | None) -> SkillSet:
    """Load every skill under ``root``, collecting failures instead of raising on the first one.

    A directory that holds no ``SKILL.md`` is an error, not a silent skip: with bundled files out of
    scope, the only reason for one to sit here is a misplaced or misspelled file, and skipping it
    means a skill the author believes is live simply is not. Dotted and ``__``-prefixed directories
    (``.git``, ``__pycache__``) are not skills and are passed over.
    """
    if root is None:
        return SkillSet()
    root = Path(root).expanduser()
    if not root.is_dir():
        # Two different mistakes, and telling them apart is the difference between "you typed the
        # path wrong" and "you pointed at the SKILL.md instead of the directory holding it".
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
        if not _NAME_RE.fullmatch(entry.name):
            errors.append(
                f"{entry}: {entry.name!r} is not a usable skill name — lower-case letters, digits, "
                "`_` and `-`, starting and ending with a letter or digit, at most 64 characters"
            )
            continue
        try:
            present = sorted(child.name for child in entry.iterdir() if child.is_file())
        except OSError as exc:
            errors.append(f"{entry}: cannot be listed ({exc})")
            continue
        # Compared against the listing rather than asked with ``is_file()``: on a case-insensitive
        # filesystem (macOS) a ``skill.md`` answers to ``SKILL.md``, so the same tree would load on
        # one developer's machine and be one skill short in the Linux container.
        if SKILL_FILE not in present:
            errors.append(
                f"{entry}: no {SKILL_FILE} — a skill is a directory holding exactly that file "
                f"(found: {', '.join(present) or 'nothing'})"
            )
            continue
        skill_file = entry / SKILL_FILE
        try:
            if (on_disk := skill_file.stat().st_size) > _MAX_FILE_BYTES:
                errors.append(
                    f"{skill_file}: is {on_disk} bytes on disk, more than any valid skill can be "
                    f"({_MAX_FILE_BYTES}) — not read; the body limit is {MAX_BODY_BYTES} bytes"
                )
                continue
            # ``utf-8-sig``: a file saved with a byte-order mark (Windows editors do this) would
            # otherwise fail the ``\A---`` anchor and be refused as having no frontmatter at all.
            skills.append(parse_skill(skill_file.read_text(encoding="utf-8-sig"), name=entry.name, source=skill_file))
        except SkillError as exc:
            errors.append(str(exc))
        except UnicodeDecodeError as exc:
            errors.append(f"{skill_file}: is not UTF-8 text ({exc})")
        except OSError as exc:
            errors.append(f"{skill_file}: cannot be read ({exc})")
    return SkillSet(root=root, skills=tuple(skills), errors=tuple(errors))
