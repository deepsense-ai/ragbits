"""Simulation runs on the Analytics page, a provided dataset (ADR 0270, ADR 0287).

Declared under ``rb2.analytics.datasets`` as ``simulations``; imported only by ``rb2-analytics``'s
discovery, so ``rb2-simulations`` itself never needs the analytics package (the ``analytics``
extra).

``simulations.runs`` is one row per stored simulation run, built from the ``ragbits.insights.v1``
contract (``rb2.analytics.insights.SIMULATION_RUNS``), so its columns and population metrics are
exactly the contract's:

- **Not production.** A row names a registered target and a scenario, never a tenant or a
  conversation, and ``population`` is always ``simulation``; production conversations and their
  denominators never see a simulated run.
- **Missing is not zero.** Token counts are ``None`` when any turn of the run did not report them
  (or the run has no turns); ``mean_latency_ms`` is ``None`` without a turn; ``duration_ms`` and
  ``finished_at`` are ``None`` until the run is terminal.
- **Outcomes stay apart.** A run whose turn budget ran out is stored ``failed`` and reads as
  ``outcome="turn_limit"``, distinct from ``error`` and ``cancelled``.

The provider reads the runs through the running extension's own store (``context.state_of``), so an
explicit ``MemorySimulationStore`` or ``SqliteSimulationStore`` is read as faithfully as the default
in-record one. While the extension is not running there is nothing to read: the answer is empty,
``complete=False``, with unknown (``None``) population metrics — never a zero count.
"""

from __future__ import annotations

from rb2.analytics import DatasetResult, DefaultPanel, TimeBucket
from rb2.analytics.insights import SIMULATION_RUNS as CONTRACT
from rb2.analytics.insights import build

from .model import SimulationRun
from .stores import EXTENSION_ID, DatabaseSimulationStore

#: An explicit (non-database) store is asked for at most this many recent runs.
SCAN_LIMIT = 10_000
NOT_RUNNING = "simulations are not running on this server"


def _known_sum(values: list[int | None]) -> int | None:
    """The sum when every value is known and there is at least one; unknown is never zero."""
    if not values or any(value is None for value in values):
        return None
    return sum(value for value in values if value is not None)


def run_row(run: SimulationRun) -> dict:
    """One ``simulations.runs`` row for ``run`` — public so the console's numbers can be checked
    against the dataset's."""
    turns = run.turns
    passed_tasks = {turn.task_index for turn in turns if turn.passed}
    duration = (
        int((run.finished_at - run.created_at).total_seconds() * 1000)
        if run.finished_at is not None and run.terminal
        else None
    )
    return {
        "run_id": run.id,
        "target_id": run.target_id,
        "scenario": run.scenario.name,
        "scenario_version": run.scenario_version,
        "rerun_of": run.rerun_of,
        "status": run.status,
        "outcome": run.outcome,
        "tasks_total": len(run.scenario.tasks),
        "tasks_passed": len(passed_tasks),
        "turns": len(turns),
        "max_turns": run.max_turns,
        "created_at": run.created_at.isoformat(),
        "finished_at": run.finished_at.isoformat() if run.finished_at is not None else None,
        "duration_ms": max(0, duration) if duration is not None else None,
        "mean_latency_ms": (sum(turn.latency_ms for turn in turns) / len(turns)) if turns else None,
        "input_tokens": _known_sum([turn.input_tokens for turn in turns]),
        "output_tokens": _known_sum([turn.output_tokens for turn in turns]),
        "tool_calls": sum(len(turn.tool_calls) for turn in turns),
        "complete": run.terminal,
        "population": "simulation",
    }


async def _stored_runs(store, stop) -> tuple[list[SimulationRun], str | None]:
    if isinstance(store, DatabaseSimulationStore) and store.db is not None:
        return await store.scan(stop)
    return await store.recent(SCAN_LIMIT), stop()


async def runs(query, context) -> DatasetResult:
    service = context.state_of(EXTENSION_ID)
    if service is None:
        return DatasetResult(
            rows=[],
            complete=False,
            stop_reason=NOT_RUNNING,
            metrics={metric.id: None for metric in CONTRACT.metrics},
        )
    found, stopped = await _stored_runs(service.store, context.stop_reason)
    rows: list[dict] = []
    matched = 0
    counts = dict.fromkeys(("passed", "turn_limit", "cancelled", "error", "in_progress"), 0)
    for run in found:
        row = run_row(run)
        if not query.matches(row):
            continue
        matched += 1
        counts[row["outcome"]] += 1
        if len(rows) < query.limit:
            rows.append(row)
    return DatasetResult(
        rows=rows,
        truncated=matched > query.limit,
        complete=stopped is None,
        total_rows=matched if stopped is None else None,
        stop_reason=stopped,
        metrics={
            "runs": matched,
            "passed": counts["passed"],
            "turn_limit": counts["turn_limit"],
            "cancelled": counts["cancelled"],
            "errors": counts["error"],
            "in_progress": counts["in_progress"],
        },
    )


def datasets() -> list:
    return [
        build(
            CONTRACT,
            runs,
            title="Simulation runs",
            description=(
                "One row per simulation run against an operator-registered test target. Simulated "
                "traffic only: no row is a production conversation. Unknown token usage is empty, "
                "not zero; a run out of turns is 'turn_limit', apart from errors and cancellations."
            ),
            panels=[
                DefaultPanel(
                    id="outcomes-per-target",
                    title="Simulation outcomes per target",
                    plugin="Y Bar",
                    columns=("run_id",),
                    group_by=("target_id",),
                    split_by=("outcome",),
                    aggregates={"run_id": "count"},
                ),
                DefaultPanel(
                    id="simulation-runs-per-day",
                    title="Simulation runs per day",
                    plugin="Y Bar",
                    columns=("run_id",),
                    group_by=("bucket",),
                    split_by=("outcome",),
                    aggregates={"run_id": "count"},
                    time_bucket=TimeBucket("created_at", "D"),
                ),
                DefaultPanel(
                    id="simulation-latency-per-scenario-version",
                    title="Mean reply latency per scenario version",
                    plugin="Y Bar",
                    columns=("mean_latency_ms",),
                    group_by=("scenario", "scenario_version"),
                    aggregates={"mean_latency_ms": "avg"},
                ),
            ],
        )
    ]
