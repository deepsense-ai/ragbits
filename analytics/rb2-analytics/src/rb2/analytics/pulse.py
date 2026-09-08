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

from datetime import datetime
from typing import Any

from rb2.db.analytics import calculate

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


def pulse_payload(result: ScanResult, *, now: datetime) -> dict[str, Any]:
    """Fold the retained turns through the same calculation the launcher uses."""
    return calculate(
        "pulse",
        {
            "turns": [turn.as_row() for turn in result.turns],
            "totals": result.totals,
            "stats": result.stats.as_dict(),
            "now": now,
        },
    )
