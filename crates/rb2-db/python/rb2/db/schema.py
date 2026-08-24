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
    "SchemaOwnerError",
    "SchemaVersionError",
    "TableSpec",
    "apply_schemas",
    "restamp_owner",
]

#: Where per-module format versions live; owned by the schema machinery, not any module.
META_TABLE = "core/__meta__"


class SchemaVersionError(RuntimeError):
    """The database was written by newer code — refuse to boot rather than corrupt it."""


class SchemaOwnerError(RuntimeError):
    """A module id's rows were stamped by a different distribution — refuse to boot rather than
    let one distribution read (and upgrade) another's data under a reused id."""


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


def apply_schemas(
    db: Database, schemas: Mapping[str, Schema], owners: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Create every declared table and reconcile format versions, in ONE write transaction.

    Per module: no stored version ⇒ fresh install, stamp it; equal ⇒ nothing; older ⇒ run the
    module's ``upgrade`` then stamp; newer ⇒ :class:`SchemaVersionError` (downgrade refused).
    Returns ``{module_id: action}`` for boot logging.

    ``owners`` names the distribution that owns each module id (``{module_id: distribution}``).
    The owner is stamped next to the format version, and a module whose stored owner differs
    from the one offered is refused with :class:`SchemaOwnerError`: a module id is the
    namespace every row of that module lives under, so a *different* distribution installing
    under a reused id would read — and ``upgrade`` — the previous owner's rows as its own. A row
    stamped before owners existed carries none and is stamped with what it finds, so the first
    boot after the stamp appeared is not a refusal. A deliberate rename that means to keep its
    data goes through :func:`restamp_owner` once, by hand.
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
            owner = owners.get(module_id) if owners else None
            stored_owner = None if row is None else row.get("owner")
            if owner is not None and stored_owner is not None and stored_owner != owner:
                raise SchemaOwnerError(
                    f"database module {module_id!r} is owned by distribution {stored_owner!r} but "
                    f"{owner!r} is installed under that id — refusing to read another "
                    "distribution's rows as its own. If this is a deliberate rename that keeps "
                    f"its data, run `python -m rb2.history restamp-owner {module_id}` once "
                    "(with the agent stopped) to accept the new owner."
                )
            if stored is None:
                actions[module_id] = f"initialized at v{schema.version}"
            elif stored == schema.version:
                actions[module_id] = f"current (v{stored})"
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
            stamp = {"version": schema.version}
            effective_owner = stored_owner if stored_owner is not None else owner
            if effective_owner is not None:
                stamp["owner"] = effective_owner
            if row is None or row != stamp:
                view.put(META_TABLE, ("format", module_id), stamp)
    # What the change journal filters on (@nb/adr/0032): the union of every module's
    # declarations, so a turn's outbox row carries exactly the replicating rows it wrote.
    db.replicating = frozenset(replicating)
    db.specs = specs
    return actions


def restamp_owner(db: Database, module_id: str, owner: str) -> str | None:
    """Accept ``owner`` as the distribution owning ``module_id``'s rows — the one-shot
    :class:`SchemaOwnerError` names. Returns the owner the stamp carried before (``None`` when the
    module had no stamp; a module that was never applied gets one with no version, which the next
    :func:`apply_schemas` treats as a fresh install of that id's rows under the accepted owner)."""
    with db.write_sync() as view:
        row = view.get(META_TABLE, ("format", module_id)) or {}
        previous = row.get("owner")
        view.put(META_TABLE, ("format", module_id), {**row, "owner": owner})
    return previous
