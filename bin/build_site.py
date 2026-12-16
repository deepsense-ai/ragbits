#!/usr/bin/env python3
"""Assemble what `install.sh` and `ragbits init` fetch from the website.

`bin/serve_website.py` serves `website/` and, beside it, this directory (default `dist/site/public`):

    cli/ragbits-<os>-<arch>            the launcher binaries (--cli)
    chat/chat.tar.gz                 the prebuilt chat UI (--chat)
    wheels/*.whl                     every distribution (--wheels)
    simple/<name>/index.html         a PEP 503 index over wheels/, what uv resolves against
    extensions.json                  the catalog the ragbits-install-extension skill reads

Nothing here builds a binary, a wheel or the chat UI; it assembles what it is given.
`mise run site:build` builds this host's share of them and calls it.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import shutil
import sys
import tarfile
from pathlib import Path

try:  # 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib

REPO = Path(__file__).resolve().parents[1]

#: The platforms `install.sh` asks for, `<os>-<arch>` as its `platform()` spells them.
PLATFORMS = ("linux-x86_64", "linux-aarch64", "macos-x86_64", "macos-aarch64")

#: What a distribution is, by where it lives in the repo. Order matters: first match wins.
KINDS = (
    ("core/", "core"),
    ("adapters/", "adapter"),
    ("channels/", "channel"),
    ("launcher/provider-", "provider"),
    ("extensions/", "extension"),
)


def normalize(name: str) -> str:
    """PEP 503 normalized project name."""
    return re.sub(r"[-_.]+", "-", name).lower()


def workspace_projects() -> dict[str, tuple[Path, dict]]:
    """Every workspace member's normalized name → (directory, [project] table)."""
    members = tomllib.loads((REPO / "pyproject.toml").read_text())["tool"]["uv"]["workspace"]["members"]
    found: dict[str, tuple[Path, dict]] = {}
    for pattern in members:
        for pyproject in sorted(REPO.glob(f"{pattern}/pyproject.toml")):
            project = tomllib.loads(pyproject.read_text()).get("project")
            if project:
                found[normalize(project["name"])] = (pyproject.parent, project)
    return found


def kind_of(directory: Path) -> str:
    relative = directory.relative_to(REPO).as_posix() + "/"
    return next((kind for prefix, kind in KINDS if relative.startswith(prefix)), "extension")


def wheel_project(wheel: Path) -> str:
    return normalize(wheel.name.split("-", 1)[0])


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def page(title: str, links: list[tuple[str, str]]) -> str:
    anchors = "\n".join(f'    <a href="{html.escape(href)}">{html.escape(text)}</a><br>' for href, text in links)
    return (
        '<!DOCTYPE html>\n<html>\n  <head><meta name="pypi:repository-version" content="1.0">'
        f"<title>{html.escape(title)}</title></head>\n  <body>\n{anchors}\n  </body>\n</html>\n"
    )


def write_index(public: Path, wheels: list[Path]) -> dict[str, list[Path]]:
    """Copy the wheels and write `simple/` over them. Returns project → its wheels."""
    (public / "wheels").mkdir(parents=True)
    by_project: dict[str, list[Path]] = {}
    for wheel in sorted(wheels):
        shutil.copy2(wheel, public / "wheels" / wheel.name)
        by_project.setdefault(wheel_project(wheel), []).append(public / "wheels" / wheel.name)
    simple = public / "simple"
    simple.mkdir()
    (simple / "index.html").write_text(page("Simple index", [(f"{name}/", name) for name in sorted(by_project)]))
    for name, files in by_project.items():
        (simple / name).mkdir()
        links = [(f"../../wheels/{f.name}#sha256={sha256(f)}", f.name) for f in files]
        (simple / name / "index.html").write_text(page(f"Links for {name}", links))
    return by_project


def catalog(by_project: dict[str, list[Path]]) -> list[dict]:
    projects = workspace_projects()
    entries = []
    for name in sorted(by_project):
        if name not in projects:
            continue
        directory, project = projects[name]
        package = min(directory.glob("*/rb2/**/__init__.py"), key=lambda path: len(path.parts))
        module = ".".join(package.parent.relative_to(directory).parts[1:])
        entries.append(
            {
                "name": project["name"],
                "module": module,
                "kind": kind_of(directory),
                "version": project.get("version", ""),
                "description": project.get("description", ""),
            }
        )
    return entries


def build(out: Path, cli: Path | None, wheels: Path | None, chat: Path | None, strict: bool) -> None:
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    missing: list[str] = []

    (out / "cli").mkdir()
    for platform in PLATFORMS:
        binary = cli / f"ragbits-{platform}" if cli else None
        if binary and binary.is_file():
            shutil.copy2(binary, out / "cli" / binary.name)
            (out / "cli" / binary.name).chmod(0o755)
        else:
            missing.append(f"cli/ragbits-{platform}")

    found = sorted(wheels.glob("*.whl")) if wheels else []
    if not found:
        missing.append("wheels/*.whl")
    by_project = write_index(out, found)
    listing = json.dumps({"extensions": catalog(by_project)}, indent=2, ensure_ascii=False)
    (out / "extensions.json").write_text(listing + "\n")

    (out / "chat").mkdir()
    if chat and (chat / "index.html").is_file():
        with tarfile.open(out / "chat" / "chat.tar.gz", "w:gz") as tar:
            for path in sorted(chat.rglob("*")):
                tar.add(path, arcname=path.relative_to(chat).as_posix(), recursive=False)
    else:
        missing.append("chat/chat.tar.gz")

    print(f"installer artifacts → {out} ({len(found)} wheels, {len(by_project)} projects)")
    if missing:
        message = "missing: " + ", ".join(missing)
        if strict:
            sys.exit(f"error: {message}")
        print(f"warning: {message} (`install.sh` on another platform will fail)", file=sys.stderr)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=REPO / "dist/site/public")
    parser.add_argument("--cli", type=Path, help="directory of ragbits-<os>-<arch> launcher binaries")
    parser.add_argument("--wheels", type=Path, help="directory of built wheels")
    parser.add_argument("--chat", type=Path, help="the built chat UI (a dist with index.html)")
    parser.add_argument(
        "--strict", action="store_true", help="fail when a platform binary, wheels or the chat UI is missing"
    )
    args = parser.parse_args()
    build(args.out, args.cli, args.wheels, args.chat, args.strict)


if __name__ == "__main__":
    main()
