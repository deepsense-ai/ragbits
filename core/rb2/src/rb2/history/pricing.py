"""Model pricing: USD per million tokens, per (provider, model), versioned by effective date.

Replaces the old ``model_pricing`` seed table: prices are code now, not rows — a small
registry seeded with the demo models' list prices, extended (or overridden) by the consumer
via :func:`register_pricing`. Versioning semantics are unchanged from the SQL view's LATERAL
join: :func:`resolve_price` picks the newest row whose ``effective_from`` is not newer than
the moment being priced, so price changes never rewrite history. No match means cost is
*unknown* (``None``), deliberately visible rather than silently zero.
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
    otherwise rows accumulate as additional price versions.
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
    if at.tzinfo is None and any(row.provider == provider and row.model == model for row in MODEL_PRICING):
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


def call_row_cost_usd(row: dict) -> float | None:
    """One stored ``llm_calls`` row's USD cost — the single rule for reading a call into a price.

    Public and shared because these rows have two readers — the ``ragbits history`` report
    (:mod:`rb2.history.aggregate`) and the analytics turn facts (``rb2.analytics.turns``) — and
    ADR 0022 gives cost one implementation. Each used to unpack the row itself, and the two
    unpackings agreed only on well-formed rows: an undatable call read as unpriced on one side and
    raised on the other, so the same database answered two different things.

    A call that cannot be dated is *unpriced* (``None``), not free: prices are versioned by
    ``effective_from``, so with no instant there is no version to apply — the same "visible rather
    than silently zero" rule as an unknown model. *Cannot be dated* covers a naive datetime too — it
    is an instant only under an assumed zone, and guessing that zone would move the call across a
    price boundary. A row read back from the database is never naive (the value codec refuses one),
    so that arm is for rows built by a caller, a fixture, or an import. A stored ``None`` token count
    means the provider reported nothing on that axis, which bills as 0 rather than refusing to price
    the call.
    """
    return calculate("call_row_cost", {"prices": MODEL_PRICING, "row": pricing_row(row)})
