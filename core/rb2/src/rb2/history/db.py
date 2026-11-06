"""Explicit storage selection — backend selection over :class:`rb2.config.StorageConfig`.

redb is the default backend; SQLite and PostgreSQL are the others (ADR 0239). The ``[storage]`` table
(``RAGBITS_DB_BACKEND``, ``RAGBITS_STORAGE_AUTHORITY``, ``RAGBITS_DB_PATH``, the DSN and the budget)
is read and refused in :mod:`rb2.config`; this module only turns a validated configuration into
an open :class:`rb2.db.Database`, so every caller — the serve lifecycle, the history CLI, a
test — sees the same refusals before anything touches a file or a socket.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from rb2.db import Database

from rb2.config import DB_FILENAMES, ConfigError, StorageConfig

from .config import load_env

logger = logging.getLogger("history.db")

#: Explicit file override (tests, backups, "open this snapshot").
ENV_DB_PATH = "RAGBITS_DB_PATH"
#: Per-agent state directory the launcher exports before spawning the server.
ENV_STATE_DIR = "RAGBITS_STATE_DIR"

DB_FILENAME = DB_FILENAMES["redb"]


def resolve_db_path() -> Path:
    """Where this server's database file lives, for the file backend the environment selects.

    1. ``RAGBITS_DB_PATH`` — explicit file path;
    2. ``$RAGBITS_STATE_DIR/ragbits.<engine>`` — launcher-managed state dir;
    3. ``./.ragbits/ragbits.<engine>`` — bare ``python server.py`` dev runs (gitignored).

    ``ragbits.redb`` for the default backend, ``ragbits.sqlite`` for ``RAGBITS_DB_BACKEND=sqlite``.
    """
    load_env()
    config = StorageConfig.from_env(os.environ)
    if config.path is None:
        raise ConfigError(f"{config.backend} has no database file")
    return config.path


def open_database(path: str | Path | None = None, *, role: str | None = None) -> Database:
    """Open (creating if missing) the server's database for the configured backend.

    Raises :class:`rb2.config.ConfigError` (a ``ValueError``) for configuration that cannot
    work — an unknown backend, a PostgreSQL DSN without the PostgreSQL backend, a redb file
    offered to SQLite — and ``DatabaseLockedError`` with an operator-facing message when another
    process owns a file. ``role`` is the process's agent-image role when known; an ``agent``
    never opens a database and is refused here as well as in ``rb2.contracts``.
    """
    load_env()
    config = StorageConfig.from_env(os.environ, path=path).validate(role=role)
    if config.backend == "postgres":
        assert config.dsn is not None
        return Database.open_postgres(
            config.dsn,
            schema=config.schema,
            pool_size=config.pool_size,
            acquire_timeout=config.pool_timeout_s,
        )
    assert config.path is not None
    if config.backend == "sqlite":
        return Database.open_sqlite(config.path)
    if os.getenv("DATABASE_URL"):
        logger.warning(
            "DATABASE_URL is set but ignored — ragbits uses an embedded database file (resolved to %s), not Postgres",
            config.path,
        )
    return Database.open(config.path)
