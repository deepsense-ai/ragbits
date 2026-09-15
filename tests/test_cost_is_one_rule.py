"""One cost rule, one moment: a call is priced when its row is written, and every reader sums.

ADR 0022 puts cost behind *one* implementation; ADR 0124 puts it at *one* moment. The store
stamps ``cost_usd`` and ``price_ref`` through :func:`rb2.history.pricing.price_calls`, and the
CLI report and the analytics dashboard read the stamped figure — neither prices a row itself, so
the two cannot disagree, and a price edit never moves a number already reported.

``test_analytics.py`` cross-checks the two totals over *seeded* data, which is well-formed by
construction. These tests hand the seam the awkward rows on purpose — a missing or malformed
``created_at``, an explicit ``None`` token count, a model no registry lists — and pin what the
stamp says and what both readers then sum.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from rb2.analytics.scan import scan
from rb2.history.aggregate import cost_by_actor, cost_by_model, overview, total_tokens
from rb2.history.pricing import ModelPrice, call_row_cost_usd, price_call, price_calls
from rb2.history.stores.base import HistoryStore
from rb2.history.tables import CONVERSATIONS, LLM_CALLS, TURNS

NOW = datetime(2026, 8, 1, 12, 0, tzinfo=timezone.utc)
PRICED = ("openai", "gpt-4o-mini")  # in MODEL_PRICING
UNLISTED = "gpt-4o-2099"  # no price row, in any version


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


def _conversation() -> dict:
    return {
        "sdk": "agent",
        "user_id": "user-1",
        "agent_id": None,
        "status": "active",
        "title": None,
        "provider_session_id": None,
        "metadata": {},
        "created_at": NOW,
        "updated_at": NOW,
    }


def _write(db, tenant: str, conversation_id: str, calls: list[dict], turn: dict | None = None) -> None:
    """One conversation with one turn and the given ``llm_calls``, stamped as the store stamps them."""
    with db.write_sync() as txn:
        txn.put(CONVERSATIONS, (tenant, conversation_id), _conversation())
        txn.put(TURNS, (tenant, conversation_id, 0, 0), turn or _turn())
    HistoryStore(db).append_llm_calls(tenant, conversation_id, 0, calls)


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


# --- the stamp-time seam --------------------------------------------------------------------------


def test_the_seam_prices_a_well_formed_row_and_says_which_version_did() -> None:
    # 1000 input @ $0.15/Mtok + 100 output @ $0.60/Mtok
    cost, ref = price_call(_call())
    assert cost == pytest.approx((1_000 * 0.15 + 100 * 0.60) / 1e6)
    assert ref == "registry:openai/gpt-4o-mini@2026-01-01T00:00:00+00:00"


def test_the_seam_reads_a_missing_token_count_as_zero_not_as_a_crash() -> None:
    assert price_call(_call(input_tokens=None, output_tokens=None))[0] == 0.0
    assert price_call({"provider": PRICED[0], "model": PRICED[1], "created_at": NOW})[0] == 0.0


@pytest.mark.parametrize(
    "row",
    [
        _call(created_at="malformed"),
        {"provider": PRICED[0], "model": PRICED[1]},
        _call(model=UNLISTED),
        _call(created_at=NOW.replace(tzinfo=None)),
        _call(provider=None),
    ],
)
def test_the_seam_leaves_a_call_it_cannot_price_unpriced_rather_than_guessing(row: dict) -> None:
    assert price_call(row) == (None, None)


def test_the_seam_answers_the_reported_cost_only_when_the_registry_cannot() -> None:
    assert price_call(_call(model=UNLISTED, reported_cost_usd=0.5)) == (0.5, "reported:agent")
    assert price_call(_call(created_at="malformed", reported_cost_usd=0.5)) == (0.5, "reported:agent")
    assert price_call(_call(reported_cost_usd=0.5))[0] == pytest.approx((1_000 * 0.15 + 100 * 0.60) / 1e6)


def test_a_provider_prefixed_model_from_before_the_split_prices_as_its_bare_name() -> None:
    expected = price_call(_call())
    assert price_call(_call(model="openai/gpt-4o-mini")) == expected
    assert price_call(_call(provider=None, model="openai/gpt-4o-mini")) == expected


def test_the_batched_seam_answers_row_for_row_and_nothing_for_nothing() -> None:
    rows = [_call(), _call(model=UNLISTED), _call(created_at="malformed")]
    assert price_calls(rows) == [price_call(row) for row in rows]
    assert price_calls([]) == []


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


# --- what the store stamps is what both readers sum ----------------------------------------------


def test_the_store_stamps_cost_and_price_ref_and_both_readers_sum_them(db, tenant) -> None:
    _write(db, tenant, "c-stamped", [_call(), _call(provider_response_id="resp-1", model=UNLISTED)])

    with db.read() as view:
        rows = [row for _, row in view.prefix(LLM_CALLS, tenant, "c-stamped")]
    expected = (1_000 * 0.15 + 100 * 0.60) / 1e6
    assert [row["cost_usd"] for row in rows] == [pytest.approx(expected), None]
    assert [row["price_ref"] for row in rows] == ["registry:openai/gpt-4o-mini@2026-01-01T00:00:00+00:00", None]
    assert _report_cost(db, tenant) == pytest.approx(expected)
    assert _dashboard_cost(db, tenant) == pytest.approx(expected)
    assert sum(fact.unpriced_calls for fact in scan(db, tenant).turns) == 1


def test_readers_sum_the_stamp_and_never_reprice_a_row(db, tenant) -> None:
    with db.write_sync() as txn:
        txn.put(CONVERSATIONS, (tenant, "c-raw"), _conversation())
        txn.put(TURNS, (tenant, "c-raw", 0, 0), _turn())
        txn.put(LLM_CALLS, (tenant, "c-raw", 0, 0), _call(cost_usd=None, price_ref=None))
        txn.put(LLM_CALLS, (tenant, "c-raw", 0, 1), _call())
        txn.put(LLM_CALLS, (tenant, "c-raw", 0, 2), _call(model=UNLISTED, cost_usd=0.5, price_ref="reported:agent"))

    assert call_row_cost_usd(_call(cost_usd=None)) is None
    assert call_row_cost_usd(_call()) is None
    assert _report_cost(db, tenant) == _dashboard_cost(db, tenant) == 0.5
    assert sum(fact.unpriced_calls for fact in scan(db, tenant).turns) == 2


def test_a_row_from_before_the_stamp_is_unpriced_in_both_readers_until_repriced(db, tenant) -> None:
    with db.write_sync() as txn:
        txn.put(CONVERSATIONS, (tenant, "c-legacy"), _conversation())
        txn.put(TURNS, (tenant, "c-legacy", 0, 0), _turn())
        txn.put(LLM_CALLS, (tenant, "c-legacy", 0, 0), _call())

    assert _report_cost(db, tenant) == _dashboard_cost(db, tenant) is None


def test_null_token_counts_read_as_zero_in_both_readers(db, tenant) -> None:
    _write(db, tenant, "c-null-tokens", [_call(input_tokens=None, output_tokens=None)])

    assert _report_cost(db, tenant) == _dashboard_cost(db, tenant) == 0.0


def test_the_actor_split_sums_the_same_stamp(db, tenant) -> None:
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
