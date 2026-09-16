"""Reusable assertions for extension storage contracts; feature semantics stay in fixtures."""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from rb2.core.extension import Extension
from rb2.core.schemas import installed_schemas, schema_owners
from rb2.db import Database, NamespaceViolationError, SchemaOwnerError, apply_schemas
from rb2.history.host_schema import HOST
from rb2.history.tables import CONVERSATIONS, CORE


@dataclass(frozen=True)
class StorageContract:
    scope: str
    conversation_hook: bool
    tenant_hook: bool

    def check_hooks(self, extension: Extension) -> None:
        assert self.scope.strip(), "Document whose data the feature owns"
        assert (extension.on_erase is not None) == self.conversation_hook
        assert (extension.on_tenant_erase is not None) == self.tenant_hook


def assert_storage_boundary(db: Database, extension: Extension) -> None:
    """Apply a real schema, check durable owner identity and deny foreign writes.

    Uses a private database. This verifies the framework boundary, not the contents
    of a feature's erase hook; those need feature-specific seeded fixtures.
    """
    assert extension.schema is not None
    extensions = {extension.id: extension}
    schemas = installed_schemas(extensions)
    owners = schema_owners(extensions)
    apply_schemas(db, schemas, owners=owners)
    apply_schemas(db, schemas, owners=owners)  # reopening with the same owner is safe
    assert set(schemas) == {"core", HOST.module_id, extension.id}
    assert all(f"{extension.id}/{table.name}" in db.specs for table in extension.schema.tables)
    with pytest.raises(SchemaOwnerError):
        apply_schemas(db, schemas, owners={**owners, extension.id: "different-distribution"})

    sentinel = ("other-tenant", "other-conversation")
    with db.write_sync(CORE.module_id, replicate=False) as txn:
        txn.put(CONVERSATIONS, sentinel, {"status": "active"})
        view = txn.scoped(extension.id)
        assert view.get(CONVERSATIONS, sentinel) == {"status": "active"}
        with pytest.raises(NamespaceViolationError):
            view.put(CONVERSATIONS, sentinel, {"status": "corrupted"})
        with pytest.raises(NamespaceViolationError):
            view.delete_prefix(CONVERSATIONS, sentinel[0])
    with db.read() as view:
        assert view.get(CONVERSATIONS, sentinel) == {"status": "active"}
