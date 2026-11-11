"""The online scores on the Analytics page, a provided dataset (ADR 0270, ADR 0271).

Declared under ``rb2.analytics.datasets`` as ``evaluations``; imported only by ``rb2-analytics``'s
discovery. ``evaluations.scores`` is one row per latest online score of a conversation — the
conversation's agent and owner beside it, so a judge's mean can be split by agent, and, with
``rb2-experiments``, by variant (``experiments.scores``).
"""

from __future__ import annotations

from rb2.analytics import Column, Dataset, DatasetResult, DefaultPanel, TimeBucket
from rb2.ext.record import CONVERSATIONS

from .store import ONLINE


def _readable(row) -> bool:
    return row is not None and row.get("status") != "deleted" and row.get("replay_removed_at") is None


def scores(query, context) -> DatasetResult:
    rows: list[dict] = []
    stopped = None
    with context.db.read() as view:
        for (tenant, conversation_id, definition_id), row in view.prefix(ONLINE):
            if (stopped := context.stop_reason()) is not None:
                break
            conversation = view.get(CONVERSATIONS, (tenant, conversation_id))
            if not _readable(conversation):
                continue
            for score in row.get("scores") or []:
                item = {
                    "definition_id": definition_id,
                    "definition": row.get("definition"),
                    "metric_id": score.get("metric_id"),
                    "metric": score.get("metric"),
                    "value": score.get("value"),
                    "passed": score.get("passed"),
                    "error": score.get("error"),
                    "agent": conversation.get("sdk"),
                    "user_id": conversation.get("user_id"),
                    "tenant_id": tenant,
                    "conversation_id": conversation_id,
                    "scored_at": row.get("scored_at"),
                }
                if query.matches(item):
                    rows.append(item)
            if len(rows) > query.limit:
                break
    return DatasetResult(
        rows=rows[: query.limit], truncated=len(rows) > query.limit, complete=stopped is None, stop_reason=stopped
    )


def datasets() -> list[Dataset]:
    return [
        Dataset(
            id="evaluations.scores",
            title="Online evaluation scores",
            description="The latest score of each live conversation for each online evaluation and check.",
            columns=[
                Column("definition_id", "string", title="Evaluation id", role="identifier", filters=("eq", "in")),
                Column("definition", "string", title="Evaluation", role="category"),
                Column("metric_id", "string", title="Check", role="category", filters=("eq", "in")),
                Column("metric", "string", title="Metric", role="category", filters=("eq", "in")),
                Column("value", "float", title="Score", role="value"),
                Column("passed", "boolean", title="Passed"),
                Column("error", "string", title="Error"),
                Column("agent", "string", title="Agent", role="category", filters=("eq", "in")),
                Column("user_id", "string", title="User", role="identifier"),
                Column("tenant_id", "string", title="Tenant", role="conversation_tenant"),
                Column("conversation_id", "string", title="Conversation", role="conversation_id"),
                Column("scored_at", "datetime", title="Scored at", role="time", filters=("gte", "lt")),
            ],
            panels=[
                DefaultPanel(
                    id="mean-score-per-agent",
                    title="Mean score per agent",
                    plugin="Y Bar",
                    columns=("value",),
                    group_by=("metric_id",),
                    split_by=("agent",),
                    aggregates={"value": "avg"},
                ),
                DefaultPanel(
                    id="score-trend",
                    title="Mean score per day",
                    plugin="Y Line",
                    columns=("value",),
                    group_by=("bucket",),
                    split_by=("metric_id",),
                    aggregates={"value": "avg"},
                    time_bucket=TimeBucket("scored_at", "D"),
                ),
            ],
            provider=scores,
        ),
    ]
