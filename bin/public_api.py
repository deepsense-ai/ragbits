"""Record the public Python import paths, call signatures and declared methods."""

from __future__ import annotations

import argparse
import importlib
import inspect
import re
from collections.abc import Iterator
from enum import Enum
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = ROOT / "contract/public-api/python.txt"


def modules() -> Iterator[str]:
    yield "rb2"
    for name in ("adapter", "db", "ext", "history", "serve", "web"):
        yield f"rb2.{name}"
    for package in ("adapter", "ext"):
        for path in (ROOT / "core/rb2/src/rb2" / package).glob("[!_]*.py"):
            yield f"rb2.{package}.{path.stem}"
    for family in ("channels", "extensions", "adapters"):
        prefix = "rb2.adapters" if family == "adapters" else "rb2"
        for path in (ROOT / family).glob(f"*/src/{prefix.replace('.', '/')}/*/__init__.py"):
            yield f"{prefix}.{path.parent.name}"


class _SortedFrozenSet(frozenset):
    """Keep the text of unordered defaults independent of Python's hash seed."""

    def __repr__(self) -> str:
        if not self:
            return "frozenset()"
        return "frozenset({" + ", ".join(sorted(map(repr, self))) + "})"


def signature(obj: Any) -> str:
    try:
        sig = inspect.signature(obj)
    except (TypeError, ValueError):
        return ""
    parameters = [
        param.replace(default=_SortedFrozenSet(param.default)) if isinstance(param.default, frozenset) else param
        for param in sig.parameters.values()
    ]
    value = str(sig.replace(parameters=parameters))
    # Function and object defaults include a process-specific address.
    return re.sub(r" at 0x[0-9a-f]+>", ">", value)


def declarations(name: str, obj: Any) -> Iterator[str]:
    if not getattr(obj, "__module__", "").startswith("rb2."):
        yield name
    elif inspect.isfunction(obj):
        yield (
            ("async " if inspect.iscoroutinefunction(obj) or inspect.isasyncgenfunction(obj) else "")
            + name
            + signature(obj)
        )
    elif inspect.isclass(obj):
        constructor = "" if issubclass(obj, Enum) or getattr(obj, "_is_protocol", False) else signature(obj)
        yield "class " + name + constructor
        for key, member in sorted(vars(obj).items()):
            if key.startswith("_") and key != "__call__":
                continue
            if isinstance(member, property):
                yield f"  property {key}" + signature(member.fget)
            elif isinstance(member, (classmethod, staticmethod)) or inspect.isfunction(member):
                fn = getattr(obj, key)
                kind = "async " if inspect.iscoroutinefunction(fn) or inspect.isasyncgenfunction(fn) else ""
                yield f"  {kind}{key}" + signature(fn)
    else:
        yield name


def snapshot() -> str:
    lines = []
    for path in sorted(modules()):
        module = importlib.import_module(path)
        lines.append(f"[{path}]")
        for name in sorted(module.__all__):
            lines.extend(declarations(name, getattr(module, name)))
        lines.append("")
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    rendered = snapshot()
    if args.check:
        if not SNAPSHOT.exists() or SNAPSHOT.read_text() != rendered:
            raise SystemExit("Public Python API changed. Run uv run python bin/public_api.py and review the diff.")
    else:
        SNAPSHOT.write_text(rendered)
