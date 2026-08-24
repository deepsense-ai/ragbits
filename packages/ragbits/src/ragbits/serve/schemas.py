"""The schema set this server applies at boot: core, auth, and every installed extension.

Lives in the HTTP layer because it names ``rb2.auth``'s tables next to the extensions' — the
set a *server* boots with, which ``rb2.core`` (no ``rb2.auth``) and ``rb2.history`` (below
core) may not assemble themselves (@nb/adr/0040). The history CLI's ``backfill`` reaches up here
for the same set the server it migrates used; that one upward edge is the documented exception
in the root ``pyproject.toml``'s import-linter contracts.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from rb2.auth import AUTH_SCHEMA
from rb2.db import Schema

from rb2.core.extension import discover_extensions
from rb2.db import Database, apply_schemas


def installed_schemas(extensions: Mapping[str, Any] | None = None) -> dict[str, Schema]:
    """Every module's schema exactly as the serving app applies them at boot: ``core``, ``auth``
    and each installed extension that declares one. ``extensions`` defaults to entry-point
    discovery, so the CLI sees the same modules the server it migrates did."""
    schemas: dict[str, Schema] = {"core": CORE_SCHEMA, "auth": AUTH_SCHEMA}
    for ext in (extensions if extensions is not None else discover_extensions()).values():
        if getattr(ext, "schema", None) is not None:
            schemas[ext.id] = ext.schema
    return schemas
