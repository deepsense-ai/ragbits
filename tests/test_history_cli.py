"""The operator surface over the embedded file: `stats`, `compact`, `dump`.

These three exist because there is no `psql`. Every one of them opens the database *exclusively*
(the same lock a running agent server holds), so each test builds a file, closes it, and then
drives ``main()`` exactly as an operator would.
"""

from __future__ import annotations

import gc

import pytest
from rb2.history.tables import CONVERSATIONS, CORE_SCHEMA, MESSAGES, now_utc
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


# --- purge: the argument surface refuses a policy that cannot run --------------------------------
#
# Every check below runs before the database is opened, so these drive `main()` without a file —
# what an operator typing the command wrong actually hits.


@pytest.fixture()
def no_aggregate(monkeypatch):
    """The plain single-instance deployment: a purge is a purge, not an eviction."""
    monkeypatch.delenv("RAGBITS_AGGREGATE_URL", raising=False)
    monkeypatch.delenv("RAGBITS_AGGREGATE_TOKEN", raising=False)


def _purge_error(argv: list[str]) -> None:
    """Drive `main()` the way an operator typed it and assert argparse refused it — the caller
    reads capsys for the wording, which is the part worth pinning."""
    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert exc.value.code == 2  # argparse's usage error, not a traceback


def test_purge_without_a_ttl_is_refused(db_path, no_aggregate, capsys):
    """Retention is opt-in: a bare `purge` that deleted everything by default would be the worst
    possible reading of the command."""
    _purge_error(["purge"])
    assert "--journal-idle-days" in capsys.readouterr().err


def test_purge_refuses_a_keep_without_a_journal_ttl(db_path, no_aggregate, capsys):
    """K is the grain of a policy, not a policy — accepted silently, the operator would believe a
    prune is running."""
    _purge_error(["purge", "--journal-keep-checkpoints", "3"])
    assert "only means something with --journal-idle-days" in capsys.readouterr().err


def test_purge_refuses_keeping_no_checkpoints(db_path, no_aggregate, capsys):
    _purge_error(["purge", "--journal-idle-days", "30", "--journal-keep-checkpoints", "0"])
    assert "at least 1" in capsys.readouterr().err


def test_purge_refuses_a_journal_ttl_the_memory_class_would_pre_empt(db_path, no_aggregate, capsys):
    """The same no-op the policy refuses, caught at the flag the operator actually typed."""
    _purge_error(["purge", "--memory-idle-days", "30", "--journal-idle-days", "30"])
    assert "must be shorter than --memory-idle-days" in capsys.readouterr().err


def test_purge_refuses_pruning_under_an_aggregate(db_path, monkeypatch, capsys):
    """With an aggregate the purge is eviction, and a locally pruned row comes straight back on
    the next local-first read."""
    monkeypatch.setenv("RAGBITS_AGGREGATE_URL", "https://aggregate.example")
    monkeypatch.setenv("RAGBITS_AGGREGATE_TOKEN", "t0ken")
    _purge_error(["purge", "--journal-idle-days", "30"])
    assert "drop --journal-idle-days" in capsys.readouterr().err


def test_purge_reports_each_class_it_would_touch(db_path, no_aggregate, capsys):
    """The happy path, dry: the summary an operator reads before running it for real."""
    _build(db_path)
    main(["purge", "--replay-ttl-days", "30", "--journal-idle-days", "10", "--dry-run"])
    out = capsys.readouterr().out
    assert out.startswith("would purge: replay of 0, memory of 0 and journal of 0 conversation(s)")
