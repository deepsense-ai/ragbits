"""Table identity and declaration: what a module says about each table it owns.

A :class:`TableSpec` is the declaration — the table's bare name, its **key columns** in key order
(the tuple shape that ``rb2.db.keys`` packs), and whether its rows **replicate** to the
aggregate store (@nb/adr/0032, @nb/adr/0036). Replication defaults to on: the failure mode the
default guards against is an extension that silently fails to replicate, so the forgotten case is
the safe one and every exception is a visible ``replicate=False``. Only two kinds of table may opt
out — derived indexes the aggregate rebuilds itself, and single-use nonces consumed by the instance
that minted them.

Key columns are what let the aggregate generate a typed table (``<module_id>__<table>``, one
column per key column, a JSON ``value``) without per-module DDL; they carry the same
``int | str | bytes`` kinds the key codec knows.

A :class:`TableRef` is the identity (module id + name) every view method takes; minted through
``ModuleHandle.table`` it carries its spec so a module declares each table exactly once, next to
the ref it uses.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

KeyKind = Literal["str", "int", "bytes"]
_KINDS: tuple[KeyKind, ...] = ("str", "int", "bytes")
_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")


@dataclass(frozen=True)
class KeyColumn:
    """One component of a table's tuple key: its name and the kind the key codec packs."""

    name: str
    kind: KeyKind = "str"

    def __post_init__(self) -> None:
        if not _IDENT.match(self.name):
            raise ValueError(f"key column name {self.name!r} is not a lower_snake identifier")
        if self.kind not in _KINDS:
            raise ValueError(f"key column {self.name!r} has unknown kind {self.kind!r}")


@dataclass(frozen=True)
class TableSpec:
    """One table a module declares; the full name is ``"<module_id>/<name>"``.

    ``key`` lists the key columns in key order — a bare string is a ``str`` column, a
    :class:`KeyColumn` names its kind. ``replicate`` is on unless the table is a derived index
    or a single-use nonce table; say why in a comment when you turn it off.
    """

    name: str
    key: tuple[KeyColumn, ...]
    replicate: bool = True

    def __init__(
        self,
        name: str,
        key: tuple[KeyColumn | str, ...] | list[KeyColumn | str],
        replicate: bool = True,
    ) -> None:
        if not _IDENT.match(name):
            raise ValueError(f"table name {name!r} is not a lower_snake identifier")
        columns = tuple(KeyColumn(c) if isinstance(c, str) else c for c in key)
        if not columns:
            raise ValueError(f"table {name!r} declares no key columns")
        names = [c.name for c in columns]
        if len(set(names)) != len(names):
            raise ValueError(f"table {name!r} repeats a key column: {names}")
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "key", columns)
        object.__setattr__(self, "replicate", bool(replicate))

    @property
    def key_names(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.key)


@dataclass(frozen=True)
class TableRef:
    """Identity of one table: the owning module and the bare table name.

    ``spec`` is the declaration attached by ``ModuleHandle.table`` when the table was declared
    with its key columns; it never takes part in equality, so an ad-hoc ``TableRef(module, name)``
    names the same table.
    """

    module_id: str
    name: str
    spec: TableSpec | None = field(default=None, compare=False, hash=False, repr=False)

    @property
    def full(self) -> str:
        return f"{self.module_id}/{self.name}"
