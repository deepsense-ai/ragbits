"""rb2-db: embedded storage for ragbits agent servers.

One redb file per server process (or, for the host-owned storage of the migration, one SQLite
file per host — ``Database.open_sqlite`` — or a PostgreSQL schema — ``Database.open_postgres``);
module-namespaced tables ("<module_id>/<table>"), each module writing only its own namespace
and reading every other's. See ``database`` for the
access model and the write discipline, ``keys``/``values`` for the encodings, ``tables`` for
table declarations (key columns, replication), ``schema`` for versioned formats.
"""

from ._native import StorageError
from .claims import ClaimBudgetExhausted, ConversationClaim, ConversationClaimLost
from .database import (
    ChangeJournal,
    Context,
    Database,
    DatabaseLockedError,
    ModuleHandle,
    NamespaceViolationError,
    OutboxWriter,
    ReadView,
    WriteView,
)
from .keys import pack_key, prefix_range, unpack_key
from .schema import META_TABLE, Schema, SchemaOwnerError, SchemaVersionError, apply_schemas, restamp_owner
from .sqlite import SqliteFormatError, SqliteOptions
from .tables import KeyColumn, TableRef, TableSpec
from .values import ValueCodec

__all__ = [
    "ClaimBudgetExhausted",
    "ConversationClaim",
    "ConversationClaimLost",
    "ChangeJournal",
    "Context",
    "OutboxWriter",
    "Database",
    "DatabaseLockedError",
    "KeyColumn",
    "META_TABLE",
    "ModuleHandle",
    "NamespaceViolationError",
    "ReadView",
    "Schema",
    "SchemaOwnerError",
    "SchemaVersionError",
    "SqliteFormatError",
    "SqliteOptions",
    "StorageError",
    "TableRef",
    "TableSpec",
    "WriteView",
    "ValueCodec",
    "apply_schemas",
    "restamp_owner",
    "pack_key",
    "prefix_range",
    "unpack_key",
]
