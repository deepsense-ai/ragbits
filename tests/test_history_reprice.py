"""``ragbits history reprice``: stamp the cost a row would have been given at write time (ADR 0124)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone

import pytest
from rb2.db import Database
from rb2.history import pricing
from rb2.history.reprice import reprice
from rb2.history.retention import delete_tenant, erase_conversation
from rb2.history.tables import CONVERSATIONS, LLM_CALLS, TURNS

NOW = datetime(2026, 8, 1, 12, 0, tzinfo=timezone.utc)


def _call(**overrides: object) -> dict:
    row: dict = {
        "sdk": "agent",
        "provider": "openai",
        "model": "gpt-4o-mini",
        "input_tokens": 1_000_000,
        "output_tokens": 0,
        "cached_tokens": None,
        "cache_write_tokens": None,
        "raw": {},
        "created_at": NOW,
    }
    row.update(overrides)
    return row


def _write(db: Database, tenant: str, conversation_id: str, calls: list[dict]) -> None:
    with db.write_sync() as txn:
        txn.put(
            CONVERSATIONS,
            (tenant, conversation_id),
            {"sdk": "agent", "user_id": "u", "status": "active", "created_at": NOW, "updated_at": NOW},
        )
        txn.put(TURNS, (tenant, conversation_id, 0, 0), {"sdk": "agent", "status": "ok"})
        for index, call in enumerate(calls):
            txn.put(LLM_CALLS, (tenant, conversation_id, 0, index), call)


def _stamps(db: Database, tenant: str, conversation_id: str) -> list[tuple[object, object]]:
    with db.read() as view:
        return [
            (row.get("cost_usd", "absent"), row.get("price_ref"))
            for _, row in view.prefix(LLM_CALLS, tenant, conversation_id)
        ]


def _before_next_write(db: Database, monkeypatch: pytest.MonkeyPatch, change: Callable[[], None]) -> None:
    """Commit another operation after the repricer's scan, before it acquires the write slot."""
    original = Database.write_sync

    def write(db_self, *args, **kwargs):
        if db_self is db:
            monkeypatch.setattr(Database, "write_sync", original)
            change()
        return original(db_self, *args, **kwargs)

    # Restore the class descriptor, leaving the session-scoped instance free of method shadows.
    monkeypatch.setattr(Database, "write_sync", write)


def test_reprice_stamps_rows_written_before_the_stamp_and_leaves_stamped_ones_alone(db: Database, tenant: str) -> None:
    _write(db, tenant, "c", [_call(), _call(cost_usd=9.0, price_ref="registry:x"), _call(model="gpt-4o-2099")])

    report = reprice(db, tenant)

    assert (report.visited, report.stamped, report.unpriced) == (2, 1, 1)
    assert _stamps(db, tenant, "c") == [
        (pytest.approx(0.15), "registry:openai/gpt-4o-mini@2026-01-01T00:00:00+00:00"),
        (9.0, "registry:x"),
        (None, None),
    ]


def test_reprice_all_revisits_stamped_rows_with_the_registry_of_today(
    db: Database, tenant: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(db, tenant, "c", [_call(cost_usd=9.0, price_ref="registry:x"), _call(cost_usd=None, price_ref=None)])
    monkeypatch.setattr(
        pricing, "MODEL_PRICING", [pricing.ModelPrice("openai", "gpt-4o-mini", NOW.replace(month=1), 2.0, 4.0)]
    )

    report = reprice(db, tenant, all_rows=True)

    assert (report.visited, report.stamped, report.unpriced) == (2, 2, 0)
    assert [cost for cost, _ in _stamps(db, tenant, "c")] == [pytest.approx(2.0), pytest.approx(2.0)]


def test_reprice_is_scoped_to_the_tenant_it_was_asked_for(db: Database, tenant: str, tenant2: str) -> None:
    _write(db, tenant, "c", [_call()])
    _write(db, tenant2, "c", [_call()])

    reprice(db, tenant)

    assert _stamps(db, tenant2, "c") == [("absent", None)]


@pytest.mark.parametrize("usage", ["delete", "tombstone"])
@pytest.mark.parametrize("all_rows", [False, True])
def test_reprice_does_not_restore_erased_calls(
    db: Database, tenant: str, monkeypatch: pytest.MonkeyPatch, usage: str, all_rows: bool
) -> None:
    call = _call(raw={"private": "erase me"}, provider_response_id="identifying-response", agent_id="private-agent")
    if all_rows:
        call.update(cost_usd=9.0, price_ref="registry:old")
    _write(db, tenant, "c", [call])
    _before_next_write(db, monkeypatch, lambda: erase_conversation(db, tenant, "c", usage=usage))

    report = reprice(db, tenant, all_rows=all_rows)

    assert (report.visited, report.stamped, report.unpriced) == (0, 0, 0)
    with db.read() as view:
        assert view.get(CONVERSATIONS, (tenant, "c"))["status"] == "deleted"
        assert view.prefix(LLM_CALLS, tenant, "c") == []
        retained = view.prefix(LLM_CALLS, tenant)
    if usage == "delete":
        assert retained == []
    else:
        assert len(retained) == 1
        key, row = retained[0]
        assert key[1].startswith("deleted:")
        assert row["raw"] is row["provider_response_id"] is row["agent_id"] is None
        assert row.get("cost_usd") == (9.0 if all_rows else None)
        # Anonymous billing rows have no conversation registry entry, but remain repricable.
        assert reprice(db, tenant, all_rows=all_rows).stamped == 1
        assert _stamps(db, tenant, key[1])[0][0] == pytest.approx(0.15)


def test_reprice_does_not_restore_a_deleted_tenants_calls(db: Database, tenant: str, monkeypatch) -> None:
    _write(db, tenant, "c", [_call(cost_usd=9.0, price_ref="registry:old")])
    _before_next_write(db, monkeypatch, lambda: delete_tenant(db, tenant))

    report = reprice(db, tenant, all_rows=True)

    assert (report.visited, report.stamped, report.unpriced) == (0, 0, 0)
    with db.read() as view:
        assert view.prefix(LLM_CALLS, tenant) == []


@pytest.mark.parametrize("all_rows", [False, True])
def test_reprice_uses_current_call_fields_after_another_writer_commits(
    db: Database, tenant: str, monkeypatch: pytest.MonkeyPatch, all_rows: bool
) -> None:
    _write(db, tenant, "c", [_call(raw={"private": "old payload"})])

    def correct_call() -> None:
        with db.write_sync() as txn:
            row = txn.get(LLM_CALLS, (tenant, "c", 0, 0))
            row.update(input_tokens=2_000_000, raw=None, correction="keep this")
            txn.put(LLM_CALLS, (tenant, "c", 0, 0), row)

    _before_next_write(db, monkeypatch, correct_call)

    report = reprice(db, tenant, all_rows=all_rows)

    assert (report.visited, report.stamped, report.unpriced) == (1, 1, 0)
    with db.read() as view:
        row = view.get(LLM_CALLS, (tenant, "c", 0, 0))
    assert row["input_tokens"] == 2_000_000
    assert row["raw"] is None
    assert row["correction"] == "keep this"
    assert row["cost_usd"] == pytest.approx(0.3)


@pytest.mark.parametrize("all_rows", [False, True])
def test_overlapping_reprice_preserves_a_new_stamp_unless_all_was_requested(
    db: Database, tenant: str, monkeypatch: pytest.MonkeyPatch, all_rows: bool
) -> None:
    _write(db, tenant, "c", [_call()])

    def finish_other_reprice() -> None:
        assert reprice(db, tenant).stamped == 1
        monkeypatch.setattr(
            pricing, "MODEL_PRICING", [pricing.ModelPrice("openai", "gpt-4o-mini", NOW.replace(month=1), 2.0, 4.0)]
        )

    _before_next_write(db, monkeypatch, finish_other_reprice)

    report = reprice(db, tenant, all_rows=all_rows)

    assert (report.visited, report.stamped, report.unpriced) == ((1, 1, 0) if all_rows else (0, 0, 0))
    assert _stamps(db, tenant, "c")[0][0] == pytest.approx(2.0 if all_rows else 0.15)
