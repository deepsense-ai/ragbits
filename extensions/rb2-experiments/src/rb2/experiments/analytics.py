"""The experiments' tables on the Analytics page, provided datasets (ADR 0270).

Declared under ``rb2.analytics.datasets`` as ``experiments``, so ``rb2-analytics`` discovers it and
serves these only while this extension is enabled. Imported only by that discovery — the extension
itself never needs ``rb2-analytics`` installed.

- ``experiments.assignments`` — one row per enrolled user per experiment: which variant, how they
  were enrolled (``pinned``, ``listed``, ``segment``) and when.
- ``experiments.conversations`` — one row per conversation an experiment pinned: its variant and
  agent with the conversation's turns, failures, tokens and spend, every measure additive.
- ``experiments.scores`` — one row per online evaluation score of an experiment's conversation
  (``rb2-evaluations`` online definitions), so a judge's mean can be split by variant.
"""

from __future__ import annotations

from rb2.analytics import Column, Dataset, DatasetResult, DefaultPanel
from rb2.ext.record import CONVERSATIONS, LLM_CALLS, TURNS

from .store import ASSIGNMENTS, EXPERIMENTS, EXPOSURES

#: The evaluations extension's online scores — read only when that table exists.
ONLINE_SCORES = "evaluations/online_scores"

_SELECTORS = (
    Column("experiment_id", "string", title="Experiment id", role="identifier", filters=("eq", "in")),
    Column("experiment", "string", title="Experiment", role="category"),
    Column("variant", "string", title="Variant", role="category", filters=("eq", "in")),
    Column("agent", "string", title="Agent", role="category", filters=("eq", "in")),
)


def _names(view) -> dict[str, str]:
    return {key[0]: row.get("name", key[0]) for key, row in view.prefix(EXPERIMENTS)}


def _readable(row) -> bool:
    return row is not None and row.get("status") != "deleted" and row.get("replay_removed_at") is None


def _collect(context, query, rows_of) -> DatasetResult:
    """Run ``rows_of(view)`` — a row generator — up to the limit, the deadline or a disconnect."""
    rows: list[dict] = []
    stopped = None
    with context.db.read() as view:
        for row in rows_of(view):
            if (stopped := context.stop_reason()) is not None:
                break
            if query.matches(row):
                rows.append(row)
                if len(rows) > query.limit:
                    break
    return DatasetResult(
        rows=rows[: query.limit],
        truncated=len(rows) > query.limit,
        complete=stopped is None,
        stop_reason=stopped,
    )


def assignments(query, context) -> DatasetResult:
    def rows_of(view):
        names = _names(view)
        variants = {
            key[0]: {v["id"]: v["agent"] for v in row.get("variants", [])} for key, row in view.prefix(EXPERIMENTS)
        }
        for (tenant, user_id, experiment_id), row in view.prefix(ASSIGNMENTS):
            yield {
                "experiment_id": experiment_id,
                "experiment": names.get(experiment_id),
                "variant": row.get("variant"),
                "agent": variants.get(experiment_id, {}).get(row.get("variant")),
                "tenant_id": tenant,
                "user_id": user_id,
                "source": row.get("source"),
                "assigned_at": row.get("assigned_at"),
            }

    return _collect(context, query, rows_of)


def _work(view, tenant: str, conversation_id: str) -> dict:
    turns = failed = input_tokens = output_tokens = 0
    for _, turn in view.prefix(TURNS, tenant, conversation_id):
        turns += 1
        failed += turn.get("status") == "error"
        input_tokens += turn.get("input_tokens") or 0
        output_tokens += turn.get("output_tokens") or 0
    cost, priced, unpriced = 0.0, 0, 0
    for _, call in view.prefix(LLM_CALLS, tenant, conversation_id):
        if call.get("cost_usd") is None:
            unpriced += 1
        else:
            cost += call["cost_usd"]
            priced += 1
    return {
        "turns": turns,
        "failed_turns": failed,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        # An unpriced call is not a free call: no priced call means no spend, never zero.
        "cost_usd": cost if priced else None,
        "unpriced_calls": unpriced,
    }


def _exposures(view):
    names = _names(view)
    for (tenant, conversation_id), exposure in view.prefix(EXPOSURES):
        conversation = view.get(CONVERSATIONS, (tenant, conversation_id))
        if not _readable(conversation):
            continue
        experiment_id = exposure.get("experiment_id")
        yield (
            tenant,
            conversation_id,
            exposure,
            conversation,
            {
                "experiment_id": experiment_id,
                "experiment": names.get(experiment_id),
                "variant": exposure.get("variant"),
                "agent": exposure.get("agent"),
                "tenant_id": tenant,
                "conversation_id": conversation_id,
            },
        )


def conversations(query, context) -> DatasetResult:
    def rows_of(view):
        for tenant, conversation_id, exposure, conversation, base in _exposures(view):
            yield {
                **base,
                "user_id": exposure.get("user_id"),
                "assigned_at": exposure.get("assigned_at"),
                "last_activity_at": conversation.get("updated_at"),
                **_work(view, tenant, conversation_id),
            }

    return _collect(context, query, rows_of)


def scores(query, context) -> DatasetResult:
    def rows_of(view):
        if ONLINE_SCORES not in context.db.specs:
            return
        for tenant, conversation_id, _exposure, _conversation, base in _exposures(view):
            for key, row in view.prefix(ONLINE_SCORES, tenant, conversation_id):
                for score in row.get("scores") or []:
                    yield {
                        **base,
                        "definition_id": key[2],
                        "definition": row.get("definition"),
                        "metric_id": score.get("metric_id"),
                        "metric": score.get("metric"),
                        "value": score.get("value"),
                        "passed": score.get("passed"),
                        "error": score.get("error"),
                        "scored_at": row.get("scored_at"),
                    }

    return _collect(context, query, rows_of)


_CONVERSATION = (
    Column("tenant_id", "string", title="Tenant", role="conversation_tenant"),
    Column("conversation_id", "string", title="Conversation", role="conversation_id"),
)


def datasets() -> list[Dataset]:
    """The provider's answer: the experiments' three datasets."""
    return [
        Dataset(
            id="experiments.assignments",
            title="Experiment assignments",
            description="One row per user enrolled in an experiment, with the variant they were put in.",
            columns=[
                *_SELECTORS,
                Column("tenant_id", "string", title="Tenant", role="identifier"),
                Column("user_id", "string", title="User", role="identifier"),
                Column("source", "string", title="Enrolled by", role="category"),
                Column("assigned_at", "datetime", title="Assigned at", role="time", filters=("gte", "lt")),
            ],
            panels=[
                DefaultPanel(
                    id="users-per-variant",
                    title="Users per variant",
                    plugin="Y Bar",
                    columns=("user_id",),
                    group_by=("experiment", "variant"),
                    aggregates={"user_id": "distinct count"},
                ),
            ],
            provider=assignments,
        ),
        Dataset(
            id="experiments.conversations",
            title="Experiment conversations",
            description="One row per conversation an experiment pinned to a variant's agent; measures are additive.",
            columns=[
                *_SELECTORS,
                *_CONVERSATION,
                Column("user_id", "string", title="User", role="identifier"),
                Column("assigned_at", "datetime", title="Started", role="time", filters=("gte", "lt")),
                Column("last_activity_at", "datetime", title="Last activity"),
                Column("turns", "integer", title="Turns", role="value"),
                Column("failed_turns", "integer", title="Failed turns", role="value"),
                Column("input_tokens", "integer", title="Input tokens", role="value"),
                Column("output_tokens", "integer", title="Output tokens", role="value"),
                Column("cost_usd", "float", title="Spend (USD)", role="value"),
                Column("unpriced_calls", "integer", title="Unpriced calls", role="value"),
            ],
            panels=[
                DefaultPanel(
                    id="conversations-per-variant",
                    title="Conversations per variant",
                    plugin="Y Bar",
                    columns=("conversation_id",),
                    group_by=("experiment", "variant"),
                    aggregates={"conversation_id": "count"},
                ),
                DefaultPanel(
                    id="spend-per-variant",
                    title="Spend per variant",
                    plugin="Y Bar",
                    columns=("cost_usd",),
                    group_by=("experiment", "variant"),
                    aggregates={"cost_usd": "sum"},
                ),
                DefaultPanel(
                    id="turns-per-variant",
                    title="Turns and failures per variant",
                    plugin="Datagrid",
                    columns=("turns", "failed_turns", "input_tokens", "output_tokens"),
                    group_by=("experiment", "variant"),
                    aggregates={"turns": "sum", "failed_turns": "sum", "input_tokens": "sum", "output_tokens": "sum"},
                ),
            ],
            provider=conversations,
        ),
        Dataset(
            id="experiments.scores",
            title="Experiment scores",
            description="Online evaluation scores of experiment conversations, one row per score.",
            columns=[
                *_SELECTORS,
                *_CONVERSATION,
                Column("definition_id", "string", title="Evaluation id", role="identifier"),
                Column("definition", "string", title="Evaluation", role="category"),
                Column("metric_id", "string", title="Check", role="category", filters=("eq", "in")),
                Column("metric", "string", title="Metric", role="category"),
                Column("value", "float", title="Score", role="value"),
                Column("passed", "boolean", title="Passed"),
                Column("error", "string", title="Error"),
                Column("scored_at", "datetime", title="Scored at", role="time", filters=("gte", "lt")),
            ],
            panels=[
                DefaultPanel(
                    id="mean-score-per-variant",
                    title="Mean score per variant",
                    plugin="Y Bar",
                    columns=("value",),
                    group_by=("experiment", "metric_id"),
                    split_by=("variant",),
                    aggregates={"value": "avg"},
                ),
            ],
            provider=scores,
        ),
    ]
