"""Module schemas: declared tables plus one integer format version per module.

This replaces SQL migrations, the checksum ledger, and the schema advisory lock. Creating a
table is idempotent DDL (opening it in a write transaction), so the only thing that needs
history is the *data format*: each module stores its current format version in
``core/__meta__`` and ships an ``upgrade`` hook that rewrites its rows from any older version.
Editing released upgrade steps is forbidden socially, not cryptographically — appropriate for
this project's age.

Each table is declared once, as a :class:`TableSpec` (usually via ``ModuleHandle.table(name,
key=...)``), naming its key columns and whether it replicates to the aggregate store
(@nb/adr/0036, default on). :func:`apply_schemas` creates the tables; the replicator and the
aggregate read the same specs, so a module's declaration is the only place replication is stated;
:func:`apply_schemas` also publishes the union of replicating table names on the
:class:`Database`, which the change journal filters on.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from .database import Database, WriteView
from .tables import KeyColumn, TableRef, TableSpec

__all__ = [
    "KeyColumn",
    "META_TABLE",
    "Schema",
    "SchemaVersionError",
    "TableSpec",
    "apply_schemas",
]

#: Where per-module format versions live; owned by the schema machinery, not any module.
META_TABLE = "core/__meta__"


class SchemaVersionError(RuntimeError):
    """The database was written by newer code — refuse to boot rather than corrupt it."""


def _as_spec(table: TableSpec | TableRef) -> TableSpec:
    if isinstance(table, TableSpec):
        return table
    if table.spec is None:
        raise ValueError(
            f"table {table.full!r} was minted without key columns — declare it with "
            "ModuleHandle.table(name, key=(...)) so the schema knows its key shape"
        )
    return table.spec


@dataclass
class Schema:
    """Everything one module declares about its storage.

    ``tables`` takes :class:`TableSpec` objects or the :class:`TableRef` objects that
    ``ModuleHandle.table(name, key=...)`` mints; it is normalised to specs, and a ref declared
    without its key columns is refused — every table in a schema states its key shape.
    """

    version: int
    tables: list[TableSpec] = field(default_factory=list)
    #: ``upgrade(view, from_version)`` rewrites the module's rows from ``from_version`` to
    #: ``version``, inside the schema write transaction. ``None`` means no older on-disk
    #: format exists yet (version 1, or upgrades unsupported — boot fails on a mismatch).
    upgrade: Callable[[WriteView, int], None] | None = None

    def __post_init__(self) -> None:
        specs = [_as_spec(t) for t in self.tables]
        names = [spec.name for spec in specs]
        if len(set(names)) != len(names):
            raise ValueError(f"schema declares a table twice: {names}")
        self.tables = specs

    @property
    def replicating(self) -> list[TableSpec]:
        """The tables whose rows ride turn envelopes to the aggregate (@nb/adr/0036)."""
        return [spec for spec in self.tables if spec.replicate]


def apply_schemas(db: Database, schemas: Mapping[str, Schema]) -> dict[str, str]:
    """Create every declared table and reconcile format versions, in ONE write transaction.

    Per module: no stored version ⇒ fresh install, stamp it; equal ⇒ nothing; older ⇒ run the
    module's ``upgrade`` then stamp; newer ⇒ :class:`SchemaVersionError` (downgrade refused).
    Returns ``{module_id: action}`` for boot logging.
    """
    actions: dict[str, str] = {}
    replicating: set[str] = set()
    specs: dict[str, TableSpec] = {}
    with db.write_sync() as view:  # unrestricted: schema machinery writes every namespace
        for module_id in sorted(schemas):
            schema = schemas[module_id]
            if schema.version < 1:
                raise ValueError(f"module {module_id!r} schema version must be >= 1")
            for spec in schema.tables:
                view.create_table(TableRef(module_id, spec.name))
                specs[TableRef(module_id, spec.name).full] = spec
                if spec.replicate:
                    replicating.add(TableRef(module_id, spec.name).full)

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
    # What the change journal filters on (@nb/adr/0032): the union of every module's
    # declarations, so a turn's outbox row carries exactly the replicating rows it wrote.
    db.replicating = frozenset(replicating)
    db.specs = specs
    return actions
