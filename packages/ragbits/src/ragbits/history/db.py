"""Opening the embedded database: path resolution + the one process-wide handle.

Postgres is gone (see the storage ADR): each agent server owns one redb file, opened through
``rb2.db`` (the PyO3 binding + Python layer). This module only decides *where* the file lives
and wraps the locked-file failure in operator language. Everything about access — views,
namespaces, transactions, the write discipline — lives in ``rb2.db``.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from rb2.db import Database

from .config import load_env

logger = logging.getLogger("history.db")

#: Explicit file override (tests, backups, "open this snapshot").
ENV_DB_PATH = "RAGBITS_DB_PATH"
#: Per-agent state directory the launcher exports before spawning the server.
ENV_STATE_DIR = "RAGBITS_STATE_DIR"

DB_FILENAME = "ragbits.redb"


def resolve_db_path() -> Path:
    """Where this server's database file lives.

    1. ``RAGBITS_DB_PATH`` — explicit file path;
    2. ``$RAGBITS_STATE_DIR/ragbits.redb`` — launcher-managed per-agent state dir;
    3. ``./.ragbits/ragbits.redb`` — bare ``python server.py`` dev runs (gitignored).
    """
    load_env()
    if explicit := os.getenv(ENV_DB_PATH):
        return Path(explicit)
    if state_dir := os.getenv(ENV_STATE_DIR):
        return Path(state_dir) / DB_FILENAME
    return Path.cwd() / ".ragbits" / DB_FILENAME


def open_database(path: str | Path | None = None) -> Database:
    """Open (creating if missing) the server's database. Raises ``DatabaseLockedError`` with an
    operator-facing message when another process owns the file."""
    if os.getenv("DATABASE_URL"):
        logger.warning(
            "DATABASE_URL is set but ignored — ragbits uses an embedded database file (resolved to %s), not Postgres",
            path or resolve_db_path(),
        )
    return Database.open(Path(path) if path is not None else resolve_db_path())
