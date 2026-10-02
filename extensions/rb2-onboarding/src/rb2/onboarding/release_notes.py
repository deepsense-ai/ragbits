"""Release notes for the widget's *What's new* (ADR 0149).

An application keeps one Markdown file per release in a directory it names with
``rb2.onboarding.register(app, release_notes=...)``: ``YYYY-MM-DD.md`` or
``YYYY-MM-DD-some-slug.md``, optionally opening with a ``title:`` frontmatter block. The newest
released file is the one shown — an ISO date sorts as text — and its stem is the id the widget
remembers as seen. A note dated in the future is written ahead of its release and waits for it.

Strict when the directory is set (a misnamed file or an impossible date fails the app at startup,
where its author sees it) and lenient when serving (a file that went bad since is logged and
skipped, and the newest good note is shown instead).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path

logger = logging.getLogger(__name__)

_NAME = re.compile(r"(?P<date>\d{4}-\d{2}-\d{2})(?:-(?P<slug>[a-z0-9]+(?:-[a-z0-9]+)*))?")


@dataclass(frozen=True)
class ReleaseNote:
    id: str
    title: str
    markdown: str

    def to_payload(self) -> dict[str, str]:
        return {"id": self.id, "title": self.title, "markdown": self.markdown}


def _candidates(directory: Path) -> list[Path]:
    """Every Markdown file in the directory — each one must be a release."""
    return list(directory.glob("*.md"))


def _release_date(stem: str) -> date:
    """The release date a file name states, or ``ValueError`` for a name or date that is wrong."""
    if not (match := _NAME.fullmatch(stem)):
        raise ValueError(f"{stem}.md is not named YYYY-MM-DD[-slug].md")
    return date.fromisoformat(match["date"])


def _split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """``title: ...`` lines between two ``---`` fences at the top, and the Markdown after them.
    Line endings are normalised first, so a note saved on Windows reads the same."""
    text = text.replace("\r\n", "\n")
    if not text.startswith("---\n"):
        return {}, text
    header, fence, body = text[4:].partition("\n---\n")
    if not fence:
        raise ValueError("the frontmatter opened with --- is never closed")
    fields: dict[str, str] = {}
    for line in header.splitlines():
        if not line.strip():
            continue
        key, colon, value = line.partition(":")
        if not colon:
            raise ValueError(f"frontmatter line {line!r} is not `key: value`")
        fields[key.strip()] = _unquote(value.strip())
    return fields, body.lstrip("\n")


def _unquote(value: str) -> str:
    """A value wrapped in matching quotes, the way YAML frontmatter is usually written
    (`title: "What's new: hotels"`), reads as what is inside them."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def read_release_note(path: Path) -> ReleaseNote:
    stem = path.stem
    released = _release_date(stem)
    fields, markdown = _split_frontmatter(path.read_text(encoding="utf-8"))
    slug = _NAME.fullmatch(stem)["slug"]  # type: ignore[index]  # _release_date matched it
    fallback = slug.replace("-", " ").capitalize() if slug else f"Release of {released.isoformat()}"
    return ReleaseNote(id=stem, title=fields.get("title") or fallback, markdown=markdown)


def check_release_notes(directory: Path) -> None:
    """Refuse a directory the widget would silently misread: missing, a misnamed file, an impossible
    date, or frontmatter that does not parse. Every problem is named at once."""
    if not directory.is_dir():
        raise ValueError(f"release notes directory {directory} does not exist")
    problems: list[str] = []
    for path in sorted(_candidates(directory)):
        try:
            read_release_note(path)
        except (ValueError, OSError) as error:
            problems.append(f"{path.name}: {error}")
    if problems:
        raise ValueError("release notes are malformed:\n  " + "\n  ".join(problems))


def _released(path: Path, today: date) -> bool:
    """Whether a file names a real date that has come — an impossible one added since startup, or
    a note written ahead of its release, is not a candidate."""
    try:
        return _release_date(path.stem) <= today
    except ValueError:
        return False


def latest_release_note(directory: Path, today: Callable[[], date] = date.today) -> ReleaseNote | None:
    """The newest released note that reads, or ``None`` when there is none. A file that went bad
    since startup is logged and skipped, so one broken file never hides the note before it."""
    now = today()
    for path in sorted((p for p in _candidates(directory) if _released(p, now)), key=lambda p: p.stem, reverse=True):
        try:
            return read_release_note(path)
        except (ValueError, OSError):
            logger.exception("release note %s could not be read; showing the one before it", path.name)
    return None
