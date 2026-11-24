"""Evaluation scores on the Analytics page: two provided datasets (ADR 0270, ADR 0271, ADR 0287).

Declared under ``rb2.analytics.datasets`` as ``evaluations``; imported only by ``rb2-analytics``'s
discovery. Both are built from the ``ragbits.insights.v1`` contract (``rb2.analytics.insights``), so
their columns and population metrics are exactly the contract's:

- ``evaluations.scores`` — one row per *latest online* score of (conversation, definition, check),
  with the snapshot it measured and whether the conversation has changed since (``stale``).
- ``evaluations.batch_scores`` — one row per (queued run, conversation, check); batch rows never
  overwrite or mix with the online ones.

A metric error is ``status="error"`` with ``value=None``, never a ``0``. Every row carries
``metric_version`` and the metric's scale, and the default panels group by metric and version, so
different scales or versions are never pooled into one average. Population metrics are counted over
every matching row the scan saw, not over the returned page.
"""

from __future__ import annotations

from datetime import datetime

from rb2.analytics import DatasetResult, DefaultPanel, TimeBucket
from rb2.analytics.insights import EVALUATION_BATCH_SCORES, EVALUATION_SCORES, build
from rb2.ext.record import CONVERSATIONS

from .online import not_before
from .selection import readable
from .store import EXTENSION_ID, ONLINE, RESULTS, RUNS


def _iso(value):
    return value.isoformat() if isinstance(value, datetime) else value


def _scale(scales, metric):
    low, high = (scales or {}).get(metric) or (None, None)
    return low, high


def _status(score) -> str:
    return "scored" if score.get("error") is None and score.get("value") is not None else "error"


def _stale(current, snapshot_at):
    if snapshot_at is None or current is None:
        return None
    return not not_before(snapshot_at, current)


def scores(query, context) -> DatasetResult:
    rows: list[dict] = []
    matched = scored = errors = stale = 0
    conversations: set[tuple[str, str]] = set()
    stopped = None
    with context.db.read() as view:
        for (tenant, conversation_id, definition_id), row in view.prefix(ONLINE):
            if (stopped := context.stop_reason()) is not None:
                break
            conversation = view.get(CONVERSATIONS, (tenant, conversation_id))
            if not readable(conversation):
                continue
            versions = row.get("metric_versions") or {}
            snapshot_at = row.get("snapshot_at")
            is_stale = _stale(conversation.get("updated_at"), snapshot_at)
            for score in row.get("scores") or []:
                metric = score.get("metric")
                low, high = _scale(row.get("metric_scales"), metric)
                status = _status(score)
                item = {
                    "definition_id": definition_id,
                    "definition": row.get("definition"),
                    "metric_id": score.get("metric_id"),
                    "metric": metric,
                    "value": score.get("value") if status == "scored" else None,
                    "passed": score.get("passed") if status == "scored" else None,
                    "error": score.get("error") if status == "error" else None,
                    "agent": conversation.get("sdk"),
                    "user_id": conversation.get("user_id"),
                    "tenant_id": tenant,
                    "conversation_id": conversation_id,
                    "scored_at": _iso(row.get("scored_at")),
                    "metric_version": versions.get(metric),
                    "scale_min": low,
                    "scale_max": high,
                    "status": status,
                    "snapshot_at": _iso(snapshot_at),
                    "definition_revision": _iso(row.get("definition_revision")),
                    "stale": is_stale,
                }
                if not query.matches(item):
                    continue
                matched += 1
                scored += status == "scored"
                errors += status == "error"
                stale += bool(is_stale)
                conversations.add((tenant, conversation_id))
                if len(rows) <= query.limit:
                    rows.append(item)
    state = context.state_of(EXTENSION_ID)
    online = getattr(state, "online", None)
    return DatasetResult(
        rows=rows[: query.limit],
        truncated=len(rows) > query.limit,
        complete=stopped is None,
        stop_reason=stopped,
        total_rows=matched,
        metrics={
            "scored": scored,
            "errors": errors,
            "stale": stale,
            "conversations": len(conversations),
            "queue_dropped": online.dropped if online is not None else None,
        },
    )


def batch_scores(query, context) -> DatasetResult:
    rows: list[dict] = []
    matched = scored = errors = 0
    in_scope: set[str] = set()
    stopped = None
    with context.db.read() as view:
        runs = {key[0]: run for key, run in view.prefix(RUNS)}
        for (tenant, conversation_id, run_id), result in view.prefix(RESULTS):
            if (stopped := context.stop_reason()) is not None:
                break
            run = runs.get(run_id)
            if run is None:
                continue
            conversation = view.get(CONVERSATIONS, (tenant, conversation_id))
            if not readable(conversation):
                continue
            definition = run.get("definition") or {}
            metric_of = {spec.get("id"): spec.get("metric") for spec in definition.get("metrics") or []}
            versions = run.get("metric_versions") or {}
            for score in result.get("scores") or []:
                metric = metric_of.get(score.get("metric_id"))
                low, high = _scale(run.get("metric_scales"), metric)
                status = _status(score)
                item = {
                    "run_id": run_id,
                    "run_status": run.get("status"),
                    "run_started_at": _iso(run.get("created_at")),
                    "definition_id": run.get("definition_id"),
                    "definition": definition.get("name"),
                    "metric_id": score.get("metric_id"),
                    "metric": metric,
                    "value": score.get("value") if status == "scored" else None,
                    "passed": score.get("passed") if status == "scored" else None,
                    "error": score.get("error") if status == "error" else None,
                    "agent": conversation.get("sdk"),
                    "tenant_id": tenant,
                    "conversation_id": conversation_id,
                    "scored_at": _iso(result.get("scored_at") or run.get("finished_at") or run.get("created_at")),
                    "metric_version": versions.get(metric),
                    "scale_min": low,
                    "scale_max": high,
                    "status": status,
                    "snapshot_at": _iso(result.get("source_updated_at")),
                    "definition_revision": _iso(run.get("definition_revision")),
                }
                if not query.matches(item):
                    continue
                matched += 1
                scored += status == "scored"
                errors += status == "error"
                in_scope.add(run_id)
                if len(rows) <= query.limit:
                    rows.append(item)
    return DatasetResult(
        rows=rows[: query.limit],
        truncated=len(rows) > query.limit,
        complete=stopped is None,
        stop_reason=stopped,
        total_rows=matched,
        metrics={
            "runs": len(in_scope),
            "selected": sum((runs[r].get("selection") or {}).get("selected", 0) for r in in_scope),
            "skipped": sum(runs[r].get("skipped", 0) for r in in_scope),
            "scored": scored,
            "errors": errors,
        },
    )


#: Only measurements are averaged; an error row has no value and must not dilute a mean.
_SCORED = (("status", "==", "scored"),)


def datasets():
    return [
        build(
            EVALUATION_SCORES,
            scores,
            title="Online evaluation scores",
            description=(
                "The latest score of each live conversation for each online evaluation and check, "
                "with the snapshot it measured. Errors are rows without a value, never zeros."
            ),
            panels=[
                DefaultPanel(
                    id="mean-score-per-agent",
                    title="Mean score per agent (per metric and version)",
                    plugin="Y Bar",
                    columns=("value",),
                    group_by=("metric", "metric_version"),
                    split_by=("agent",),
                    aggregates={"value": "avg"},
                    filter=_SCORED,
                ),
                DefaultPanel(
                    id="score-trend",
                    title="Mean score per day (per metric and version)",
                    plugin="Y Line",
                    columns=("value",),
                    group_by=("bucket",),
                    split_by=("metric", "metric_version"),
                    aggregates={"value": "avg"},
                    time_bucket=TimeBucket("scored_at", "D"),
                    filter=_SCORED,
                ),
                DefaultPanel(
                    id="pass-rate",
                    title="Checks passed and failed",
                    plugin="Y Bar",
                    columns=("conversation_id",),
                    group_by=("metric_id",),
                    split_by=("passed",),
                    aggregates={"conversation_id": "count"},
                    filter=(*_SCORED, ("passed", "is not null", None)),
                ),
                DefaultPanel(
                    id="score-errors",
                    title="Scored and errored checks",
                    plugin="Y Bar",
                    columns=("conversation_id",),
                    group_by=("metric",),
                    split_by=("status",),
                    aggregates={"conversation_id": "count"},
                ),
            ],
        ),
        build(
            EVALUATION_BATCH_SCORES,
            batch_scores,
            title="Batch evaluation scores",
            description=(
                "Every score of every queued evaluation run, per conversation and check. "
                "Separate from the latest online scores; errors are rows without a value."
            ),
            panels=[
                DefaultPanel(
                    id="batch-mean-per-run",
                    title="Mean score per run (per metric and version)",
                    plugin="Y Bar",
                    columns=("value",),
                    group_by=("run_id", "metric", "metric_version"),
                    aggregates={"value": "avg"},
                    filter=_SCORED,
                ),
                DefaultPanel(
                    id="batch-pass-rate",
                    title="Batch checks passed and failed",
                    plugin="Y Bar",
                    columns=("conversation_id",),
                    group_by=("run_id", "metric_id"),
                    split_by=("passed",),
                    aggregates={"conversation_id": "count"},
                    filter=(*_SCORED, ("passed", "is not null", None)),
                ),
            ],
        ),
    ]
