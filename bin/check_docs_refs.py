#!/usr/bin/env python3
"""Check the tree's markdown references: relative links, and the retired `@nb/` notation.

Walks every tracked text file, and fails when

- a relative markdown link (in a tracked ``.md`` file, outside code) resolves to no file or directory,
- an ``@nb/`` reference survives.

Stdlib only; run as ``mise run docs:check`` or ``python3 bin/check_docs_refs.py``.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HISTORICAL: tuple[str, ...] = ()
SOURCE_SUFFIXES = {".py", ".rs", ".ts", ".tsx", ".js", ".toml", ".yml", ".yaml", ".md", ".html"}

LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
FENCE = re.compile(r"^(```|~~~).*?^\1", re.MULTILINE | re.DOTALL)
CODE_SPAN = re.compile(r"`[^`\n]*`")
NB_REF = re.compile(r"@nb/")
WEBSITE_PAGES = ROOT / "website" / "pages"


def tracked_files() -> list[Path]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout
    return [ROOT / p for p in out.decode().split("\0") if p]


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
        elif path.parent == WEBSITE_PAGES:
            # A website page links to what the site serves: another page by its built name, or a
            # file under `website/` (`bin/build_website.py`); `/skills/` is the repository's.
            page = WEBSITE_PAGES / file_part
            if page.suffix == ".html" and (page.with_suffix(".md").exists() or page.exists()):
                continue
            # Built from `recipes/` (`bin/recipe_pages.py`): a page for people and one for coding agents.
            recipe = re.fullmatch(r"recipe-([a-z0-9-]+)\.(?:html|md)", file_part)
            if file_part == "recipes.md" or (recipe and (ROOT / "recipes" / recipe[1] / "page.md").is_file()):
                continue
            resolved = ROOT / file_part if file_part.startswith("skills/") else WEBSITE_PAGES.parent / file_part
        else:
            resolved = (path.parent / file_part).resolve()
        if not resolved.exists():
            problems.append(f"{path.relative_to(ROOT)}: link `{target}` resolves to nothing")
    return problems


def check_nb(path: Path, text: str) -> list[str]:
    if NB_REF.search(text):
        return [f"{path.relative_to(ROOT)}: `@nb/` reference survives (the notation is retired)"]
    return []


def main() -> int:
    problems: list[str] = []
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
        problems += check_nb(path, text)
    for line in problems:
        print(line)
    print(f"{len(problems)} problem(s)", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
