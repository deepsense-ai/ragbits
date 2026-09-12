"""Converting HostApp saved questions into user-only personal skills (decision 27).

A saved question was a title and a query a user asked often. As a skill it is the same two things
in the format's shape: the title is the ``description`` (what the slash menu shows), the query is
the body **verbatim** — not a character changed, because a query somebody tuned is the whole value
— and the two invocation flags make it *user-only*: the user picks it from the menu, the model
never chooses it on its own (decision 7: "imported saved questions remain user-only").

Repeatable and validated, by construction: every conversion goes through
:class:`~rb2.skills.service.SkillService`, so a bundle is parsed by the same code an upload is,
and importing the same export twice leaves existing skills untouched, including user edits.
The source is never touched — this module *reads* a JSON export and writes skills;
deleting the source table is nobody's job here.

The export is a JSON list of rows in the shape of ``ragbits_saved_questions`` after decryption
(the ``query`` column is encrypted at rest with the app's key, which only the app holds)::

    [{"id": "…", "user_email": "…", "title": "…", "query": "…", "position": 0, "created_at": "…"}]

The owner is ``user_email``, kept verbatim as the skill's ``user_id`` unless the caller maps it —
which identity the app's principals carry is the app's decision at integration time.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import sys
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .bundle import SKILL_FILE, SkillError, parse_bundle
from .service import SkillService
from .store import SkillAlreadyExists

#: The importer's mark on a converted skill, so a re-run recognises its own work and a listing can
#: say where a skill came from.
SOURCE_KIND = "hostapp-saved-question"

#: How many characters of the title go into the name; the id's tail keeps two same-titled
#: questions apart, and both together stay inside the 64-character name rule.
_NAME_TITLE_CHARS = 48


@dataclass(frozen=True)
class SavedQuestion:
    """One source row. ``id`` and ``created_at`` are strings as the export carries them."""

    id: str
    user_email: str
    title: str
    query: str
    position: int = 0
    created_at: str | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> SavedQuestion:
        missing = [key for key in ("id", "user_email", "title", "query") if not row.get(key)]
        if missing:
            raise SkillError(f"saved question {row.get('id', '?')!r}: missing {', '.join(missing)}")
        return cls(
            id=str(row["id"]),
            user_email=str(row["user_email"]),
            title=str(row["title"]),
            query=str(row["query"]),
            position=int(row.get("position") or 0),
            created_at=str(row["created_at"]) if row.get("created_at") else None,
        )


def skill_name_for(question: SavedQuestion) -> str:
    """A stable name from the title and the id: ``quarterly-numbers-3f9a1c2b``.

    The title slugged for the person reading the menu, eight hex characters of the id's digest
    for uniqueness — so the same question converts to the same name every run, and two questions
    with one title do not collide.
    """
    slug = unicodedata.normalize("NFKD", question.title).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", slug.lower()).strip("-")[:_NAME_TITLE_CHARS].strip("-") or "question"
    tail = hashlib.sha1(question.id.encode("utf-8")).hexdigest()[:8]
    return f"{slug}-{tail}"


def bundle_files_for(question: SavedQuestion, *, imported_at: str | None = None) -> dict[str, bytes]:
    """The one-file bundle a saved question becomes. The query is the body, byte for byte."""
    name = skill_name_for(question)
    description = " ".join(question.title.split())
    frontmatter: dict[str, Any] = {
        "name": name,
        "description": description,
        "user-invocable": True,
        "disable-model-invocation": True,
        "metadata": {
            "source": SOURCE_KIND,
            "saved_question_id": question.id,
            "position": question.position,
            **({"saved_at": question.created_at} if question.created_at else {}),
            **({"imported_at": imported_at} if imported_at else {}),
        },
    }
    header = yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True, width=10_000).rstrip("\n")
    return {SKILL_FILE: f"---\n{header}\n---\n{question.query}".encode()}


@dataclass
class ConversionReport:
    """What one run did, per question — the output of a repeatable import."""

    created: list[str] = field(default_factory=list)
    replaced: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)

    @property
    def summary(self) -> str:
        return (
            f"{len(self.created)} created, {len(self.replaced)} replaced, "
            f"{len(self.skipped)} skipped, {len(self.failed)} failed"
        )


def validate_conversion(question: SavedQuestion) -> str:
    """Parse the bundle a question would become and check the query survives verbatim; returns
    the skill name. The dry run is this, for every row, and nothing else."""
    files = bundle_files_for(question)
    name = skill_name_for(question)
    bundle = parse_bundle(name, files, source=f"saved question {question.id}")
    if bundle.body != question.query:
        raise SkillError(f"saved question {question.id}: the query did not survive conversion verbatim")
    if bundle.mode != "user":
        raise SkillError(f"saved question {question.id}: converted skill is not user-only")
    return name


async def convert_saved_questions(
    service: SkillService,
    tenant_id: str,
    questions: Iterable[SavedQuestion | Mapping[str, Any]],
    *,
    owner_for: Callable[[str], str] = lambda email: email,
    imported_at: str | None = None,
    dry_run: bool = False,
) -> ConversionReport:
    """Convert every question into its owner's user-only skill. Idempotent per question id.

    ``owner_for`` maps the source's ``user_email`` to the user id the skill is stored under.
    ``dry_run`` validates every row and writes nothing.
    """
    report = ConversionReport()
    for raw in questions:
        try:
            question = raw if isinstance(raw, SavedQuestion) else SavedQuestion.from_row(raw)
            name = validate_conversion(question)
            owner = owner_for(question.user_email)
            if not owner:
                raise SkillError("saved question owner could not be resolved")
            existing = await service.get(tenant_id, owner, name)
            if existing is not None:
                report.skipped.append(f"{owner}/{name}")
                continue
            if not dry_run:
                await service.import_files(
                    tenant_id,
                    owner,
                    name,
                    bundle_files_for(question, imported_at=imported_at),
                    source={"kind": SOURCE_KIND, "saved_question_id": question.id, "user_email": question.user_email},
                    replace_existing=False,
                )
            report.created.append(f"{owner}/{name}")
        except SkillAlreadyExists:
            report.skipped.append(f"{owner}/{name}")
        except (SkillError, ValueError) as exc:
            identity = (
                raw.id
                if isinstance(raw, SavedQuestion)
                else str(raw.get("id", "?"))
                if isinstance(raw, Mapping)
                else "?"
            )
            report.failed.append((identity, str(exc)))
    return report


def load_export(path: Path) -> list[SavedQuestion]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, Mapping) and "saved_questions" in data:
        data = data["saved_questions"]
    if not isinstance(data, list):
        raise SkillError(f"{path}: expected a JSON list of saved questions")
    return [SavedQuestion.from_row(row) for row in data]


def main(argv: list[str] | None = None) -> int:
    """``python -m rb2.skills.saved_questions --db PATH --tenant T EXPORT.json [--dry-run]``"""
    parser = argparse.ArgumentParser(
        prog="rb2.skills.saved_questions",
        description="Convert a HostApp saved-questions JSON export into user-only personal skills.",
    )
    parser.add_argument("export", type=Path, help="JSON export of ragbits_saved_questions (decrypted queries)")
    parser.add_argument("--db", required=True, type=Path, help="the agent server's redb file (server stopped)")
    parser.add_argument("--tenant", required=True, help="tenant id the skills are stored under")
    parser.add_argument(
        "--files-dir", type=Path, default=None, help="RAGBITS_SKILLS_FILES_DIR of the server, if it uses one"
    )
    parser.add_argument("--dry-run", action="store_true", help="validate every row, write nothing")
    args = parser.parse_args(argv)

    from datetime import datetime, timezone

    from rb2.core.files import DatabaseFileStorage, LocalDirectoryFileStorage
    from rb2.serve.schemas import installed_schemas
    from rb2.ext.record import installed_schemas

    questions = load_export(args.export)
    db = Database.open(args.db)
    try:
        apply_schemas(db, installed_schemas())
        files = LocalDirectoryFileStorage(args.files_dir) if args.files_dir else DatabaseFileStorage(db)
        report = asyncio.run(
            convert_saved_questions(
                SkillService(db, files),
                args.tenant,
                questions,
                imported_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                dry_run=args.dry_run,
            )
        )
    finally:
        db.close()
    prefix = "would " if args.dry_run else ""
    print(f"{prefix}{report.summary}")
    for name in report.created:
        print(f"  create  {name}")
    for name in report.replaced:
        print(f"  replace {name}")
    for name in report.skipped:
        print(f"  skip    {name}")
    for identity, reason in report.failed:
        print(f"  FAILED  {identity}: {reason}", file=sys.stderr)
    return 1 if report.failed else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())


__all__ = [
    "SOURCE_KIND",
    "ConversionReport",
    "SavedQuestion",
    "bundle_files_for",
    "convert_saved_questions",
    "load_export",
    "main",
    "skill_name_for",
    "validate_conversion",
]
