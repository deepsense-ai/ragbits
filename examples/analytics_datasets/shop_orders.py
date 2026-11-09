"""Analytics configured for domain data: a shop's orders, with no conversation read model at all.

The second of two configurations the Analytics page renders from the same console build. Nothing
about it resembles a conversation: orders have regions, categories, money and refunds, and the
native facts are turned off (``native=False``), so the page shows only what this application
declared. Compare :mod:`support_desk`.

The provider is synchronous, as a provider over a blocking database client would be. The library
runs it off the event loop; it polls ``context.cancelled()`` between chunks, which is how a closed
browser tab or an exceeded deadline reaches it — a thread cannot be interrupted, only told.

Run it under the launcher — the dataset routes answer only a launcher-signed call. The steps are
in ``README.md`` next to this file.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from typing import Any

import rb2
from rb2.web import WebChannel
from rb2.analytics import (
    Column,
    Dataset,
    DatasetAccessDenied,
    DatasetContext,
    DatasetQuery,
    DatasetResult,
    DefaultPanel,
    Metric,
    TimeBucket,
    analytics,
)

EPOCH = datetime(2026, 6, 1, tzinfo=timezone.utc)
REGIONS = ("emea", "amer", "apac")
CATEGORIES = ("books", "garden", "kitchen", "toys")

#: An application's own, stricter rule: operators the launcher admitted, minus these. Empty here;
#: shown so the seam is visible — it can narrow access, never widen it.
BLOCKED_OPERATORS: frozenset[str] = frozenset()


def orders(count: int = 600) -> list[dict[str, Any]]:
    rng = random.Random(11)
    rows = []
    for index in range(count):
        items = rng.randint(1, 6)
        rows.append(
            {
                "order_id": f"ord-{index:05d}",
                "placed_on": EPOCH + timedelta(hours=5 * index),
                "region": REGIONS[index % len(REGIONS)],
                "category": rng.choice(CATEGORIES),
                "items": items,
                "total_usd": round(items * rng.uniform(4.5, 80.0), 2),
                "refunded": rng.random() < 0.06,
            }
        )
    return rows


def shop_orders(query: DatasetQuery, context: DatasetContext) -> DatasetResult:
    if context.operator in BLOCKED_OPERATORS:
        raise DatasetAccessDenied("this operator may not read order data")
    rows = orders()
    matched: list[dict[str, Any]] = []
    for offset in range(0, len(rows), 100):
        if context.cancelled():
            return DatasetResult(
                rows=matched[: query.limit],
                truncated=len(matched) > query.limit,
                complete=False,
                stop_reason=context.stop_reason(),
            )
        matched.extend(row for row in rows[offset : offset + 100] if query.matches(row))
    kept = [row for row in matched if not row["refunded"]]
    return DatasetResult(
        # Newest first, so a truncated answer keeps the most recent orders.
        rows=sorted(matched, key=lambda row: row["placed_on"], reverse=True)[: query.limit],
        truncated=len(matched) > query.limit,
        total_rows=len(matched),
        metrics={
            "revenue_usd": round(sum(row["total_usd"] for row in kept), 2),
            "orders": len(matched),
            "refund_rate": (len(matched) - len(kept)) / len(matched) if matched else None,
        },
    )


ORDERS = Dataset(
    id="shop.orders",
    title="Orders",
    description="One row per order. Refunded orders are excluded from revenue.",
    columns=[
        Column("order_id", "string", title="Order", role="identifier"),
        Column("placed_on", "datetime", title="Placed", role="time", filters=("gte", "lt")),
        Column("region", "string", title="Region", role="category", filters=("eq", "in")),
        Column("category", "string", title="Category", role="category", filters=("eq", "in")),
        Column("items", "integer", title="Items", role="value", filters=("gte",)),
        Column("total_usd", "float", title="Total (USD)", role="value"),
        Column("refunded", "boolean", title="Refunded", role="category", filters=("eq",)),
    ],
    metrics=[
        Metric("revenue_usd", "revenue", format="currency_usd"),
        Metric("orders", "orders"),
        Metric("refund_rate", "refunded", format="percent"),
    ],
    panels=[
        DefaultPanel(
            id="revenue-by-week",
            title="Revenue per week by region",
            plugin="Y Line",
            columns=("total_usd",),
            group_by=("week",),
            split_by=("region",),
            filter=(("refunded", "==", False),),
            time_bucket=TimeBucket("placed_on", "W", name="week"),
            width=12,
        ),
        DefaultPanel(
            id="category-mix",
            title="Orders and items by category",
            plugin="X Bar",
            columns=("order_id", "items"),
            group_by=("category",),
            aggregates={"order_id": "count", "items": "sum"},
        ),
        DefaultPanel(
            id="largest-orders",
            title="Largest orders",
            columns=("order_id", "placed_on", "region", "category", "total_usd", "refunded"),
            sort=(("total_usd", "desc"),),
        ),
    ],
    provider=shop_orders,
    default_limit=500,
)


def build_app() -> rb2.RagbitsApp:
    app = rb2.create_app().add_channel(WebChannel().set_welcome(title="Shop"))
    # An orders application: its analytics are its datasets, not the conversation read model.
    app.configure([analytics(datasets=[ORDERS], native=False)])
    return app


if __name__ == "__main__":
    build_app().run()
