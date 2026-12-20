"""Deterministic discovery for Ragbits entry-point groups."""

import importlib.metadata
from importlib.metadata import EntryPoint


def _source(entry: EntryPoint) -> str:
    dist = _distribution(entry)
    return f"{dist} ({entry.value})" if dist else entry.value


def _distribution(entry: EntryPoint) -> str:
    return getattr(getattr(entry, "dist", None), "name", "") or ""


def unique_entry_points(group: str, *, name: str | None = None) -> list[EntryPoint]:
    """Coalesce shadowed installs and reject conflicting targets before loading a factory."""
    entries = importlib.metadata.entry_points(group=group)
    selected: dict[str, EntryPoint] = {}
    for entry in sorted(entries, key=lambda ep: (ep.name, getattr(ep, "value", ""), _distribution(ep))):
        if name is not None and entry.name != name:
            continue
        previous = selected.setdefault(entry.name, entry)
        if previous is not entry and previous.value != entry.value:
            raise ValueError(
                f"{group} entry {entry.name!r} has conflicting targets {_source(previous)} and {_source(entry)}"
            )
    return list(selected.values())
