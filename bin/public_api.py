"""Record the public Python import paths, call signatures and declared methods."""

from __future__ import annotations

import argparse
import ast
import importlib
import inspect
import re
from collections.abc import Iterator
from enum import Enum
from functools import cache
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = ROOT / "contract/public-api/python.txt"


def modules() -> Iterator[str]:
    yield "rb2"
    for name in ("adapter", "db", "ext", "history", "serve", "testing", "web"):
        yield f"rb2.{name}"
    for package in ("adapter", "ext"):
        for path in (ROOT / "core/rb2/src/rb2" / package).glob("[!_]*.py"):
            yield f"rb2.{package}.{path.stem}"
    for family in ("channels", "extensions", "adapters"):
        for src in (ROOT / family).glob("*/src"):
            for path in (src / "rb2").rglob("__init__.py"):
                parts = path.parent.relative_to(src).parts
                if all(part.isidentifier() and not part.startswith("_") for part in parts):
                    yield ".".join(parts)


@cache
def overloads(module: str) -> dict[str, list[str]]:
    """Include the signatures erased by @overload even on Python 3.10."""
    source = inspect.getsource(importlib.import_module(module))
    result: dict[str, list[str]] = {}
    if "overload" not in source:
        return result

    def collect(nodes: list[ast.stmt], prefix: str = "") -> None:
        for node in nodes:
            if isinstance(node, ast.ClassDef):
                collect(node.body, prefix + node.name + ".")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                ast.unparse(dec).split(".")[-1] == "overload" for dec in node.decorator_list
            ):
                signature = f"({ast.unparse(node.args)})"
                if node.returns is not None:
                    signature += f" -> {ast.unparse(node.returns)}"
                result.setdefault(prefix + node.name, []).append(signature)

    collect(ast.parse(source).body)
    return result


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
        for variant in overloads(obj.__module__).get(obj.__qualname__, []):
            yield f"overload {name}{variant}"
        yield (
            ("async " if inspect.iscoroutinefunction(obj) or inspect.isasyncgenfunction(obj) else "")
            + name
            + signature(obj)
        )
    elif inspect.isclass(obj):
        constructor = "" if issubclass(obj, Enum) or getattr(obj, "_is_protocol", False) else signature(obj)
        yield "class " + name + constructor
        if issubclass(obj, Enum):
            for key, entry in obj.__members__.items():
                yield f"  {key} = {entry.value!r}"
        for key, member in sorted(vars(obj).items()):
            if key.startswith("_") and key != "__call__":
                continue
            if isinstance(member, property):
                yield f"  property {key}" + signature(member.fget)
            elif isinstance(member, (classmethod, staticmethod)) or inspect.isfunction(member):
                fn = getattr(obj, key)
                for variant in overloads(obj.__module__).get(f"{obj.__qualname__}.{key}", []):
                    yield f"  overload {key}{variant}"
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
