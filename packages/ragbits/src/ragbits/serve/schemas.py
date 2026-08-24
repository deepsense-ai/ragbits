"""The schema set this server applies at boot: core plus every installed extension.

It used to name ``rb2.auth``'s tables explicitly, which is why it sits above ``rb2.core``.
Auth is an extension like any other now (@nb/adr/0045), so the set is *only* core's tables plus
whatever discovery finds — the special case is gone even though the module has not moved with it.
What still keeps it here is the extension registry: ``rb2.history`` is below core and cannot ask
who is installed. The history CLI's ``backfill`` reaches up for the same set the server it migrates
used; that one upward edge is the documented exception in the root ``pyproject.toml``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from rb2.db import Schema

from rb2.core.extension import discover_extensions, extension_distribution
from rb2.db import Database, apply_schemas

#: The owner of an extension's module id when no installed distribution declares its entry point
#: — a ``use()``-only object or a test double. Stable across boots, and distinct from any real
#: distribution name, so a later install under the same id is the changed owner it should be.
UNPACKAGED_OWNER = "<unpackaged>"


def installed_schemas(extensions: Mapping[str, Any] | None = None) -> dict[str, Schema]:
    """Every module's schema exactly as the serving app applies them at boot: ``core`` and each
    installed extension that declares one — ``auth`` among them, discovered rather than named.
    ``extensions`` defaults to entry-point discovery, so the CLI sees the same modules the server
    it migrates did."""
    schemas: dict[str, Schema] = {"core": CORE_SCHEMA}
    for ext in (extensions if extensions is not None else discover_extensions()).values():
        if getattr(ext, "schema", None) is not None:
            schemas[ext.id] = ext.schema
    return schemas


def schema_owners(extensions: Mapping[str, Any] | None = None) -> dict[str, str]:
    """The distribution owning each module id of :func:`installed_schemas` — what
    ``apply_schemas`` stamps next to the format version and refuses a change of (@nb/adr/0043).
    ``core`` is the ``rb2`` wheel's; every other module id, ``auth`` included, is owned by the
    distribution declaring its entry point. ``auth`` was hardcoded here alongside ``core`` while it
    was in-wheel-adjacent; discovery answers ``rb2-auth`` for it now, which is the same string,
    so no stamped database sees its owner change."""
    # `core` stays named: it is the ragbits wheel's own module and declares no entry point.
    owners = {"core": "rb2"}
    for ext in (extensions if extensions is not None else discover_extensions()).values():
        if getattr(ext, "schema", None) is not None:
            owners[ext.id] = extension_distribution(ext.id) or UNPACKAGED_OWNER
    return owners
