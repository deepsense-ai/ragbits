"""The operator surface over the embedded file: `stats`, `compact`, `dump`.

These three exist because there is no `psql`. Every one of them opens the database *exclusively*
(the same lock a running agent server holds), so each test builds a file, closes it, and then
drives ``main()`` exactly as an operator would.
"""

from __future__ import annotations

import gc

import pytest
from rb2.history.cli import main
from rb2.db import Database, apply_schemas
from rb2.history_cli import main


def _build(path, *, messages: int = 0, delete_them: bool = False) -> None:
    """Write a small realistic file and release the lock (dropping the handle is the only way)."""
    db = Database.open(path)
    apply_schemas(db, {"core": CORE_SCHEMA})
    now = now_utc()
    with db.write_sync("core") as txn:
        txn.put(
            CONVERSATIONS,
            ("acme", "conv-1"),
            {
                "sdk": "pydantic-ai",
                "user_id": "anna",
                "status": "active",
                "title": "Loty do Lizbony " * 8,  # long enough to be truncated in a dump
                "created_at": now,
                "updated_at": now,
            },
        )
        for seq in range(messages):
            txn.put(
                MESSAGES,
                ("acme", "conv-1", seq),
                {"role": "assistant", "text_content": "x" * 400, "native": {}, "created_at": now},
            )
    if delete_them:
        with db.write_sync("core") as txn:
            txn.delete_prefix(MESSAGES, "acme", "conv-1")
    del db
    gc.collect()


@pytest.fixture()
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "state" / "ragbits.redb"
    monkeypatch.setenv("RAGBITS_DB_PATH", str(path))
    return path


def test_stats_reports_size_row_counts_and_format_versions(db_path, capsys):
    _build(db_path, messages=25)
    main(["stats"])
    out = capsys.readouterr().out
    assert "formats:  core=v1" in out
    assert "core/conversations" in out and "1 rows" in out
    assert "core/messages" in out and "25 rows" in out
    assert "core/blobs" in out, "a declared-but-empty table must still be listed"
    assert "total" in out


def test_compact_returns_deleted_space_to_the_filesystem(db_path, capsys):
    """The gap this fills: nothing in the server ever calls compact(), so bytes freed by a delete
    (or by erasure) keep their disk — and stay in the file — until an operator runs this."""
    _build(db_path, messages=20_000, delete_them=True)
    before = db_path.stat().st_size
    main(["compact"])
    after = db_path.stat().st_size
    assert after < before / 2, f"compact reclaimed almost nothing: {before} -> {after}"
    assert "returned to the filesystem" in capsys.readouterr().out


def test_dump_prints_rows_and_truncates_unless_asked_not_to(db_path, capsys):
    _build(db_path, messages=3)
    main(["dump", "core/conversations", "--prefix", "acme"])
    out = capsys.readouterr().out
    assert "('acme', 'conv-1')" in out
    assert "user_id = 'anna'" in out
    assert "chars)" in out, "a long field must be truncated with its real length shown"

    main(["dump", "core/conversations", "--prefix", "acme", "--full"])
    assert "Loty do Lizbony Loty do Lizbony" in capsys.readouterr().out


def test_dump_matches_integer_key_components_explicitly(db_path, capsys):
    """Sequence numbers are ints in the key, so a prefix has to be able to say so — and must not
    guess, or a numeric conversation id would silently match nothing."""
    _build(db_path, messages=5)
    main(["dump", "core/messages", "--prefix", "acme", "--prefix", "conv-1", "--prefix", "int:3"])
    out = capsys.readouterr().out
    assert "('acme', 'conv-1', 3)" in out
    assert "showing 1 of 5 rows" in out


def test_dump_of_a_misspelled_table_is_an_error_not_an_empty_result(db_path, capsys):
    """Everywhere else a missing table reads as empty — that is what makes a not-yet-written table
    usable. At a terminal it would turn a typo into a wrong answer, so this one is loud."""
    _build(db_path)
    with pytest.raises(SystemExit) as exc:
        main(["dump", "core/conversation", "--prefix", "acme"])
    assert "no table" in str(exc.value) and "stats" in str(exc.value)
