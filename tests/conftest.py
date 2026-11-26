"""Shared pytest fixtures for the history tests.

DB-backed tests use the ``db_conn`` fixture: a session-scoped redb database by default.
``RAGBITS_TEST_BACKEND=sqlite`` selects the SQLite record backend on a temporary file, and
``RAGBITS_TEST_BACKEND=postgres`` a disposable schema in ``RAGBITS_TEST_POSTGRES_DSN``;
an explicitly requested but unconfigured backend fails instead of silently skipping.
The ``tenant`` fixtures hand each test an isolated tenant id. The file/schema is removed
after the session, so no per-row cleanup is needed.
"""

from __future__ import annotations

import os
import uuid

import pytest
from launcher_credential import Launcher
from rb2.db import Database, apply_schemas


@pytest.fixture(scope="session")
def db_conn(tmp_path_factory):
    from rb2.core.schemas import installed_schemas

    backend = os.environ.get("RAGBITS_TEST_BACKEND", "redb")
    if backend == "postgres":
        import psycopg
        from psycopg import sql

        dsn = os.environ.get("RAGBITS_TEST_POSTGRES_DSN")
        if not dsn:
            pytest.fail("RAGBITS_TEST_BACKEND=postgres requires RAGBITS_TEST_POSTGRES_DSN")
        schema = "test_" + uuid.uuid4().hex
        db = Database.open_postgres(dsn, schema=schema)
    elif backend == "redb":
        db = Database.open(tmp_path_factory.mktemp("rb2-db") / "test.redb")
    elif backend == "sqlite":
        db = Database.open_sqlite(tmp_path_factory.mktemp("rb2-db") / "test.sqlite")
    else:
        pytest.fail(f"unknown RAGBITS_TEST_BACKEND: {backend}")
    # The same schema set the server's lifespan applies: core plus every installed extension's
    # declared tables — auth among them, since it is an extension like any other (ADR 0039).
    # Asked for by name rather than assembled here, so the fixture cannot drift from the boot path
    # it is meant to reproduce, and so the shared fixture needs no import of a specific extension.
    try:
        apply_schemas(db, installed_schemas())
        yield db
    finally:
        db.close()
        if backend == "postgres":
            with psycopg.connect(dsn) as conn:
                conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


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


#: Every environment variable that can configure a sign-in provider, in one place.
#:
#: Tests that assert "no provider is configured" — or that state their own — must clear all of
#: them, or a developer's local `.env` decides the outcome. Kept here rather than copied per test
#: file because it has already drifted once: when the generic OIDC provider arrived, its variables
#: were added to some copies and not others, and the tests that missed them failed only on a
#: machine that happened to have an issuer configured.
#:
#: Deliberately excludes ``LOCAL_PASSWORD_AUTH``: that is a switch a test states for itself, and a
#: fixture clearing it would turn every password test into a test of a server without one.
SIGN_IN_ENV = (
    "GOOGLE_CLIENT_ID",
    "GOOGLE_CLIENT_SECRET",
    "OIDC_ISSUER",
    "OIDC_CLIENT_ID",
    "OIDC_CLIENT_SECRET",
    "OIDC_NAME",
    "OIDC_DISPLAY_NAME",
    "OIDC_SCOPES",
    "OIDC_SIGN_OUT_URL",
    "OIDC_SIGN_OUT_PARAM",
    "OIDC_AUDIENCE",
    "OIDC_CLOCK_SKEW_S",
    "OIDC_JWKS_TTL_S",
    "OIDC_JWKS_MIN_REFETCH_S",
    "BASE_URL",
    "GGG_URL",
    "GGG_TOKEN",
    "SLACK_CLIENT_ID",
    "SLACK_CLIENT_SECRET",
    "SLACK_TEAM_ID",
    "GITHUB_CLIENT_ID",
    "GITHUB_CLIENT_SECRET",
    "GITHUB_ORG",
    # Set by the launcher when it owns browser sign-in; a developer running tests under one would
    # otherwise see every `/api/config` description answer with the launcher's authority.
    "RAGBITS_AUTH_PROVIDERS",
)


@pytest.fixture(params=["redb", "sqlite", "postgres"])
def storage_db(tmp_path, request):
    """One open database per record backend, for the storage contracts every backend must pass.

    redb and SQLite run everywhere; PostgreSQL needs ``RAGBITS_TEST_POSTGRES_DSN`` and skips
    without it.
    """
    if request.param == "postgres":
        dsn = os.environ.get("RAGBITS_TEST_POSTGRES_DSN")
        if not dsn:
            pytest.skip("set RAGBITS_TEST_POSTGRES_DSN for PostgreSQL storage contracts")
        import psycopg
        from psycopg import sql

        schema = "test_" + uuid.uuid4().hex
        database = Database.open_postgres(dsn, schema=schema)
        try:
            yield database
        finally:
            database.close()
            with psycopg.connect(dsn) as conn:
                conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
    elif request.param == "sqlite":
        database = Database.open_sqlite(tmp_path / "test.sqlite")
        try:
            yield database
        finally:
            database.close()
    else:
        database = Database.open(tmp_path / "test.redb")
        try:
            yield database
        finally:
            database.close()


@pytest.fixture
def application_launcher(launcher):
    """Run application protocol tests with the same signed identity their launcher now supplies."""
    from launcher_credential import use_application_launcher

    use_application_launcher(launcher)
    return launcher


@pytest.fixture
def simulation_db(tmp_path):
    from rb2.core.schemas import installed_schemas
    from rb2.simulations import SCHEMA

    db = Database.open(tmp_path / "simulations.redb")
    apply_schemas(db, installed_schemas())
    apply_schemas(db, {"simulations": SCHEMA})
    try:
        yield db
    finally:
        db.close()
