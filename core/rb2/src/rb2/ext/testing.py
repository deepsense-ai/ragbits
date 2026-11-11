"""Conformance: what every extension must satisfy, checked from its factory (ADR 0257).

    from rb2.ext.testing import conformance

    assert conformance(my_extension_factory) == []

Each problem is one sentence naming the extension. The checks are the rules the mechanism relies on
but cannot enforce at construction: an id it can persist, a factory that builds with grouped parts
(no deprecated flat keywords), tables that follow an erase, console actions in its own branch, a
web surface whose source is there to compile, and — for a channel or a theme — discovery under
``rb2.channels`` / ``rb2.themes`` rather than ``rb2.extensions``.
"""

from __future__ import annotations

import importlib.metadata
import warnings
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from rb2.core.extension import (
    CHANNEL_GROUP,
    EXTENSION_GROUP,
    EXTENSION_ID_RE,
    Extension,
    ExtensionSource,
    as_extension,
)
from rb2.core.theme import THEME_GROUP


def _build(factory: Callable[[], Any] | Extension | ExtensionSource) -> tuple[Extension | None, list[str]]:
    """Call the factory with deprecation warnings recorded; the extension and what was deprecated."""
    if isinstance(factory, (Extension, ExtensionSource)):
        return as_extension(factory), []
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)
        built = factory()
    deprecated = [str(w.message) for w in caught if issubclass(w.category, DeprecationWarning)]
    if not isinstance(built, (Extension, ExtensionSource)):
        return None, [f"factory returned {type(built).__name__}, not an Extension or an ExtensionSource"]
    return as_extension(built), deprecated


def conformance(
    factory: Callable[[], Any] | Extension | ExtensionSource, *, entry_point: str | None = None
) -> list[str]:
    """Every rule ``factory``'s extension breaks, as sentences; ``[]`` when it conforms.

    ``entry_point`` is the name it is discovered under, when it is; it must equal the id."""
    extension, problems = _build(factory)
    if extension is None:
        return problems
    ext_id = extension.id
    found = [f"{ext_id}: built with a deprecated form — {message}" for message in problems]

    if not isinstance(ext_id, str) or not EXTENSION_ID_RE.fullmatch(ext_id):
        found.append(f"{ext_id!r}: the id is not [a-z][a-z0-9_]* — it names tables, a JSON key and a UI plugin")
    if entry_point is not None and entry_point != ext_id:
        found.append(f"{ext_id}: discovered as {entry_point!r}; the entry-point name and the id must match")

    # The record: a table that does not follow a tenant erase is kept by accident (ADR 0257).
    erasure = extension.data.erasure
    if extension.data.schema is not None and (erasure is None or (erasure.tenant is None and not erasure.retains)):
        found.append(
            f"{ext_id}: declares tables but no tenant erasure — add Erasure(tenant=...) or "
            "Erasure.retained(reason) saying why its rows outlive a tenant"
        )
    if erasure is not None and extension.data.schema is None and (erasure.conversation or erasure.tenant):
        found.append(f"{ext_id}: has an erasure but no tables to erase")

    for permission in extension.console.permissions:
        if not permission.id.startswith(f"admin:{ext_id}:"):
            found.append(f"{ext_id}: console permission {permission.id!r} is outside admin:{ext_id}:")

    # A web surface is source compiled at image build; it has to be there.
    web = extension.surfaces.get("web")
    if web is not None:
        ui_dir = getattr(web, "ui_dir", None)
        if ui_dir is None or not (Path(ui_dir) / "package.json").is_file():
            found.append(f"{ext_id}: its web surface names {ui_dir}, which holds no package.json")

    if extension.channel is not None and entry_point is not None and _discovered_in(EXTENSION_GROUP, entry_point):
        found.append(f"{ext_id}: a channel is declared under {CHANNEL_GROUP!r}, not {EXTENSION_GROUP!r}")

    if extension.theme is not None and entry_point is not None and _discovered_in(EXTENSION_GROUP, entry_point):
        found.append(f"{ext_id}: a theme is declared under {THEME_GROUP!r}, not {EXTENSION_GROUP!r}")

    if extension.server.lifespan_after and extension.server.lifespan is None:
        found.append(f"{ext_id}: names lifespan_after without a lifespan of its own")
    return found


def _discovered_in(group: str, name: str) -> bool:
    return any(True for _ in importlib.metadata.entry_points(group=group, name=name))


def installed_factories(
    groups: Iterable[str] = (EXTENSION_GROUP, CHANNEL_GROUP, THEME_GROUP),
) -> list[tuple[str, str, Any]]:
    """``(group, name, factory)`` for every installed extension, channel and theme entry point."""
    found = []
    for group in groups:
        for ep in sorted(importlib.metadata.entry_points(group=group), key=lambda e: e.name):
            found.append((group, ep.name, ep.load()))
    return found


__all__ = ["conformance", "installed_factories"]
