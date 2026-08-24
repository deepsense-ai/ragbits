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

from rb2.core.extension import discover_extensions, extension_distribution
from rb2.db import Database, apply_schemas

#: The owner of an extension's module id when no installed distribution declares its entry point
#: — a ``use()``-only object or a test double. Stable across boots, and distinct from any real
#: distribution name, so a later install under the same id is the changed owner it should be.
UNPACKAGED_OWNER = "<unpackaged>"


def installed_schemas(extensions: Mapping[str, Any] | None = None) -> dict[str, Schema]:
    """Every module's schema exactly as the serving app applies them at boot: ``core``, ``auth``
    and each installed extension that declares one. ``extensions`` defaults to entry-point
    discovery, so the CLI sees the same modules the server it migrates did."""
    schemas: dict[str, Schema] = {"core": CORE_SCHEMA, "auth": AUTH_SCHEMA}
    for ext in (extensions if extensions is not None else discover_extensions()).values():
        if getattr(ext, "schema", None) is not None:
            schemas[ext.id] = ext.schema
    return schemas


def schema_owners(extensions: Mapping[str, Any] | None = None) -> dict[str, str]:
    """The distribution owning each module id of :func:`installed_schemas` — what
    ``apply_schemas`` stamps next to the format version and refuses a change of (@nb/adr/0043).
    ``core`` is the ``ragbits`` wheel's, ``auth`` is ``rb2-auth``'s, an extension's is the
    distribution declaring its entry point."""
    # The two in-wheel modules are named here like their schemas are — by the distribution
    # that ships them (an editable checkout is invisible to ``packages_distributions()``).
    owners = {"core": "ragbits", "auth": "rb2-auth"}
    for ext in (extensions if extensions is not None else discover_extensions()).values():
        if getattr(ext, "schema", None) is not None:
            owners[ext.id] = extension_distribution(ext.id) or UNPACKAGED_OWNER
    return owners
