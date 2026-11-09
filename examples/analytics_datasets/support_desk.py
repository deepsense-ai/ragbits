"""Analytics configured for conversation-like data: a support desk's conversations.

One of two configurations the Analytics page renders from the same console build. This one keeps the
native conversation read model on *and* adds an application dataset shaped like conversations — one
row per support conversation, with a channel, a queue, satisfaction and handling time. Its
``conversation_tenant``/``conversation_id`` columns tell the console that a row names a conversation
it may open. Compare :mod:`shop_orders`, which is a different domain with native analytics off.

Nothing here is launcher, console or frontend code: the dataset is a descriptor plus a provider, and
``app.configure([analytics(datasets=[...])])`` is the whole integration.

Run it under the launcher — the dataset routes answer only a launcher-signed call. The steps are
in ``README.md`` next to this file.
"""

from __future__ import annotations

import asyncio
import random
from datetime import datetime, timedelta, timezone
from typing import Any

import rb2
from rb2.web import WebChannel
from rb2.analytics import (
    Column,
    Dataset,
    DatasetContext,
    DatasetQuery,
    DatasetResult,
    DefaultPanel,
    Metric,
    TimeBucket,
    analytics,
)

#: Fixed, so the fixture the console tests read is reproducible.
EPOCH = datetime(2026, 9, 1, tzinfo=timezone.utc)
CHANNELS = ("chat", "email", "slack")
QUEUES = ("billing", "access", "outage", "how-to")


def conversations(count: int = 240) -> list[dict[str, Any]]:
    """Synthetic support conversations. An application would read its own store here."""
    rng = random.Random(7)
    rows = []
    for index in range(count):
        started = EPOCH + timedelta(minutes=37 * index)
        resolved = rng.random() > 0.15
        rows.append(
            {
                "tenant_id": f"tenant-{index % 3}",
                "conversation_id": f"support-{index:04d}",
                "started_at": started,
                "channel": CHANNELS[index % len(CHANNELS)],
                "queue": rng.choice(QUEUES),
                "messages": rng.randint(2, 30),
                "handle_seconds": rng.randint(60, 5400),
                "csat": rng.randint(1, 5) if resolved else None,
                "resolved": resolved,
            }
        )
    return rows


async def support_conversations(query: DatasetQuery, context: DatasetContext) -> DatasetResult:
    """An async provider: filters in memory, stops cleanly when the caller goes away."""
    matched: list[dict[str, Any]] = []
    rows = conversations()
    for offset in range(0, len(rows), 50):
        if context.cancelled():
            return DatasetResult(
                rows=matched[: query.limit],
                truncated=len(matched) > query.limit,
                complete=False,
                stop_reason=context.stop_reason(),
            )
        matched.extend(row for row in rows[offset : offset + 50] if query.matches(row))
        await asyncio.sleep(0)
    rated = [row["csat"] for row in matched if row["csat"] is not None]
    # Metrics over every matching conversation, not over the rows the limit lets through.
    return DatasetResult(
        rows=matched[: query.limit],
        truncated=len(matched) > query.limit,
        total_rows=len(matched),
        metrics={
            "conversations": len(matched),
            "resolution_rate": sum(row["resolved"] for row in matched) / len(matched) if matched else None,
            "mean_csat": sum(rated) / len(rated) if rated else None,
        },
    )


SUPPORT = Dataset(
    id="support.conversations",
    title="Support conversations",
    description="One row per support conversation across chat, email and Slack.",
    columns=[
        Column("tenant_id", "string", title="Tenant", role="conversation_tenant"),
        Column("conversation_id", "string", title="Conversation", role="conversation_id"),
        Column("started_at", "datetime", title="Started", role="time", filters=("gte", "lt")),
        Column("channel", "string", title="Channel", role="category", filters=("eq", "in")),
        Column("queue", "string", title="Queue", role="category", filters=("eq", "in")),
        Column("messages", "integer", title="Messages", role="value"),
        Column("handle_seconds", "integer", title="Handling time (s)", role="value"),
        Column("csat", "integer", title="Satisfaction", role="value"),
        Column("resolved", "boolean", title="Resolved", role="category", filters=("eq",)),
    ],
    metrics=[
        Metric("conversations", "conversations"),
        Metric("resolution_rate", "resolved", format="percent"),
        Metric("mean_csat", "mean CSAT"),
    ],
    panels=[
        DefaultPanel(
            id="volume-by-channel",
            title="Conversations per day by channel",
            plugin="Y Bar",
            columns=("conversation_id",),
            group_by=("day",),
            split_by=("channel",),
            aggregates={"conversation_id": "count"},
            time_bucket=TimeBucket("started_at", "D", name="day"),
        ),
        DefaultPanel(
            id="queues",
            title="Handling time and satisfaction by queue",
            columns=("handle_seconds", "csat", "messages"),
            group_by=("queue",),
            aggregates={"handle_seconds": "avg", "csat": "avg", "messages": "sum"},
        ),
        DefaultPanel(
            id="unresolved",
            title="Unresolved conversations",
            width=12,
            columns=("tenant_id", "conversation_id", "channel", "queue", "started_at", "messages"),
            filter=(("resolved", "==", False),),
            sort=(("started_at", "desc"),),
        ),
    ],
    provider=support_conversations,
    default_limit=200,
    max_limit=5_000,
)


def build_app() -> rb2.RagbitsApp:
    app = rb2.create_app().add_channel(WebChannel().set_welcome(title="Support desk"))
    # Native conversation analytics stays on; the support dataset is added beside it.
    app.configure([analytics(datasets=[SUPPORT])])
    return app


if __name__ == "__main__":
    build_app().run()
