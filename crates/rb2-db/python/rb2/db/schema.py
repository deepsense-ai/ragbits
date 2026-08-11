"""Module schemas: declared tables plus one integer format version per module.

This replaces SQL migrations, the checksum ledger, and the schema advisory lock. Creating a
table is idempotent DDL (opening it in a write transaction), so the only thing that needs
history is the *data format*: each module stores its current format version in
``core/__meta__`` and ships an ``upgrade`` hook that rewrites its rows from any older version.
Editing released upgrade steps is forbidden socially, not cryptographically — appropriate for
this project's age.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from .database import Database, TableRef, WriteView

#: Where per-module format versions live; owned by the schema machinery, not any module.
META_TABLE = "core/__meta__"


class SchemaVersionError(RuntimeError):
    """The database was written by newer code — refuse to boot rather than corrupt it."""


@dataclass(frozen=True)
class TableSpec:
    """One table a module declares; the full name is ``"<module_id>/<name>"``."""

    name: str


@dataclass
class Schema:
    """Everything one module declares about its storage."""

    version: int
    tables: list[TableSpec] = field(default_factory=list)
    #: ``upgrade(view, from_version)`` rewrites the module's rows from ``from_version`` to
    #: ``version``, inside the schema write transaction. ``None`` means no older on-disk
    #: format exists yet (version 1, or upgrades unsupported — boot fails on a mismatch).
    upgrade: Callable[[WriteView, int], None] | None = None


def apply_schemas(db: Database, schemas: Mapping[str, Schema]) -> dict[str, str]:
    """Create every declared table and reconcile format versions, in ONE write transaction.

    Per module: no stored version ⇒ fresh install, stamp it; equal ⇒ nothing; older ⇒ run the
    module's ``upgrade`` then stamp; newer ⇒ :class:`SchemaVersionError` (downgrade refused).
    Returns ``{module_id: action}`` for boot logging.
    """
    actions: dict[str, str] = {}
    with db.write_sync() as view:  # unrestricted: schema machinery writes every namespace
        for module_id in sorted(schemas):
            schema = schemas[module_id]
            if schema.version < 1:
                raise ValueError(f"module {module_id!r} schema version must be >= 1")
            for spec in schema.tables:
                view.create_table(TableRef(module_id, spec.name))

            row = view.get(META_TABLE, ("format", module_id))
            stored = None if row is None else int(row["version"])
            if stored is None:
                actions[module_id] = f"initialized at v{schema.version}"
            elif stored == schema.version:
                actions[module_id] = f"current (v{stored})"
                continue
            elif stored > schema.version:
                raise SchemaVersionError(
                    f"database format for module {module_id!r} is v{stored} but this build "
                    f"understands v{schema.version} — refusing to run older code on a newer "
                    "database"
                )
            else:
                if schema.upgrade is None:
                    raise SchemaVersionError(
                        f"module {module_id!r} has no upgrade path from v{stored} to v{schema.version}"
                    )
                schema.upgrade(view.scoped(module_id), stored)
                actions[module_id] = f"upgraded v{stored} -> v{schema.version}"
            view.put(META_TABLE, ("format", module_id), {"version": schema.version})
    return actions
