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
from datetime import datetime, timezone


@dataclass(frozen=True)
class ModelPrice:
    """One price version for one (provider, model). Field names mirror the old SQL columns.

    ``None`` cache rates mean "bill at the plain input rate", exactly like the old view's
    ``COALESCE(..., input_usd_per_mtok)``.
    """

    provider: str
    model: str
    effective_from: datetime
    input_usd_per_mtok: float
    output_usd_per_mtok: float
    cached_input_usd_per_mtok: float | None = None  # cache-read rate; None => bill as input
    cache_write_usd_per_mtok: float | None = None  # cache-creation rate; None => bill as input


_SEED_EFFECTIVE = datetime(2026, 1, 1, tzinfo=timezone.utc)

#: Seed: list prices (2026-07) for the models the demo uses. Each model is seeded under BOTH the
#: alias and the dated snapshot id, because a usage row carries whichever id the provider resolved
#: the request to — for OpenAI that is the dated form, never the alias the caller asked for. Seeding
#: only the alias priced nothing: every call came back `cost_usd = NULL`, visibly unpriced rather
#: than silently $0, but no cost figure at all. Seed both forms for any model added from here on.
MODEL_PRICING: list[ModelPrice] = [
    ModelPrice("openai", "gpt-4o-mini", _SEED_EFFECTIVE, 0.15, 0.60, 0.075, None),
    ModelPrice("openai", "gpt-4o-mini-2024-07-18", _SEED_EFFECTIVE, 0.15, 0.60, 0.075, None),
    ModelPrice("anthropic", "claude-haiku-4-5", _SEED_EFFECTIVE, 1.00, 5.00, 0.10, 1.25),
    ModelPrice("anthropic", "claude-haiku-4-5-20251001", _SEED_EFFECTIVE, 1.00, 5.00, 0.10, 1.25),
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
    ``effective_from <= at`` — or ``None`` when the model has no pricing (cost unknown)."""
    best: ModelPrice | None = None
    for row in MODEL_PRICING:
        if row.provider != provider or row.model != model or row.effective_from > at:
            continue
        if best is None or row.effective_from > best.effective_from:
            best = row
    return best


def call_cost_usd(
    price: ModelPrice | None,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int | None,
    cache_write_tokens: int | None,
) -> float | None:
    """One call's USD cost under ``price`` — the old ``v_cost`` arithmetic; ``None`` price
    means ``None`` cost (the call still appears in reports, visibly unpriced)."""
    if price is None:
        return None
    return (
        input_tokens * price.input_usd_per_mtok
        + output_tokens * price.output_usd_per_mtok
        + (cached_tokens or 0)
        * (price.cached_input_usd_per_mtok if price.cached_input_usd_per_mtok is not None else price.input_usd_per_mtok)
        + (cache_write_tokens or 0)
        * (price.cache_write_usd_per_mtok if price.cache_write_usd_per_mtok is not None else price.input_usd_per_mtok)
    ) / 1e6
