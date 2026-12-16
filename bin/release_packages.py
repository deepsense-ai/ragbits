"""Build the portable distributions, or check a complete PyPI upload against the workspace."""

from __future__ import annotations

import argparse
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from zipfile import ZipFile

from build_site import workspace_projects
from packaging.utils import parse_sdist_filename, parse_wheel_filename
from packaging.version import Version

ARCHES = ("x86_64", "aarch64")
PLATFORMS = {f"{libc}_{arch}" for libc in ("manylinux_2_28", "musllinux_1_2") for arch in ARCHES}
PLATFORMS.update({"macosx_x86_64", "macosx_arm64"})


def build(output: Path) -> None:
    def distribution(name: str) -> None:
        # The six native wheels are built separately. Never compile a throwaway host wheel.
        flags = ["--sdist"] if name == "rb2-db" else []
        subprocess.run(["uv", "build", "--package", name, "--out-dir", str(output), *flags], check=True)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(distribution, workspace_projects()))


def wheel_kind(path: Path) -> tuple[str, Version, str]:
    name, version, build_tag, tags = parse_wheel_filename(path.name)
    if build_tag:
        raise ValueError(f"Unexpected wheel build number in {path}")
    if name != "rb2-db" and str(next(iter(tags))) == "py3-none-any" and len(tags) == 1:
        return name, version, "portable"
    for tag in tags:
        if (tag.interpreter, tag.abi) != ("cp310", "abi3"):
            continue
        platform = tag.platform
        if platform.startswith("macosx_"):
            platform = "macosx_" + platform.split("_", 3)[-1]
        if platform in PLATFORMS:
            return name, version, platform
    raise ValueError(f"Unexpected wheel tags in {path}")


def check(output: Path, tag: str | None = None, *, wheels_only: bool = False) -> None:
    expected: Counter = Counter()
    projects = workspace_projects()
    for name, (_, project) in projects.items():
        version = Version(project["version"])
        if tag and tag != f"v{version}":
            raise ValueError(f"{tag} does not match {name} v{version}")
        if not wheels_only:
            expected[name, version, "source"] += 1
        for kind in PLATFORMS if name == "rb2-db" else {"portable"}:
            expected[name, version, kind] += 1

    actual: Counter = Counter()
    for path in output.iterdir():
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"Unexpected entry {path}")
        if path.suffix == ".whl":
            kind = wheel_kind(path)
            actual[kind] += 1
            if kind[2] == "portable" and kind[0] in projects:
                directory = projects[kind[0]][0]
                for package in directory.glob("src/rb2/*/ui/package.json"):
                    runtime = package.parent.relative_to(directory / "src").as_posix() + "/dist/runtime"
                    with ZipFile(path) as wheel:
                        for asset in ("manifest.json", "index.js"):
                            if f"{runtime}/{asset}" not in wheel.namelist():
                                raise ValueError(f"{path} lacks {asset}. Run npm run build:runtime in channels/web.")
        else:
            actual[(*parse_sdist_filename(path.name), "source")] += 1
    if not expected or actual != expected:
        raise ValueError(f"Missing: {expected - actual}\nUnexpected: {actual - expected}")
    print(f"Verified {actual.total()} distributions in {output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["build", "check"])
    parser.add_argument("output", type=Path)
    parser.add_argument("--tag")
    args = parser.parse_args()
    if args.command == "build":
        build(args.output)
    else:
        check(args.output, args.tag)
