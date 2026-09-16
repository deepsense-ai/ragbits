"""Storage selection rejects ambiguous or incomplete configuration."""

import pytest
from rb2.db import Database
from rb2.history.db import open_database


@pytest.fixture(autouse=True)
def clean_storage_env(monkeypatch):
    monkeypatch.setattr("rb2.history.db.load_env", lambda: None)
    for key in (
        "RAGBITS_DB_BACKEND",
        "RAGBITS_POSTGRES_DSN",
        "RAGBITS_POSTGRES_SCHEMA",
        "RAGBITS_DB_PATH",
        "RAGBITS_DB_DSN",
        "RAGBITS_STATE_DIR",
        "RAGBITS_STORAGE_AUTHORITY",
        "RAGBITS_AGGREGATE_URL",
        "RAGBITS_DB_POOL_SIZE",
    ):
        monkeypatch.delenv(key, raising=False)


def test_default_remains_redb(tmp_path):
    db = open_database(tmp_path / "default.redb")
    try:
        assert db.path == tmp_path / "default.redb"
    finally:
        db.close()


@pytest.mark.parametrize(
    "config",
    [
        {"RAGBITS_DB_BACKEND": "unknown"},
        {"RAGBITS_DB_BACKEND": "postgres"},
        {"RAGBITS_POSTGRES_DSN": "dsn"},
        {"RAGBITS_POSTGRES_SCHEMA": "custom"},
        {"RAGBITS_DB_BACKEND": "postgres", "RAGBITS_POSTGRES_DSN": "dsn", "RAGBITS_DB_PATH": "file.redb"},
        {"RAGBITS_DB_BACKEND": "sqlite", "RAGBITS_POSTGRES_DSN": "dsn"},
        {"RAGBITS_DB_BACKEND": "sqlite", "RAGBITS_STORAGE_AUTHORITY": "instance"},
        {"RAGBITS_DB_BACKEND": "sqlite", "RAGBITS_AGGREGATE_URL": "http://launcher"},
        {"RAGBITS_DB_BACKEND": "redb", "RAGBITS_STORAGE_AUTHORITY": "host"},
    ],
)
def test_invalid_configuration_fails_before_open(config, monkeypatch):
    for key, value in config.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(ValueError):
        open_database()


def test_explicit_postgres_selection_passes_dsn_and_schema(monkeypatch):
    monkeypatch.setenv("RAGBITS_DB_BACKEND", "postgres")
    monkeypatch.setenv("RAGBITS_POSTGRES_DSN", "dsn")
    monkeypatch.setenv("RAGBITS_POSTGRES_SCHEMA", "hostapp_ragbits")
    calls = []
    result = object()

    def opened(dsn, *, schema, **budget):
        calls.append((dsn, schema))
        return result

    monkeypatch.setattr(Database, "open_postgres", opened)
    assert open_database() is result
    assert calls == [("dsn", "hostapp_ragbits")]
    with pytest.raises(ValueError):
        open_database("snapshot.redb")


def test_the_new_dsn_name_selects_postgres_too(monkeypatch):
    monkeypatch.setenv("RAGBITS_DB_BACKEND", "postgres")
    monkeypatch.setenv("RAGBITS_DB_DSN", "dsn")
    calls = []
    monkeypatch.setattr(
        Database,
        "open_postgres",
        lambda dsn, *, schema, **budget: calls.append((dsn, schema, budget["pool_size"])) or object(),
    )
    open_database()
    assert calls == [("dsn", "ragbits", 8)]


def test_sqlite_dispatches_to_the_sqlite_opener_when_the_build_has_one(monkeypatch, tmp_path):
    """A validated ``RAGBITS_DB_BACKEND=sqlite`` configuration opens ``Database.open_sqlite(path)``."""
    monkeypatch.setenv("RAGBITS_DB_BACKEND", "sqlite")
    monkeypatch.setenv("RAGBITS_STATE_DIR", str(tmp_path))
    opened = []
    result = object()
    monkeypatch.setattr(Database, "open_sqlite", lambda path: opened.append(path) or result, raising=False)
    assert open_database() is result
    assert opened == [tmp_path / "ragbits.sqlite"]


def test_a_redb_file_is_not_opened_as_sqlite(monkeypatch, tmp_path):
    path = tmp_path / "ragbits.sqlite"
    path.write_bytes(b"redb\x1a\n\xa9\r\n\x05\x00\x00\x00\x10\x00\x00")
    monkeypatch.setenv("RAGBITS_DB_BACKEND", "sqlite")
    monkeypatch.setenv("RAGBITS_DB_PATH", str(path))
    monkeypatch.setattr(Database, "open_sqlite", lambda path: pytest.fail("must not be opened"), raising=False)
    with pytest.raises(ValueError, match="never converts a store in place"):
        open_database()


def test_an_agent_role_never_opens_a_database(monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="agent runtime has no storage"):
        open_database(tmp_path / "x.redb", role="agent")
