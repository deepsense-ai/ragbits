"""Log what each answer cost, and warn about the expensive ones.

Ragbits already records every model call with its tokens and price. The analytics extension adds them up
in the console. This file reports each answer as it happens.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from config import config
from rb2.ext import Extension, Turn, TurnHooks
from rb2.ext.turn import price_calls

logger = logging.getLogger("uvicorn.error.answer_cost")  # under the server's logger, so it is printed


def warning_limit() -> float | None:
    """ANSWER_COST_WARNING_USD as a number. A mistyped limit stops the start instead of never warning."""
    text = config.answer_cost_warning_usd
    return float(text) if text else None


def describe(calls: list[dict[str, Any]]) -> tuple[float | None, str]:
    """An answer's price, and a line about it. The price is None when any of its calls has none."""
    now = datetime.now(timezone.utc)  # a price has a start date, so a call without a time has no price
    prices = [price for price, _ in price_calls([{"created_at": now, **call} for call in calls])]
    total = None if None in prices or not prices else sum(prices)
    tokens = {kind: sum(call.get(f"{kind}_tokens") or 0 for call in calls) for kind in ("input", "cached", "output")}
    models = ", ".join(sorted({call.get("model") or "unknown" for call in calls})) or "no model"
    price = "unpriced" if total is None else f"${total:.4f}"
    counts = ", ".join(f"{count} {kind}" for kind, count in tokens.items())
    return total, f"{price} for {len(calls)} model calls ({models}): {counts} tokens"


class CostHooks(TurnHooks):
    def __init__(self, limit: float | None) -> None:
        self.limit = limit

    async def after_commit(self, ctx: Any, turn_index: int, emit: Any) -> None:
        total, line = describe(ctx.llm_calls)
        where = f"conversation {ctx.conversation_id}, turn {turn_index}"
        if self.limit is not None and total is not None and total > self.limit:
            logger.warning("Expensive answer, over $%s: %s [%s]", self.limit, line, where)
        else:
            logger.info("Answer cost: %s [%s]", line, where)


def setup(app: Any) -> None:
    app.configure([Extension("answer_cost", turn=Turn(hooks=CostHooks(warning_limit())))])
