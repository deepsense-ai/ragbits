"""rb2-db: embedded storage for ragbits agent servers.

One redb file per server process; module-namespaced tables ("<module_id>/<table>"), each
module writing only its own namespace and reading every other's. See ``database`` for the
access model and the write discipline, ``keys``/``values`` for the encodings, ``schema`` for
versioned formats.
"""

from ._native import StorageError
from .database import (
    Database,
    DatabaseLockedError,
    ModuleHandle,
    NamespaceViolationError,
    ReadView,
    TableRef,
    WriteView,
)
from .keys import pack_key, prefix_range, unpack_key
from .schema import META_TABLE, Schema, SchemaVersionError, TableSpec, apply_schemas

__all__ = [
    "Database",
    "DatabaseLockedError",
    "META_TABLE",
    "ModuleHandle",
    "NamespaceViolationError",
    "ReadView",
    "Schema",
    "SchemaVersionError",
    "StorageError",
    "TableRef",
    "TableSpec",
    "WriteView",
    "apply_schemas",
    "pack_key",
    "prefix_range",
    "unpack_key",
]
