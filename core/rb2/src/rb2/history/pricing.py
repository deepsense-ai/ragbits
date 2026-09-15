"""Model pricing: USD per million tokens, per (provider, model), versioned by effective date.

Prices are code, not rows: a registry seeded from a snapshot of LiteLLM's price map
(``core/rb2-db/analytics/prices.json``, refreshed by ``bin/update_prices.py`` — ADR 0123),
extended or overridden by the consumer via :func:`register_pricing`. :func:`resolve_price` picks
the newest row whose ``effective_from`` is not newer than the moment being priced, so price
changes never rewrite history. No match means cost is *unknown* (``None``), deliberately visible
rather than silently zero. The arithmetic and the lookup live in the shared Rust crate; this
module is its Python face.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from rb2.db.analytics import calculate, pricing_row


@dataclass(frozen=True)
class ModelPrice:
    """One price version for one (provider, model). Field names mirror the old SQL columns.

    ``None`` cache rates mean "bill at the plain input rate", exactly like the old view's
    ``COALESCE(..., input_usd_per_mtok)``.

    ``effective_from`` must be timezone-aware. Stored call instants are UTC-aware (``now_utc``),
    and :func:`resolve_price` compares the two directly, so one naive price row does not mis-price
    its own model — it raises on *every* call of *every* model the comparison reaches. Rejecting it
    here keeps that failure at the registration the consumer can fix, not in a report days later.
    """

    provider: str
    model: str
    effective_from: datetime
    input_usd_per_mtok: float
    output_usd_per_mtok: float
    cached_input_usd_per_mtok: float | None = None  # cache-read rate; None => bill as input
    cache_write_usd_per_mtok: float | None = None  # cache-creation rate; None => bill as input

    def __post_init__(self) -> None:
        if self.effective_from.tzinfo is None:
            raise ValueError(
                f"effective_from must be timezone-aware: {self.provider}/{self.model} "
                f"at {self.effective_from!r}. A naive instant has no defined UTC boundary, so the "
                f"date a price takes effect would depend on the reader's clock."
            )


#: Default versions come from the shared crate; applications can still mutate or extend this list.
MODEL_PRICING: list[ModelPrice] = [
    ModelPrice(**{**row, "effective_from": datetime.fromisoformat(row["effective_from"].replace("Z", "+00:00"))})
    for row in calculate("seed_prices")
]


def register_pricing(rows: list[ModelPrice]) -> None:
    """Extend the registry — the consumer's real pricing source replacing/extending the seed.

    A row with the same (provider, model, effective_from) as an existing one *overrides* it;
    otherwise rows accumulate as additional price versions. The seed's own rows are dated at the
    snapshot they came from (the first one 2026-01-01), so a consumer's rate must carry an
    ``effective_from`` no earlier than that to be the version in force from then on — a row dated
    before the seed's is exactly that, an earlier version, and the seed row takes over on its date.
    """
    for row in rows:
        key = (row.provider, row.model, row.effective_from)
        for i, existing in enumerate(MODEL_PRICING):
            if (existing.provider, existing.model, existing.effective_from) == key:
                MODEL_PRICING[i] = row
                break
        else:
            MODEL_PRICING.append(row)


def resolve_price(provider: str | None, model: str | None, at: datetime) -> ModelPrice | None:
    """The price version applicable to a call made at ``at`` — the newest row with
    ``effective_from <= at`` — or ``None`` when the model has no pricing (cost unknown).

    ``at`` must be timezone-aware, like every registered ``effective_from``; a naive one raises
    rather than being read under an assumed zone. Callers reading a *stored row* should go through
    :func:`call_row_cost_usd`, which turns an instant it cannot use into an unpriced call.
    """
    if at.tzinfo is None:
        raise TypeError("can't compare offset-naive and offset-aware datetimes")
    index = calculate("resolve_price", {"prices": MODEL_PRICING, "provider": provider, "model": model, "at": at})
    return MODEL_PRICING[index] if index is not None else None


def call_cost_usd(
    price: ModelPrice | None,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int | None,
    cache_write_tokens: int | None,
) -> float | None:
    """One call's USD cost under ``price`` — the old ``v_cost`` arithmetic; ``None`` price
    means ``None`` cost (the call still appears in reports, visibly unpriced)."""
    return calculate(
        "call_cost",
        {
            "price": price,
            "row": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cached_tokens": cached_tokens,
                "cache_write_tokens": cache_write_tokens,
            },
        },
    )


def price_calls(rows: list[dict]) -> list[tuple[float | None, str | None]]:
    """The stamp-time rule (ADR 0124) over a batch of ``llm_calls`` rows: each row's ``cost_usd`` and
    ``price_ref``, in one crossing of the registry.

    A registry row in force at the call's instant is the operator's word and wins
    (``registry:<provider>/<model>@<effective_from>``); a call the registry cannot price — no row
    for its model, or no usable instant — answers the cost the framework itself reported
    (``reported:<sdk>``); a call with neither is ``(None, None)``: unpriced, visibly, never zero.

    A call that cannot be dated cannot take a registry price: prices are versioned by
    ``effective_from``, so with no instant there is no version to apply. *Cannot be dated* covers a
    naive datetime too — it is an instant only under an assumed zone, and guessing that zone would
    move the call across a price boundary. A row read back from the database is never naive (the
    value codec refuses one), so that arm is for rows built by a caller, a fixture, or an import. A
    stored ``None`` token count means the provider reported nothing on that axis, which bills as 0
    rather than refusing to price the call.

    Batched because the seed is thousands of price rows and every crossing serialises all of them.
    """
    if not rows:
        return []
    stamped = calculate("price_calls", {"prices": MODEL_PRICING, "rows": [pricing_row(row) for row in rows]})
    return [(stamp["cost_usd"], stamp["price_ref"]) for stamp in stamped]


def price_call(row: dict) -> tuple[float | None, str | None]:
    """:func:`price_calls` for one row."""
    return price_calls([row])[0]


def call_row_cost_usd(row: dict) -> float | None:
    """What a stored ``llm_calls`` row says it cost — the one rule every reader sums by.

    Public and shared because these rows have two readers — the ``ragbits history`` report
    (:mod:`rb2.history.aggregate`) and the analytics turn facts (``rb2.analytics.turns``) — and
    ADR 0022 gives cost one implementation. Pricing happened when the row was written
    (:func:`price_calls`, ADR 0124); a stored ``None``, or a row from before the stamp with no key at
    all, is an unpriced call — never re-priced here, never zero — until ``ragbits history reprice``
    visits it.
    """
    return row.get("cost_usd")
