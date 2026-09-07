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
    from rb2.serve.schemas import installed_schemas

    db = Database.open(tmp_path_factory.mktemp("rb2-db") / "test.redb")
    # The same schema set the server's lifespan applies: core plus every installed extension's
    # declared tables — auth among them, since it is an extension like any other (ADR 0039).
    # Asked for by name rather than assembled here, so the fixture cannot drift from the boot path
    # it is meant to reproduce, and so the shared fixture needs no import of a specific extension.
    apply_schemas(db, installed_schemas())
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
)
