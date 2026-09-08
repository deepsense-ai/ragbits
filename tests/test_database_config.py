"""Storage selection rejects ambiguous or incomplete configuration."""

import pytest
from rb2.db import Database
from rb2.history.db import open_database


@pytest.fixture(autouse=True)
def clean_storage_env(monkeypatch):
    monkeypatch.setattr("rb2.history.db.load_env", lambda: None)
    for key in ("RAGBITS_DB_BACKEND", "RAGBITS_POSTGRES_DSN", "RAGBITS_POSTGRES_SCHEMA", "RAGBITS_DB_PATH"):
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

    def opened(dsn, *, schema):
        calls.append((dsn, schema))
        return result

    monkeypatch.setattr(Database, "open_postgres", opened)
    assert open_database() is result
    assert calls == [("dsn", "hostapp_ragbits")]
    with pytest.raises(ValueError):
        open_database("snapshot.redb")
