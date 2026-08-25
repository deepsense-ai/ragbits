"""The project pulse: a small rollup of one scan snapshot for the console's project cards.

The facts route hands the dashboard every row so a pivot UI can slice them; a project card needs
the opposite — a handful of numbers and a one-hour usage series it can poll without moving the
fact tables across the wire. Both read the same scan, so the two surfaces can never disagree
about what happened; this module only *folds*, it never reads the database itself.

Time semantics: the window is the hour ending at ``now``, split into fixed buckets aligned to the
window start (not to the wall clock), and a turn lands in the bucket its ``created_at`` falls in.
Turns outside the window — including a clock-skewed row from the future — are left out of the
series rather than clamped into an edge bucket, which would draw a spike that never happened.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from .scan import ScanResult

#: The card's usage series covers the last hour...
WINDOW_MINUTES = 60
#: ...at five-minute grain: 12 points, enough for a sparkline, cheap to poll.
BUCKET_MINUTES = 5
#: Most recent turns reported per project, at most one per agent (a card names *who* was active
#: last, not every turn — the analytics page already lists those).
RECENT_LIMIT = 5

#: Project-total keys forwarded from the scan's totals. A deliberate subset: the card states
#: volume and spend; rates and latency breakdowns stay on the analytics page where their
#: denominators are visible.
TOTAL_KEYS = ("conversations", "turns", "messages", "total_tokens", "cost_usd", "complete")


def _utc(moment: datetime) -> datetime:
    """History rows carry aware timestamps; treat a naive one as UTC rather than crashing."""
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def pulse_payload(result: ScanResult, *, now: datetime) -> dict[str, Any]:
    """Fold one :class:`ScanResult` into the card payload. Pure — ``now`` is the caller's."""
    now = _utc(now)
    start = now - timedelta(minutes=WINDOW_MINUTES)
    bucket_span = timedelta(minutes=BUCKET_MINUTES)
    bucket_count = WINDOW_MINUTES // BUCKET_MINUTES
    buckets = [
        {"start": (start + index * bucket_span).isoformat(), "turns": 0, "total_tokens": 0}
        for index in range(bucket_count)
    ]

    window_turns = 0
    window_tokens = 0
    window_failed = 0
    latest_by_agent: dict[str, Any] = {}
    for turn in result.turns:
        at = _utc(turn.created_at)
        previous = latest_by_agent.get(turn.agent)
        if previous is None or at > previous[0]:
            latest_by_agent[turn.agent] = (at, turn)
        if not (start <= at <= now):
            continue
        window_turns += 1
        window_tokens += turn.total_tokens
        window_failed += turn.failed
        index = min(int((at - start) / bucket_span), bucket_count - 1)
        buckets[index]["turns"] += 1
        buckets[index]["total_tokens"] += turn.total_tokens

    recent = sorted(latest_by_agent.values(), key=lambda pair: pair[0], reverse=True)[:RECENT_LIMIT]
    totals = {key: result.totals.get(key) for key in TOTAL_KEYS}
    return {
        "generated_at": now.isoformat(),
        "window": {
            "minutes": WINDOW_MINUTES,
            "bucket_minutes": BUCKET_MINUTES,
            "start": start.isoformat(),
            "end": now.isoformat(),
        },
        "totals": totals,
        "window_totals": {"turns": window_turns, "total_tokens": window_tokens, "failed_turns": window_failed},
        "buckets": buckets,
        "recent": [
            {
                "agent": turn.agent,
                "at": at.isoformat(),
                "conversation_id": turn.conversation_id,
                "status": turn.status,
            }
            for at, turn in recent
        ],
        # A truncated scan retained only some turn rows, so the series (folded from retained
        # rows) may undercount. Said outright so the card can mark itself approximate instead
        # of presenting a sample as the population.
        "exact": not result.stats.truncated and result.stats.summary_complete,
    }
