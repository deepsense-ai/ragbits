#!/usr/bin/env python3
"""Check the documentation tree's references: relative markdown links, `ADR NNNN` mentions, `@nb/`.

Replaces the retired `noboard upkeep check-refs`. Walks every tracked text file, and fails when

- a relative markdown link (in a tracked ``.md`` file, outside code) resolves to no file or directory,
- an ``ADR NNNN`` mention (in any tracked source or markdown file) names a number with no
  ``docs/adr/NNNN-*.md`` (or, for the records kept from before the docs rebuild,
  ``docs.old/adr/NNNN-*.md``) behind it,
- an ``@nb/`` reference survives outside the migration's frozen working notes,
- two records across ``docs/adr/`` and ``docs.old/adr/`` share one number (a bare ``ADR NNNN`` would name either).

Stdlib only; run as ``mise run docs:check`` or ``python3 bin/check_docs_refs.py``.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ADR_DIR = ROOT / "docs" / "adr"
# The decision record from before the docs rebuild: its numbers stay valid and are never reused.
OLD_ADR_DIR = ROOT / "docs.old" / "adr"
ADR_DIRS = (ADR_DIR, OLD_ADR_DIR)

# The migration's working notes cite the old noboard numbering and notation on purpose.
HISTORICAL = ("docs.old/migration/", "docs.old/research/", "docs.old/adr/inventory.md")
SOURCE_SUFFIXES = {".py", ".rs", ".ts", ".tsx", ".js", ".toml", ".yml", ".yaml", ".md", ".html"}

LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
FENCE = re.compile(r"^(```|~~~).*?^\1", re.MULTILINE | re.DOTALL)
CODE_SPAN = re.compile(r"`[^`\n]*`")
ADR_MENTION = re.compile(r"\bADR (\d{4})\b")
NB_REF = re.compile(r"@nb/")


def tracked_files() -> list[Path]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout
    return [ROOT / p for p in out.decode().split("\0") if p]


def _records(adr_dirs: Path | tuple[Path, ...]) -> list[Path]:
    dirs = (adr_dirs,) if isinstance(adr_dirs, Path) else adr_dirs
    return sorted(p for d in dirs for p in d.glob("[0-9][0-9][0-9][0-9]-*.md"))


def adr_numbers(adr_dirs: Path | tuple[Path, ...] = ADR_DIRS) -> set[str]:
    return {p.name[:4] for p in _records(adr_dirs)}


def check_unique_adr_numbers(adr_dirs: Path | tuple[Path, ...] = ADR_DIRS) -> list[str]:
    by_number: dict[str, list[str]] = {}
    for p in _records(adr_dirs):
        by_number.setdefault(p.name[:4], []).append(p.name)
    return [
        f"docs/adr/: ADR {number} is taken by {len(names)} records: {', '.join(names)}"
        for number, names in sorted(by_number.items())
        if len(names) > 1
    ]


def is_historical(path: Path) -> bool:
    rel = path.relative_to(ROOT).as_posix()
    return any(rel == h or rel.startswith(h) for h in HISTORICAL)


def check_links(path: Path, text: str) -> list[str]:
    problems = []
    for target in LINK.findall(CODE_SPAN.sub("", FENCE.sub("", text))):
        if re.match(r"^[a-z][a-z0-9+.-]*:", target) or target.startswith("#"):
            continue  # URL with a scheme, or an in-page anchor
        file_part = target.split("#", 1)[0]
        if not file_part:
            continue
        if file_part.startswith("/"):
            resolved = ROOT / file_part.lstrip("/")
        else:
            resolved = (path.parent / file_part).resolve()
        if not resolved.exists():
            problems.append(f"{path.relative_to(ROOT)}: link `{target}` resolves to nothing")
    return problems


def check_adr_mentions(path: Path, text: str, known: set[str]) -> list[str]:
    seen = set()
    problems = []
    for number in ADR_MENTION.findall(text):
        if number not in known and number not in seen:
            seen.add(number)
            problems.append(f"{path.relative_to(ROOT)}: `ADR {number}` has no record in docs/adr/ or docs.old/adr/")
    return problems


def check_nb(path: Path, text: str) -> list[str]:
    if NB_REF.search(text):
        return [f"{path.relative_to(ROOT)}: `@nb/` reference survives (the notation is retired)"]
    return []


def main() -> int:
    known = adr_numbers()
    problems: list[str] = check_unique_adr_numbers()
    me = Path(__file__).resolve()
    for path in tracked_files():
        if path.suffix not in SOURCE_SUFFIXES or path == me or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if path.suffix == ".md":
            problems += check_links(path, text)
        if is_historical(path):
            continue
        problems += check_adr_mentions(path, text, known)
        problems += check_nb(path, text)
    for line in problems:
        print(line)
    print(f"{len(problems)} problem(s); {len(known)} ADRs on record", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
