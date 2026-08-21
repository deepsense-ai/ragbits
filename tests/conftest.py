"""Shared pytest fixtures for the history tests.

DB-backed tests use the ``db_conn`` fixture: a session-scoped embedded database in a temp file —
no external services, so every DB-backed test always runs (the old Postgres skip/``RAGBITS_REQUIRE_DB``
machinery is gone). The ``tenant`` fixtures hand each test an isolated tenant id; isolation comes
from id uniqueness (every key is tenant-prefixed) and the file being thrown away with the session,
so no row cleanup is needed.
"""

from __future__ import annotations

import uuid

import pytest
from launcher_credential import Launcher
from rb2.db import Database, apply_schemas


@pytest.fixture(scope="session")
def db_conn(tmp_path_factory):
    from rb2.history.tables import CORE_SCHEMA
    from rb2.serve.extensions import discover_extensions
    from rb2.auth import AUTH_SCHEMA

    db = Database.open(tmp_path_factory.mktemp("rb2-db") / "test.redb")
    # Same schema application the server's lifespan does: core, auth, and every installed
    # extension's declared tables — so the suite runs against the real boot-time schema.
    schemas = {"core": CORE_SCHEMA, "auth": AUTH_SCHEMA}
    for _ext in discover_extensions().values():
        if _ext.schema is not None:
            schemas[_ext.id] = _ext.schema
    apply_schemas(db, schemas)
    return db


@pytest.fixture
def db(db_conn: Database) -> Database:
    """Alias with the modern name; same session-scoped database."""
    return db_conn


@pytest.fixture
def tenant(db_conn):
    return "test-" + uuid.uuid4().hex[:8]


@pytest.fixture
def tenant2(db_conn):
    """A second isolated tenant, for cross-tenant isolation tests."""
    return "test-" + uuid.uuid4().hex[:8]


@pytest.fixture
def launcher(monkeypatch):
    """A project a launcher started: it holds the public key and knows which instance it is.

    Hands back the launcher itself, so a test can mint the token a route requires — and one it
    should be refused for.
    """
    stub = Launcher()
    monkeypatch.setenv("RAGBITS_LAUNCHER_PUBLIC_KEY", stub.public_key)
    monkeypatch.setenv("RAGBITS_INSTANCE_ID", stub.instance)
    return stub
