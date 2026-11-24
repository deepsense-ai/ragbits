"""The Insights quality datasets: frozen column contracts every provider builds from (ADR 0287).

Four provided datasets carry the quality signals the Insights area presents next to the native
read model. Each is owned and answered by its own extension (ADR 0270); this module only fixes
*what crosses the wire*, so the Analytics page, the console shell and the providers can be built
in parallel against one declaration. The wire specification and its normative fixtures live in
``contract/insights/v1.md``.

=================================  ==================================================  ===========
dataset                            grain (one row per ...)                             owner
=================================  ==================================================  ===========
``evaluations.scores``             latest online score of (conversation, evaluation,   evaluations
                                   check)
``evaluations.batch_scores``       (queued run, conversation, check)                   evaluations
``feedback.conversation_ratings``  rated conversation (its owner's current 0-5 rating) feedback
``simulations.runs``               simulation run                                      simulations
=================================  ==================================================  ===========

The grains never mix: a conversation's spend lives on the native conversation fact, never beside a
score or a label, so nothing here can be summed into a multiplied total. A missing measurement is
``None`` and an error has ``status="error"`` — neither is ever ``0``.

A provider builds its dataset with :func:`build` (frozen columns and metrics; its own description,
panels and provider) and a contract test holds it to the spec with :func:`conformance`. Columns may
only be *added* by a new contract version; ``evaluations.scores`` keeps every column it had before
this contract so saved layouts keep working.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from .datasets import Column, Dataset, DefaultPanel, Metric, Provider

#: The contract name reported in readiness blocks and fixtures.
CONTRACT = "ragbits.insights.v1"

#: Score row status: a finite measurement, or an explicit failure with ``value=None``.
SCORE_STATUSES = ("scored", "error")
#: Simulation run status as the simulations store keeps it (``rb2.simulations.model.RunStatus``).
SIMULATION_STATUSES = ("queued", "running", "passed", "failed", "cancelled", "error")
#: How a run ended, for charts: ``turn_limit`` is a run whose turn budget ran out before every task
#: passed (stored as ``failed``); ``in_progress`` is a queued or running one.
SIMULATION_OUTCOMES = ("in_progress", "passed", "turn_limit", "cancelled", "error")
RATING_MIN = 0
RATING_MAX = 5


@dataclass(frozen=True)
class DatasetContract:
    """One quality dataset's frozen shape: id, grain, columns, population metrics, panel ids."""

    id: str
    owner: str
    grain: str
    columns: tuple[Column, ...]
    metrics: tuple[Metric, ...]
    #: Default panel ids the provider must declare; the Insights preset places them by id.
    panels: tuple[str, ...]
    version: int = 1

    def column(self, name: str) -> Column:
        return next(column for column in self.columns if column.name == name)


_SCORE_SHARED = (
    Column("metric_version", "string", title="Metric version", role="category", filters=("eq", "in")),
    Column("scale_min", "float", title="Scale minimum", description="Lowest value the metric can return, when known."),
    Column("scale_max", "float", title="Scale maximum", description="Highest value the metric can return, when known."),
    Column(
        "status",
        "string",
        title="Status",
        role="category",
        filters=("eq", "in"),
        description="scored: a finite value; error: no value, see error. Never a zero.",
    ),
    Column(
        "snapshot_at",
        "datetime",
        title="Conversation snapshot",
        description="The conversation's updated_at as measured.",
    ),
    Column(
        "definition_revision",
        "datetime",
        title="Definition revision",
        description="The evaluation definition's updated_at as measured.",
    ),
)

EVALUATION_SCORES = DatasetContract(
    id="evaluations.scores",
    owner="evaluations",
    grain="latest online score of one (conversation, evaluation definition, check)",
    columns=(
        # The columns ADR 0271 shipped, unchanged in name, type and role.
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
        # Added by this contract.
        *_SCORE_SHARED,
        Column(
            "stale",
            "boolean",
            title="Stale",
            description="The conversation changed after this score's snapshot; a newer score is pending or dropped.",
        ),
    ),
    metrics=(
        Metric("scored", "Scored checks", description="Rows with status scored."),
        Metric("errors", "Errored checks", description="Rows with status error."),
        Metric("stale", "Stale scores", description="Rows whose conversation changed after scoring."),
        Metric("conversations", "Scored conversations", description="Distinct conversations with any row."),
        Metric(
            "queue_dropped",
            "Dropped offers",
            description="Conversations not queued for online scoring since this process started; null when unknown.",
        ),
    ),
    panels=("mean-score-per-agent", "score-trend", "pass-rate", "score-errors"),
)

EVALUATION_BATCH_SCORES = DatasetContract(
    id="evaluations.batch_scores",
    owner="evaluations",
    grain="one (queued evaluation run, conversation, check)",
    columns=(
        Column("run_id", "string", title="Run", role="identifier", filters=("eq", "in")),
        Column("run_status", "string", title="Run status", role="category", filters=("eq", "in")),
        Column("run_started_at", "datetime", title="Run started", filters=("gte", "lt")),
        Column("definition_id", "string", title="Evaluation id", role="identifier", filters=("eq", "in")),
        Column("definition", "string", title="Evaluation", role="category"),
        Column("metric_id", "string", title="Check", role="category", filters=("eq", "in")),
        Column("metric", "string", title="Metric", role="category", filters=("eq", "in")),
        Column("value", "float", title="Score", role="value"),
        Column("passed", "boolean", title="Passed"),
        Column("error", "string", title="Error"),
        Column("agent", "string", title="Agent", role="category", filters=("eq", "in")),
        Column("tenant_id", "string", title="Tenant", role="conversation_tenant"),
        Column("conversation_id", "string", title="Conversation", role="conversation_id"),
        Column("scored_at", "datetime", title="Scored at", role="time", filters=("gte", "lt")),
        *_SCORE_SHARED,
    ),
    metrics=(
        Metric("runs", "Runs", description="Distinct runs with any row in scope."),
        Metric("selected", "Selected conversations", description="Sum of the runs' selected populations."),
        Metric("skipped", "Skipped conversations", description="Selected but changed or erased before scoring."),
        Metric("scored", "Scored checks"),
        Metric("errors", "Errored checks"),
    ),
    panels=("batch-mean-per-run", "batch-pass-rate"),
)

CONVERSATION_RATINGS = DatasetContract(
    id="feedback.conversation_ratings",
    owner="feedback",
    grain="one rated conversation: its owner's current 0-5 rating (unrated conversations have no row)",
    columns=(
        Column("tenant_id", "string", title="Tenant", role="conversation_tenant"),
        Column("conversation_id", "string", title="Conversation", role="conversation_id"),
        Column("rating", "integer", title="Rating", role="value", filters=("eq", "in", "gte", "lt")),
        Column("agent", "string", title="Agent", role="category", filters=("eq", "in")),
        Column("rated_at", "datetime", title="Rated at", role="time", filters=("gte", "lt")),
        Column("first_rated_at", "datetime", title="First rated at"),
        Column(
            "retained",
            "boolean",
            title="Retained after erasure",
            description="The conversation was erased; its scrubbed rating is kept and links nowhere (ADR 0064).",
        ),
    ),
    metrics=(
        Metric("rated", "Rated conversations", description="Rows in scope; a 0 counts as rated."),
        Metric("mean_rating", "Mean rating", description="Mean over rated conversations; null when none."),
        Metric("zero_ratings", "Zero ratings"),
        Metric(
            "unrated",
            "Unrated conversations",
            description="Live conversations without a rating, when the provider counted them; else null.",
        ),
        Metric("enabled", "Ratings enabled", description="1 when this application offers ratings, 0 when not."),
    ),
    panels=("rating-distribution", "ratings-per-day"),
)

SIMULATION_RUNS = DatasetContract(
    id="simulations.runs",
    owner="simulations",
    grain="one simulation run; never a production conversation",
    columns=(
        Column("run_id", "string", title="Run", role="identifier", filters=("eq", "in")),
        Column("target_id", "string", title="Target", role="category", filters=("eq", "in")),
        Column("scenario", "string", title="Scenario", role="category"),
        Column(
            "scenario_version",
            "string",
            title="Scenario version",
            role="category",
            description="Digest of the scenario snapshot the run executed.",
        ),
        Column("rerun_of", "string", title="Rerun of", role="identifier"),
        Column("status", "string", title="Status", role="category", filters=("eq", "in")),
        Column("outcome", "string", title="Outcome", role="category", filters=("eq", "in")),
        Column("tasks_total", "integer", title="Tasks"),
        Column("tasks_passed", "integer", title="Tasks passed", role="value"),
        Column("turns", "integer", title="Turns", role="value"),
        Column("max_turns", "integer", title="Turn budget"),
        Column("created_at", "datetime", title="Started", role="time", filters=("gte", "lt")),
        Column("finished_at", "datetime", title="Finished"),
        Column("duration_ms", "integer", title="Duration (ms)", role="value"),
        Column("mean_latency_ms", "float", title="Mean reply latency (ms)", role="value"),
        Column(
            "input_tokens",
            "integer",
            title="Input tokens",
            role="value",
            description="Null when any turn's usage is unknown; unknown is not zero.",
        ),
        Column("output_tokens", "integer", title="Output tokens", role="value", description="Null when unknown."),
        Column("tool_calls", "integer", title="Tool calls", role="value"),
        Column("complete", "boolean", title="Finished", description="The run reached a terminal status."),
        Column(
            "population",
            "string",
            title="Population",
            role="category",
            description="Always 'simulation': simulated traffic is never production.",
        ),
    ),
    metrics=(
        Metric("runs", "Runs"),
        Metric("passed", "Passed runs"),
        Metric("turn_limit", "Runs out of turns"),
        Metric("cancelled", "Cancelled runs"),
        Metric("errors", "Errored runs"),
        Metric("in_progress", "Runs in progress"),
    ),
    panels=("outcomes-per-target", "simulation-runs-per-day"),
)

CONTRACTS: dict[str, DatasetContract] = {
    contract.id: contract
    for contract in (EVALUATION_SCORES, EVALUATION_BATCH_SCORES, CONVERSATION_RATINGS, SIMULATION_RUNS)
}


def build(
    contract: DatasetContract,
    provider: Provider,
    *,
    title: str,
    panels: Sequence[DefaultPanel],
    description: str = "",
    **limits,
) -> Dataset:
    """The contract's dataset with the owner's provider, description and default panels.

    Columns and metrics come from the contract and cannot be overridden; ``panels`` must declare at
    least the contract's panel ids (more are allowed). ``limits`` passes ``default_limit``,
    ``max_limit`` or ``deadline_seconds`` through.
    """
    dataset = Dataset(
        id=contract.id,
        title=title,
        description=description,
        columns=contract.columns,
        metrics=contract.metrics,
        panels=tuple(panels),
        provider=provider,
        version=contract.version,
        **limits,
    )
    missing = conformance(dataset)
    if missing:
        raise ValueError(f"{contract.id} does not meet {CONTRACT}: {'; '.join(missing)}")
    return dataset


def conformance(dataset: Dataset) -> list[str]:
    """Every way ``dataset`` departs from its contract; empty when it conforms."""
    contract = CONTRACTS.get(dataset.id)
    if contract is None:
        return [f"{dataset.id} is not an Insights quality dataset"]
    problems = []
    if [c.descriptor() for c in dataset.columns] != [c.descriptor() for c in contract.columns]:
        problems.append("columns differ from the contract")
    if [m.descriptor()["id"] for m in dataset.metrics] != [m.id for m in contract.metrics]:
        problems.append("metrics differ from the contract")
    declared = {panel.id for panel in dataset.panels}
    absent = [panel for panel in contract.panels if panel not in declared]
    if absent:
        problems.append(f"missing default panels {absent}")
    if dataset.version != contract.version:
        problems.append(f"version {dataset.version} is not {contract.version}")
    return problems


__all__ = [
    "CONTRACT",
    "CONTRACTS",
    "CONVERSATION_RATINGS",
    "EVALUATION_BATCH_SCORES",
    "EVALUATION_SCORES",
    "RATING_MAX",
    "RATING_MIN",
    "SCORE_STATUSES",
    "SIMULATION_OUTCOMES",
    "SIMULATION_RUNS",
    "SIMULATION_STATUSES",
    "DatasetContract",
    "build",
    "conformance",
]
