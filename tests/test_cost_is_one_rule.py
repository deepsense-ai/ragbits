"""One cost rule, two readers: the CLI report and the analytics dashboard price a call identically.

@nb/adr/0027 puts cost behind *one* implementation. Both readers do resolve the price through
:mod:`rb2.history.pricing`, but each used to read the raw ``llm_calls`` row itself — and the two
readings disagreed on exactly the rows a seeder never produces: a missing or malformed
``created_at``, an explicit ``None`` token count. There the dashboard reported an unpriced call and
the CLI report raised, so the same database answered two different things.

``test_analytics.py`` already cross-checks the two totals, but only over *seeded* data, which is
well-formed by construction. These tests hand both readers the awkward rows on purpose, and assert
the shared seam is where the reading happens.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from rb2.analytics.scan import scan
from rb2.history.pricing import ModelPrice, call_row_cost_usd
from rb2.history.stores.base import HistoryStore
from rb2.history.tables import CONVERSATIONS, LLM_CALLS, TURNS

NOW = datetime(2026, 8, 1, 12, 0, tzinfo=timezone.utc)
PRICED = ("openai", "gpt-4o-mini")  # in MODEL_PRICING


def _turn(**overrides) -> dict:
    row = {
        "sdk": "agent",
        "provider": PRICED[0],
        "model": PRICED[1],
        "input_tokens": 100,
        "output_tokens": 20,
        "total_tokens": None,
        "cached_tokens": None,
        "tool_calls": 0,
        "latency_ms": 500,
        "status": "ok",
        "error": None,
        "raw": {},
        "actor_user_id": "user-1",
        "created_at": NOW,
    }
    row.update(overrides)
    return row


def _write(db, tenant: str, conversation_id: str, calls: list[dict], turn: dict | None = None) -> None:
    """One conversation with one turn and the given ``llm_calls`` rows, verbatim."""
    with db.write_sync() as txn:
        txn.put(
            CONVERSATIONS,
            (tenant, conversation_id),
            {
                "sdk": "agent",
                "user_id": "user-1",
                "agent_id": None,
                "status": "active",
                "title": None,
                "provider_session_id": None,
                "metadata": {},
                "created_at": NOW,
                "updated_at": NOW,
            },
        )
        txn.put(TURNS, (tenant, conversation_id, 0, 0), turn or _turn())
        for call_index, row in enumerate(calls):
            txn.put(LLM_CALLS, (tenant, conversation_id, 0, call_index), row)


def _call(**overrides) -> dict:
    row = {
        "sdk": "agent",
        "provider": PRICED[0],
        "model": PRICED[1],
        "agent_id": None,
        "provider_response_id": "resp-0",
        "input_tokens": 1_000,
        "output_tokens": 100,
        "cached_tokens": None,
        "cache_write_tokens": None,
        "raw": {},
        "created_at": NOW,
    }
    row.update(overrides)
    return row


def _report_cost(db, tenant: str) -> float | None:
    rows = cost_by_model(db, tenant)
    known = [row["cost_usd"] for row in rows if row["cost_usd"] is not None]
    return sum(known) if known else None


def _dashboard_cost(db, tenant: str) -> float | None:
    known = [fact.cost_usd for fact in scan(db, tenant).turns if fact.cost_usd is not None]
    return sum(known) if known else None


# --- the shared seam ------------------------------------------------------------------------------


def test_the_seam_prices_a_well_formed_row() -> None:
    # 1000 input @ $0.15/Mtok + 100 output @ $0.60/Mtok
    assert call_row_cost_usd(_call()) == pytest.approx((1_000 * 0.15 + 100 * 0.60) / 1e6)


def test_the_seam_reads_a_missing_token_count_as_zero_not_as_a_crash() -> None:
    assert call_row_cost_usd(_call(input_tokens=None, output_tokens=None)) == 0.0
    assert call_row_cost_usd({"provider": PRICED[0], "model": PRICED[1], "created_at": NOW}) == 0.0


def test_the_seam_leaves_a_call_it_cannot_date_unpriced() -> None:
    assert call_row_cost_usd(_call(created_at="malformed")) is None
    assert call_row_cost_usd({"provider": PRICED[0], "model": PRICED[1]}) is None


def test_the_seam_leaves_a_call_with_no_price_row_unpriced() -> None:
    assert call_row_cost_usd(_call(model="gpt-4o")) is None


def test_the_seam_leaves_a_naive_timestamp_unpriced_rather_than_raising() -> None:
    """A naive datetime is the one *datetime* the seam cannot use: prices are versioned by a
    tz-aware ``effective_from``, so comparing the two raises, and assuming a zone could move the
    call across a price boundary. It reads as undated, like a missing or malformed instant.

    A *stored* row cannot reach here naive — the value codec refuses one (next test). This arm
    guards the other callers: a fixture, an import, a caller-built dict."""
    assert call_row_cost_usd(_call(created_at=NOW.replace(tzinfo=None))) is None


def test_a_naive_instant_never_reaches_storage_in_the_first_place(db, tenant) -> None:
    """Why the naive arm above is defence in depth, not the main line: the write fails first.

    Worth pinning because it is the reason a row read back from the database always carries a
    comparable instant — a property the pricing rule leans on, enforced two layers below it."""
    with pytest.raises(ValueError, match="tzinfo=None"), db.write_sync() as txn:
        txn.put(LLM_CALLS, (tenant, "c-naive", 0, 0), _call(created_at=NOW.replace(tzinfo=None)))


def test_a_price_row_must_carry_a_real_instant() -> None:
    """The registry is the consumer's extension point, and a naive ``effective_from`` there does not
    mis-price its own model — it raises on every call the comparison reaches. Caught at registration."""
    with pytest.raises(ValueError, match="timezone-aware"):
        ModelPrice("acme", "m1", datetime(2026, 1, 1), 1.0, 2.0)


# --- the two readers agree on the rows a seeder never writes ---------------------------------------


def test_a_call_with_a_malformed_timestamp_is_unpriced_in_both_readers(db, tenant) -> None:
    _write(db, tenant, "c-malformed", [_call(created_at="malformed")])

    assert _report_cost(db, tenant) == _dashboard_cost(db, tenant) is None


def test_a_call_with_no_timestamp_at_all_is_unpriced_in_both_readers(db, tenant) -> None:
    row = _call()
    del row["created_at"]
    _write(db, tenant, "c-undated", [row])

    assert _report_cost(db, tenant) == _dashboard_cost(db, tenant) is None


def test_null_token_counts_read_as_zero_in_both_readers(db, tenant) -> None:
    _write(db, tenant, "c-null-tokens", [_call(input_tokens=None, output_tokens=None)])

    assert _report_cost(db, tenant) == _dashboard_cost(db, tenant) == 0.0


def test_an_undatable_call_does_not_hide_the_priced_ones_beside_it(db, tenant) -> None:
    """A whole model group must not vanish (or crash) because one of its rows is unreadable."""
    _write(db, tenant, "c-mixed", [_call(), _call(provider_response_id="resp-1", created_at=None)])

    expected = (1_000 * 0.15 + 100 * 0.60) / 1e6
    assert _report_cost(db, tenant) == pytest.approx(expected)
    assert _dashboard_cost(db, tenant) == pytest.approx(expected)
    assert sum(fact.unpriced_calls for fact in scan(db, tenant).turns) == 1


def test_the_actor_split_prices_through_the_same_seam(db, tenant) -> None:
    _write(db, tenant, "c-actor", [_call(), _call(provider_response_id="resp-1", created_at="malformed")])

    by_actor = cost_by_actor(db, tenant)
    assert [row["actor_user_id"] for row in by_actor] == ["user-1"]
    assert by_actor[0]["cost_usd"] == pytest.approx(_report_cost(db, tenant))


# --- token composition, the other rule both readers share ------------------------------------------


def test_a_turn_with_null_token_counts_folds_to_zero_rather_than_raising() -> None:
    assert total_tokens({"total_tokens": None, "input_tokens": None, "output_tokens": None}) == 0
    assert total_tokens({"total_tokens": None, "input_tokens": 10, "output_tokens": None}) == 10
    assert total_tokens({"total_tokens": 7, "input_tokens": None, "output_tokens": None}) == 7


def test_both_readers_fold_a_null_token_turn_the_same_way(db, tenant) -> None:
    _write(db, tenant, "c-null-turn", [_call()], turn=_turn(input_tokens=None, output_tokens=None))

    facts = scan(db, tenant).turns
    assert overview(db, tenant)["total_tokens"] == sum(fact.total_tokens for fact in facts) == 0
