"""Conversation ratings on the Analytics page, a provided dataset (ADR 0270, ADR 0287).

Declared under ``rb2.analytics.datasets`` as ``feedback``; imported only by ``rb2-analytics``'s
discovery, so ``rb2-feedback`` itself never needs the analytics package (the ``analytics`` extra).

``feedback.conversation_ratings`` is one row per *rated* conversation — its owner's current 0-5
rating. An unrated conversation has no row (0 is a rating, unrated is not), so every count and mean
the console draws over the rows excludes the unrated by construction; how many live conversations
are unrated is a population metric the provider counts itself. A rating kept after its conversation
was erased (ADR 0064) is ``retained`` and names no tenant, conversation or agent: it is counted,
never linked.
"""

from __future__ import annotations

from rb2.analytics import DatasetResult, DefaultPanel, TimeBucket
from rb2.analytics.insights import CONVERSATION_RATINGS as CONTRACT
from rb2.analytics.insights import build
from rb2.ext.record import CONVERSATIONS

from .store import CONVERSATION_RATINGS, EXTENSION_ID

#: Filters on these columns say nothing about an unrated conversation (it has neither), so the
#: unrated count is only reported when the query names none of them.
_RATING_ONLY_COLUMNS = frozenset({"rating", "rated_at"})


def _live(conversation: dict | None) -> bool:
    return conversation is not None and conversation.get("status") != "deleted"


def _enabled(context) -> int | None:
    state = context.state_of(EXTENSION_ID)
    if state is None:
        return None  # not running in a server: whether ratings are offered is unknown, not "no"
    return 1 if getattr(state, "conversation_rating", False) else 0


def ratings(query, context) -> DatasetResult:
    rows: list[dict] = []
    matched = 0
    total = 0
    zeros = 0
    rated: set[tuple[str, str]] = set()
    unrated: int | None = None
    stopped = None
    with context.db.read() as view:
        for (tenant, conversation_id), row in view.prefix(CONVERSATION_RATINGS):
            if (stopped := context.stop_reason()) is not None:
                break
            rated.add((tenant, conversation_id))
            conversation = view.get(CONVERSATIONS, (tenant, conversation_id))
            live = _live(conversation)
            item = {
                "tenant_id": tenant if live else None,
                "conversation_id": conversation_id if live else None,
                "agent": conversation.get("sdk") if live else None,
                "rating": row["rating"],
                "rated_at": row["rated_at"],
                "first_rated_at": row.get("first_rated_at"),
                "retained": not live,
            }
            if not query.matches(item):
                continue
            matched += 1
            total += item["rating"]
            zeros += item["rating"] == 0
            if len(rows) <= query.limit:
                rows.append(item)
        if stopped is None and not any(f.column in _RATING_ONLY_COLUMNS for f in query.filters):
            unrated = 0
            for (tenant, conversation_id), conversation in view.prefix(CONVERSATIONS):
                if (stopped := context.stop_reason()) is not None:
                    unrated = None
                    break
                if not _live(conversation) or (tenant, conversation_id) in rated:
                    continue
                probe = {"tenant_id": tenant, "conversation_id": conversation_id, "agent": conversation.get("sdk")}
                if query.matches(probe):
                    unrated += 1
    return DatasetResult(
        rows=rows[: query.limit],
        truncated=matched > query.limit,
        complete=stopped is None,
        total_rows=matched if stopped is None else None,
        stop_reason=stopped,
        metrics={
            "rated": matched,
            "mean_rating": (total / matched) if matched else None,
            "zero_ratings": zeros,
            "unrated": unrated,
            "enabled": _enabled(context),
        },
    )


def datasets() -> list:
    return [
        build(
            CONTRACT,
            ratings,
            title="Conversation ratings",
            description=(
                "Each rated conversation's current 0-5 rating, given by its owner. Unrated "
                "conversations have no row, so counts and means exclude them; a 0 is a rating."
            ),
            panels=[
                DefaultPanel(
                    id="rating-distribution",
                    title="Rated conversations by rating (0-5)",
                    plugin="Y Bar",
                    columns=("rating",),
                    group_by=("rating",),
                    aggregates={"rating": "count"},
                    sort=(("rating", "asc"),),
                ),
                DefaultPanel(
                    id="ratings-per-day",
                    title="Mean conversation rating per day",
                    plugin="Y Line",
                    columns=("rating",),
                    group_by=("bucket",),
                    aggregates={"rating": "avg"},
                    time_bucket=TimeBucket("rated_at", "D"),
                ),
                DefaultPanel(
                    id="mean-rating-per-agent",
                    title="Mean conversation rating per agent",
                    plugin="Y Bar",
                    columns=("rating",),
                    group_by=("agent",),
                    aggregates={"rating": "avg"},
                ),
            ],
        )
    ]
