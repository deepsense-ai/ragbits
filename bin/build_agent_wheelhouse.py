#!/usr/bin/env python3
"""Build the wheels the reference agent image installs from, into the directory given as an argument.

The image installs with ``--find-links <wheelhouse>`` against an index these distributions are not on
yet, so every first-party package the reference agent's ``requirements.txt``
(``launcher/ragbits/assets/agent-image/reference/``) needs has to be *in* that
directory or the build fails with "no versions of ...". Which packages those are was written out four
times — twice in ``mise.toml``, once in CI, once in the image's README — and the four copies had
drifted into carrying a wheel nothing installs.

So it is derived rather than written: the names in ``requirements.txt`` that are first-party, closed
over their own first-party dependencies. Adding an extension to ``requirements.txt`` is then the whole
change, which is what that README already promises.

Stdlib only, like the other checks in this directory — bar the TOML reader, which is stdlib from 3.11
and comes from the project environment below that. Run as
``uv run python bin/build_agent_wheelhouse.py <out-dir>``.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

try:  # 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - 3.10, which this project still supports
    import tomli as tomllib

ROOT = Path(__file__).resolve().parent.parent
REQUIREMENTS = ROOT / "launcher" / "ragbits" / "assets" / "agent-image" / "reference" / "requirements.txt"
#: `name`, `name[extra]`, `name>=1.2`, `name ; marker` — all of which requirements.txt and a
#: `[project] dependencies` entry may spell.
NAME = re.compile(r"^[A-Za-z0-9._-]+")


def first_party() -> dict[str, list[str]]:
    """Every first-party distribution, mapped to the names it declares as dependencies.

    Found through the root workspace's own ``members`` globs rather than a list of directories kept
    here: that is where "first-party" is defined, and a package in a tier this file had not heard of
    would otherwise be read as third-party and quietly left out of the wheelhouse.
    """
    root = tomllib.loads((ROOT / "pyproject.toml").read_text())
    members = root["tool"]["uv"]["workspace"]["members"]
    found: dict[str, list[str]] = {}
    for pattern in members:
        for package in sorted(ROOT.glob(pattern)):
            pyproject = package / "pyproject.toml"
            if not pyproject.is_file():
                continue
            project = tomllib.loads(pyproject.read_text())["project"]
            found[project["name"]] = [_name(r) for r in project.get("dependencies", [])]
    return found


def _name(requirement: str) -> str:
    match = NAME.match(requirement.strip())
    return match.group(0) if match else ""


def requested() -> list[str]:
    """The distributions requirements.txt asks for, in the order it asks."""
    lines = REQUIREMENTS.read_text().splitlines()
    return [_name(line) for line in lines if line.strip() and not line.lstrip().startswith("#")]


def foreign() -> list[str]:
    """The names requirements.txt asks for that are not first-party distributions.

    There should be none. The image installs with ``--find-links``, which *adds* the wheelhouse to
    the index rather than replacing it, so a name with no wheel here is not an error: it is fetched
    from PyPI. A first-party package that was renamed and left behind in requirements.txt therefore
    builds an image around somebody else's distribution of the old name, silently."""
    packages = first_party()
    return [name for name in requested() if name not in packages]


def wheelhouse_packages() -> list[str]:
    """What the image needs a wheel for: the first-party names requirements.txt asks for, plus the
    first-party packages those depend on (``rb2`` brings ``rb2-db``, which is not asked for by
    name). Sorted, so two runs build the same directory."""
    packages = first_party()
    closed: set[str] = set()
    pending = [name for name in requested() if name in packages]
    while pending:
        name = pending.pop()
        if name in closed:
            continue
        closed.add(name)
        pending.extend(dep for dep in packages[name] if dep in packages)
    return sorted(closed)


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(f"usage: {Path(argv[0]).name} <out-dir>", file=sys.stderr)
        return 2
    if unknown := foreign():
        print(
            f"{REQUIREMENTS.relative_to(ROOT)} names {', '.join(unknown)}, which no workspace member "
            "provides: the image would install it from PyPI instead of from this repository. "
            "Name the first-party distribution (the core is `rb2`).",
            file=sys.stderr,
        )
        return 1
    out = Path(argv[1])
    out.mkdir(parents=True, exist_ok=True)
    # Only the wheels, not the directory: the wheelhouse's own `.gitignore` is an untracked `*`
    # and the sole reason built wheels stay out of `git status`, so removing the directory to clean it
    # quietly un-ignores everything the next build puts back.
    for stale in out.glob("*.whl"):
        stale.unlink()
    packages = wheelhouse_packages()
    print(f"wheelhouse: {', '.join(packages)} -> {out}")
    for package in packages:
        subprocess.run(
            ["uv", "build", "--wheel", "--package", package, "--out-dir", str(out)],
            cwd=ROOT,
            check=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
