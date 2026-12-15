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

A package that compiles native code (``rb2-db``, built with maturin) is the exception to building on
the host: its wheel is tagged for whatever built it — macOS on a Mac, the runner's glibc on CI — and
the image is Linux. Its wheel is built from its sdist in a container instead, for the image's
platform, by the ``linux-wheel.Dockerfile`` beside its ``pyproject.toml``. ``--platform`` must match
the ``docker buildx build --platform`` of the image; it defaults to the Docker daemon's own, which is
also what that build defaults to.

Stdlib only, like the other checks in this directory — bar the TOML reader, which is stdlib from 3.11
and comes from the project environment below that. Run as
``uv run python bin/build_agent_wheelhouse.py <out-dir> [--platform linux/amd64]``.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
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
#: What a native package ships beside its pyproject.toml to build its wheel for a Linux image.
LINUX_WHEEL_DOCKERFILE = "linux-wheel.Dockerfile"
#: The image platforms a native wheel is built for, and the CPU its wheel's platform tag names.
ARCHES = {"linux/amd64": "x86_64", "linux/arm64": "aarch64"}


class WheelhouseError(Exception):
    """A wheelhouse that cannot be built as asked; the message says why."""


def _members() -> Iterator[tuple[Path, dict]]:
    """Every first-party package directory with its parsed ``pyproject.toml``.

    Found through the root workspace's own ``members`` globs rather than a list of directories kept
    here: that is where "first-party" is defined, and a package in a tier this file had not heard of
    would otherwise be read as third-party and quietly left out of the wheelhouse.
    """
    root = tomllib.loads((ROOT / "pyproject.toml").read_text())
    for pattern in root["tool"]["uv"]["workspace"]["members"]:
        for package in sorted(ROOT.glob(pattern)):
            pyproject = package / "pyproject.toml"
            if pyproject.is_file():
                yield package, tomllib.loads(pyproject.read_text())


def first_party() -> dict[str, list[str]]:
    """Every first-party distribution, mapped to the names it declares as dependencies."""
    found: dict[str, list[str]] = {}
    for _, pyproject in _members():
        project = pyproject["project"]
        found[project["name"]] = [_name(r) for r in project.get("dependencies", [])]
    return found


def native_packages() -> dict[str, Path]:
    """The first-party distributions that compile native code, mapped to their directory.

    Derived from the build backend rather than listed, for the same reason the wheelhouse is: a second
    maturin package would otherwise be built on the host and reach the image tagged for macOS.
    """
    return {
        pyproject["project"]["name"]: package
        for package, pyproject in _members()
        if pyproject.get("build-system", {}).get("build-backend") == "maturin"
    }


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


def docker_platform() -> str:
    """The Docker daemon's own platform: what an image build without ``--platform`` produces."""
    try:
        reported = subprocess.run(
            ["docker", "version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as error:
        detail = getattr(error, "stderr", None) or error
        raise WheelhouseError(
            f"native wheels for the image are built in a container, which needs a running Docker with buildx: {detail}"
        ) from error
    if reported not in ARCHES:
        raise WheelhouseError(
            f"the Docker daemon reports {reported!r}; pass --platform with one of {', '.join(sorted(ARCHES))}"
        )
    return reported


def build_linux_wheel(package: str, directory: Path, platform: str, out: Path) -> Path:
    """Build ``package``'s wheel for ``platform`` from its sdist, in a container, into ``out``."""
    dockerfile = directory / LINUX_WHEEL_DOCKERFILE
    if not dockerfile.is_file():
        raise WheelhouseError(
            f"{package} compiles native code, so its wheel for the image is built in a container from "
            f"{dockerfile.relative_to(ROOT)}, which does not exist"
        )
    with tempfile.TemporaryDirectory(prefix="wheelhouse-") as tmp:
        sdist, built = Path(tmp, "sdist"), Path(tmp, "wheel")
        subprocess.run(["uv", "build", "--sdist", "--package", package, "--out-dir", str(sdist)], cwd=ROOT, check=True)
        # The sdist directory is the whole build context: it travels through the Docker API, so this
        # works where the daemon cannot see the host's files (Colima, a remote builder).
        subprocess.run(
            [
                "docker",
                "buildx",
                "build",
                "--platform",
                platform,
                "-f",
                str(dockerfile),
                "--output",
                f"type=local,dest={built}",
                str(sdist),
            ],
            cwd=ROOT,
            check=True,
        )
        wheel = _the_linux_wheel(package, built, platform)
        return Path(shutil.move(str(wheel), str(out / wheel.name)))


def _the_linux_wheel(package: str, built: Path, platform: str) -> Path:
    """The one wheel the container left, refused unless it is tagged for the image's platform."""
    wheels = sorted(built.glob("*.whl"))
    arch = ARCHES[platform]
    tagged = re.compile(rf"^{re.escape(package.replace('-', '_'))}-[^-]+-.+-manylinux_2_28_{arch}\.whl$")
    if len(wheels) != 1 or not tagged.match(wheels[0].name):
        found = ", ".join(wheel.name for wheel in wheels) or "none"
        raise WheelhouseError(f"expected one manylinux_2_28_{arch} wheel of {package} for {platform}, got: {found}")
    return wheels[0]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog=Path(argv[0]).name, description=__doc__.splitlines()[0])
    parser.add_argument("out", type=Path, help="the wheelhouse directory")
    parser.add_argument(
        "--platform",
        choices=sorted(ARCHES),
        help="the image's platform, for native wheels (default: the Docker daemon's own)",
    )
    args = parser.parse_args(argv[1:])
    if unknown := foreign():
        print(
            f"{REQUIREMENTS.relative_to(ROOT)} names {', '.join(unknown)}, which no workspace member "
            "provides: the image would install it from PyPI instead of from this repository. "
            "Name the first-party distribution (the core is `rb2`).",
            file=sys.stderr,
        )
        return 1
    packages = wheelhouse_packages()
    native = {name: path for name, path in native_packages().items() if name in packages}
    try:
        # Before anything is built: a missing Docker should not cost a round of wheel builds first.
        platform = args.platform or (docker_platform() if native else None)
    except WheelhouseError as error:
        print(f"wheelhouse: {error}", file=sys.stderr)
        return 1
    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    # Only the wheels, not the directory: the wheelhouse's own `.gitignore` is an untracked `*`
    # and the sole reason built wheels stay out of `git status`, so removing the directory to clean it
    # quietly un-ignores everything the next build puts back.
    for stale in out.glob("*.whl"):
        stale.unlink()
    print(f"wheelhouse: {', '.join(packages)} -> {out}")
    for package in packages:
        if package not in native:
            subprocess.run(
                ["uv", "build", "--wheel", "--package", package, "--out-dir", str(out)],
                cwd=ROOT,
                check=True,
            )
            continue
        print(f"wheelhouse: {package} is native; building its wheel for {platform} in a container")
        try:
            build_linux_wheel(package, native[package], platform, out)
        except WheelhouseError as error:
            print(f"wheelhouse: {error}", file=sys.stderr)
            return 1
        except subprocess.CalledProcessError as error:
            print(
                f"wheelhouse: building {package}'s Linux wheel failed ({' '.join(error.cmd[:3])} exited "
                f"{error.returncode}); its output above says why",
                file=sys.stderr,
            )
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
