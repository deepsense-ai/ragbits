#!/usr/bin/env python3
"""Build what the site serves at `/recipes/v1/` from `recipes/<id>/`. The rules are in `recipes/README.md`.

- `<id>-<first 16 hex of its sha256>.json`: one recipe, its manifest and its files. Never changes.
- `index.json`: every recipe on offer, with the file's name, sha256 and size. Read by `ragbits init`.
- `recipes.txt`: the same list as flat lines, for the shell installer (`website/init`).

`v1` is the version of this format, not of a release. The same recipes always give the same bytes, because
publishing compares the digest of a second build with the one that was reviewed.

Usage: python bin/recipe_files.py --out DIR [--release 2.0.0]
With --release, recipes whose `requires` is newer are left out: they cannot have been tested on it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path, PurePosixPath

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

FORMAT = 1
#: The launcher reads no more than this.
MAX_BYTES = 1024 * 1024
ROOT = Path(__file__).resolve().parent.parent
FRAMEWORKS = {"pydantic_ai", "openai_agents", "claude_agent"}
VERSION = re.compile(r"2\.(\d+)\.(\d+)(?:rc(\d+))?")
#: Printable ASCII that the installer can draw, without what `recipes/README.md` excludes.
PLAIN = r'[^\x00-\x1f\x7f-\U0010ffff|\\`$"]'
#: One line, without the control characters that drive a terminal.
TEXT = r"[^\x00-\x1f\x7f-\x9f]*"
LINE = rf"(?=.*\S){TEXT}"

#: Every key of a manifest: its type and, for a string, what it must match in full.
KEYS = {
    "id": (str, r"[a-z]([a-z0-9-]*[a-z0-9])?"),
    "title": (str, PLAIN + "{1,22}"),
    "goal": (str, LINE),
    "order": (int, None),
    "requires": (str, VERSION.pattern),
    "frameworks": (list, "|".join(sorted(FRAMEWORKS))),
    "dependencies": (list, rf"(?=\s*[A-Za-z0-9]){TEXT}"),
    "extensions": (list, "[a-z][a-z0-9_]*"),
    "explain": (list, PLAIN + "{1,48}"),
    "outfit": (str, "[a-z][a-z0-9-]*"),
    "welcome": (dict, None),
    "env": (list, None),
    "init": (bool, None),
}
WELCOME = {"title": (str, LINE), "message": (str, LINE), "conversation_starters": (list, LINE)}
ENV = {
    "name": (str, "[A-Z][A-Z0-9_]*"),
    "description": (str, LINE),
    "required": (bool, None),
    "secret": (bool, None),
    "offline": (str, TEXT),
}
#: What the index says about each recipe, from its manifest.
LISTED = ("id", "title", "goal", "order", "frameworks", "explain", "outfit", "requires")


def version_key(version: str) -> tuple[float, ...]:
    """Sorts release candidates before their release."""
    match = VERSION.fullmatch(version)
    if not match:
        raise ValueError(f"not a Ragbits v2 version: {version!r}")
    minor, patch, candidate = match.groups()
    return int(minor), int(patch), float("inf") if candidate is None else int(candidate)


def check_table(data: dict, keys: dict, optional: set[str]) -> None:
    if unknown := data.keys() - keys.keys():
        raise ValueError(f"unknown key {sorted(unknown)}")
    if missing := keys.keys() - data.keys() - optional:
        raise ValueError(f"missing key {sorted(missing)}")
    for key, value in data.items():
        kind, pattern = keys[key]
        if type(value) is not kind:
            raise ValueError(f"{key} must be a {kind.__name__}")
        if pattern:
            for text in value if kind is list else [value]:
                if type(text) is not str or not re.fullmatch(pattern, text):
                    raise ValueError(f"{key}: {text!r} is not allowed")


def check_manifest(data: dict, folder: str) -> None:
    check_table(data, KEYS, {"env", "init"})
    check_table(data["welcome"], WELCOME, set())
    for variable in data.get("env", []):
        if type(variable) is not dict:
            raise ValueError("env must be tables")
        check_table(variable, ENV, {"offline"})
        text = variable["description"]
        if '"""' in text or "\\" in text or text.endswith('"'):
            raise ValueError(f"the description of {variable['name']} does not fit a docstring")
    if data["id"] != folder:
        raise ValueError("id is not the folder's name")
    if "pydantic_ai" not in data["frameworks"]:
        raise ValueError("frameworks must include pydantic_ai")
    if len(data["explain"]) not in (2, 3):
        raise ValueError("explain needs 2 or 3 lines")
    if len(data["welcome"]["message"]) > 160 or not 1 <= len(data["welcome"]["conversation_starters"]) <= 4:
        raise ValueError("welcome needs a message of at most 160 characters and 1 to 4 conversation_starters")


def project_files(folder: Path) -> dict[str, str]:
    """What the recipe adds to a project, by path there: its module and that module's data."""
    module = folder.name.replace("-", "_")
    files = {}
    for path in sorted(folder.rglob("*")):
        relative = path.relative_to(folder)
        # What a checkout leaves behind, which the launcher skips too.
        if any(part.startswith(".") or part == "__pycache__" for part in relative.parts) or path.suffix == ".pyc":
            continue
        if path.is_symlink():
            raise ValueError(f"{relative} is a link")
        if path.is_dir() or relative.as_posix() in ("recipe.toml", "page.md"):
            continue
        if relative.as_posix() != f"{module}.py" and relative.parts[0] != f"{module}_data":
            raise ValueError(f"a recipe adds only {module}.py and {module}_data/, not {relative}")
        if not all(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", part) for part in relative.parts):
            raise ValueError(f"{relative}: use letters, digits, `_`, `.` and `-` in file names")
        files[f"recipes/{relative.as_posix()}"] = path.read_bytes().decode()  # as bytes: keep line ends
    if f"recipes/{module}.py" not in files:
        raise ValueError(f"no {module}.py")
    # Some file systems ignore case.
    taken: dict[str, str] = {}
    for name in files:
        for path in (name, *(parent.as_posix() for parent in PurePosixPath(name).parents)):
            if taken.setdefault(path.lower(), path) != path:
                raise ValueError(f"{path} and {taken[path.lower()]} differ only in case")
    return files


def check_together(manifests: list[dict]) -> None:
    """People pick any combination, so no two recipes may contradict each other."""
    orders = [data["order"] for data in manifests]
    if len(set(orders)) != len(orders):
        raise ValueError("two recipes share an order")
    requirements: dict[str, str] = {}
    variables: dict[str, dict] = {}
    for data in manifests:
        for requirement in [*(f"rb2-{e.replace('_', '-')}" for e in data["extensions"]), *data["dependencies"]]:
            name = re.sub("[_.]", "-", re.match(r"[A-Za-z0-9_.-]*", requirement.strip())[0]).lower()
            if requirements.setdefault(name, requirement) != requirement:
                raise ValueError(f"{data['id']} needs {requirement!r}, another recipe {requirements[name]!r}")
        for variable in data.get("env", []):
            if variables.setdefault(variable["name"].lower(), variable) != variable:
                raise ValueError(f"two recipes describe {variable['name']} differently")


def dump(value: object) -> bytes:
    content = (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=1) + "\n").encode()
    if len(content) > MAX_BYTES:
        raise ValueError(f"{len(content)} bytes, more than the launcher reads ({MAX_BYTES})")
    return content


def load(recipes: Path) -> list[tuple[dict, dict[str, str]]]:
    """Every recipe's checked manifest and files, in list order."""
    found = []
    for path in sorted(recipes.glob("*/recipe.toml")):
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
            check_manifest(data, path.parent.name)
            found.append((data, project_files(path.parent)))
        except ValueError as error:  # also bad TOML and bad UTF-8
            raise ValueError(f"{path}: {error}") from None
    check_together([data for data, _ in found])
    return sorted(found, key=lambda recipe: recipe[0]["order"])


def build(recipes: Path, out: Path, release: str | None = None) -> list[str]:
    """Write the files to a new directory; returns the ids on offer.

    A recipe with `init = false` needs edits that `ragbits init` cannot make, so it is only a page.
    """
    offered = [recipe for recipe in load(recipes) if recipe[0].get("init", True)]
    if release is not None:
        offered = [r for r in offered if version_key(r[0]["requires"]) <= version_key(release)]
    out.mkdir(parents=True)
    index, lines = [], []
    for data, files in offered:
        content = dump({"format": FORMAT, "id": data["id"], "manifest": data, "files": files})
        digest = hashlib.sha256(content).hexdigest()
        name = f"{data['id']}-{digest[:16]}.json"
        (out / name).write_bytes(content)
        index.append({key: data[key] for key in LISTED} | {"file": name, "sha256": digest, "size": len(content)})
        fields = [data["id"], data["requires"], ",".join(data["frameworks"]), data["outfit"], data["title"]]
        lines.append("|".join([*fields, *data["explain"]]) + "\n")
    (out / "index.json").write_bytes(dump({"format": FORMAT, "recipes": index}))
    (out / "recipes.txt").write_text("".join(lines))
    return [data["id"] for data, _ in offered]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--recipes", type=Path, default=ROOT / "recipes")
    parser.add_argument("--out", type=Path, required=True, help="a new directory")
    parser.add_argument("--release", help="leave out recipes that need a newer Ragbits")
    args = parser.parse_args()
    try:
        offered = build(args.recipes, args.out, args.release)
    except (ValueError, FileExistsError) as error:
        parser.error(str(error))
    print(f"{len(offered)} recipes -> {args.out}: {', '.join(offered) or 'nothing on offer'}")


if __name__ == "__main__":
    main()
