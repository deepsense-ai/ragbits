"""Every shipped stateful extension has an explicit storage boundary and scope expectation."""

from __future__ import annotations

import pytest
from extension_contracts import StorageContract, assert_storage_boundary
from rb2.core.extension import discover_extensions
from rb2.db import Database

# Absence of a tenant hook is recorded as a limitation, never inferred to mean full erasure.
CONTRACTS = {
    "evaluations": StorageContract(
        "host operator definitions and runs; conversation-scoped run and online scores", True, True
    ),
    "experiments": StorageContract(
        "operator experiments; tenant/user variant assignments and per-conversation exposures", True, True
    ),
    "auth": StorageContract("tenant/user identities and login sessions", False, True),
    "bugreports": StorageContract("tenant/user reports, optionally conversation-associated", True, True),
    # A tenant erase reaches its location bindings and their lifecycle evidence (ADR 0210).
    "connections": StorageContract("tenant/user connection grants and location connection evidence", False, True),
    "feedback": StorageContract("conversation ratings; erased content is scrubbed", True, True),
    "files": StorageContract("conversation file metadata and owner-addressed bytes", True, True),
    "memory": StorageContract("tenant/user corpus with conversation provenance", True, True),
    "onboarding": StorageContract("tenant/user tour milestone; release notes are files, not rows", False, True),
    "pets": StorageContract("tenant/user pet collections and per-conversation turn progress", True, True),
    "breakdown": StorageContract("tenant/user breakdowns, homed in a conversation and bound to deep dives", True, True),
    "permissions": StorageContract("tenant scope catalogue and assignments", False, True),
    "ragbits_chat": StorageContract("conversation adapter state", True, True),
    "settings": StorageContract("tenant/user settings", False, True),
    "shares": StorageContract("conversation grants and tenant indexes", True, True),
    "skills": StorageContract("tenant/user bundles and application-shipped definitions", False, True),
}


@pytest.fixture(scope="module")
def extensions():
    return discover_extensions()


def test_every_installed_stateful_extension_has_a_scope_contract(extensions):
    assert {name for name, extension in extensions.items() if extension.schema is not None} == set(CONTRACTS)


@pytest.mark.parametrize("name", CONTRACTS)
def test_storage_contract(name, extensions, tmp_path):
    extension = extensions[name]
    CONTRACTS[name].check_hooks(extension)
    db = Database.open(tmp_path / f"{name}.redb")
    try:
        assert_storage_boundary(db, extension)
    finally:
        db.close()


def test_stateless_search_does_not_need_a_storage_namespace(extensions):
    search = extensions["search"]
    assert search.schema is None
    assert search.on_erase is None
    assert search.on_tenant_erase is None
