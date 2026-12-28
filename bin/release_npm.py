"""Check the smoke-tested npm archives and prepare a per-package release matrix."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import tarfile
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

# Each new public package needs its own npm trusted publisher before it joins this list.
PACKAGES = {
    "agui",
    "agui-react",
    "chat",
    "breakdown",
    "bugreports",
    "connections",
    "feedback",
    "files",
    "memory",
    "onboarding",
    "permissions",
    "pets",
    "search",
    "settings",
    "shares",
    "skills",
}


def release_version(version: str, tag: str) -> tuple[str, str]:
    if tag and tag != f"v{version}":
        raise ValueError(f"{tag} does not match v{version}")
    match = re.fullmatch(r"(2\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*))(?:rc(0|[1-9]\d*))?", version)
    if not match:
        raise ValueError(f"Expected a stable v2 version or release candidate, got {version}")
    base, rc = match.groups()
    if rc is None:
        return base, "latest"
    return f"{base}-rc.{rc}", "latest" if version == "2.0.0rc2" else "next"


def check_package(path: Path, name: str, version: str, scan: Path) -> None:
    seen = set()
    with tarfile.open(path, "r:gz") as archive:
        for member in archive:
            file = Path(member.name)
            if not member.isfile() or file in seen or ".." in file.parts or file.as_posix() != member.name:
                raise ValueError(f"{path}: unsafe or duplicate entry {member.name}")
            if member.name not in ("package/package.json", "package/README.md") and not (
                file.parts[:2] == ("package", "dist") and member.name.endswith((".js", ".js.map", ".d.ts", ".css"))
            ):
                raise ValueError(f"{path}: unexpected file {member.name}")
            seen.add(file)
            # Scan as plain text so archive and source map exclusions cannot hide shipped content.
            target = scan / (member.name + ".txt")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.extractfile(member).read())

    for required in ("package/package.json", "package/dist/index.js", "package/dist/index.d.ts"):
        if Path(required) not in seen:
            raise ValueError(f"{path}: missing {required}")
    # npm shows this file as the package page, and a published version cannot be corrected.
    readme = scan / "package/README.md.txt"
    if not readme.is_file() or not readme.read_text().strip():
        raise ValueError(f"{path}: missing or empty README.md")
    pkg = json.loads((scan / "package/package.json.txt").read_bytes())
    if pkg["name"] != f"@ragbits/{name}" or pkg["version"] != version:
        raise ValueError(f"{path}: unexpected name or version")
    if pkg.get("private") or pkg.get("publishConfig") != {"access": "public"}:
        raise ValueError(f"{path}: expected public access only")
    if pkg["repository"]["url"] != "git+ssh://git@github.com/deepsense-ai/ragbits.git":
        raise ValueError(f"{path}: unexpected repository")
    # `prepare` builds a package installed from git. npm does not run it for one from the registry.
    if set(pkg.get("scripts", {})) - {"build", "prepare"}:
        raise ValueError(f"{path}: unexpected package scripts")
    for section in ("dependencies", "peerDependencies", "optionalDependencies"):
        for dep, spec in pkg.get(section, {}).items():
            if dep.startswith("@ragbits/") and (dep.removeprefix("@ragbits/") not in PACKAGES or spec != f"^{version}"):
                raise ValueError(f"{path}: unexpected internal dependency {dep}@{spec}")


def check(directory: Path, scan: Path, version: str) -> list[dict[str, str]]:
    expected = {f"ragbits-{name}-{version}.tgz": name for name in PACKAGES}
    actual = {file.name for file in directory.iterdir()}
    if actual != expected.keys():
        raise ValueError(f"Missing {expected.keys() - actual}, unexpected {actual - expected.keys()}")
    scan.mkdir(parents=True)
    matrix = []
    for filename, name in sorted(expected.items()):
        path = directory / filename
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"Expected a regular file: {path}")
        check_package(path, name, version, scan / name)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        print(f"{digest}  {filename}")
        matrix.append({"file": filename, "sha256": digest})
    return matrix


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--scan", required=True, type=Path)
    parser.add_argument("--tag", default="")
    parser.add_argument("--github-output", type=Path)
    args = parser.parse_args()
    project = tomllib.loads(Path("pyproject.toml").read_text())["project"]
    version, dist_tag = release_version(project["version"], args.tag)
    packages = check(args.directory, args.scan, version)
    if args.github_output:
        with args.github_output.open("a") as output:
            print(f"packages={json.dumps(packages)}", file=output)
            print(f"dist_tag={dist_tag}", file=output)
