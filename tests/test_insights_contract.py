"""The Insights contract (``ragbits.insights.v1``, ADR 0287): the frozen dataset shapes, their
normative fixtures, and the rating, readiness and link examples every feature builds against."""

from __future__ import annotations

import asyncio
from statistics import mean

import pytest
from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError
from rb2.analytics import Column, DatasetResult, DefaultPanel
from rb2.analytics.dataset_router import QueryBody, run_dataset
from rb2.analytics.insights import (
    CONTRACTS,
    CONVERSATION_RATINGS,
    EVALUATION_SCORES,
    RATING_MAX,
    RATING_MIN,
    SCORE_STATUSES,
    SIMULATION_OUTCOMES,
    SIMULATION_STATUSES,
    build,
    conformance,
)

from .insights_fixtures import dataset_fixture, fixture_dataset, load


def _read(dataset, body=None, **kwargs):
    return asyncio.run(run_dataset(dataset, QueryBody(**(body or {})), db=None, operator=None, **kwargs))


@pytest.mark.parametrize("dataset_id", sorted(CONTRACTS))
def test_fixture_declares_exactly_the_contract(dataset_id):
    contract, fixture = CONTRACTS[dataset_id], dataset_fixture(dataset_id)
    assert fixture["columns"] == [column.descriptor() for column in contract.columns]
    assert [metric["id"] for metric in fixture["metrics"]] == [metric.id for metric in contract.metrics]
    assert fixture["panels"] == list(contract.panels)
    assert set(fixture["result"]["metrics"]) == {metric.id for metric in contract.metrics}


@pytest.mark.parametrize("dataset_id", sorted(CONTRACTS))
def test_fixture_rows_pass_the_providers_own_validation(dataset_id):
    answer = _read(fixture_dataset(dataset_id))
    assert isinstance(answer, dict), answer
    assert len(answer["rows"]) == len(dataset_fixture(dataset_id)["result"]["rows"])
    assert answer["stats"]["complete"] is True
    assert answer["metrics"] == dataset_fixture(dataset_id)["result"]["metrics"]


def test_fixture_dataset_honours_declared_filters():
    answer = _read(
        fixture_dataset("feedback.conversation_ratings"), {"filters": [{"column": "rating", "op": "gte", "value": 3}]}
    )
    assert sorted(row["rating"] for row in answer["rows"]) == [3, 4, 5]


def test_online_scores_keep_every_column_adr_0271_shipped():
    """Saved layouts name the old columns: the contract only adds after them."""
    from rb2.evaluations.analytics import datasets

    shipped = next(d for d in datasets() if d.id == EVALUATION_SCORES.id)
    old = [column.descriptor() for column in shipped.columns]
    assert [column.descriptor() for column in EVALUATION_SCORES.columns][: len(old)] == old


def test_errors_and_missing_values_are_never_zero():
    for dataset_id in ("evaluations.scores", "evaluations.batch_scores"):
        for row in dataset_fixture(dataset_id)["result"]["rows"]:
            assert row["status"] in SCORE_STATUSES
            if row["status"] == "error":
                assert row["value"] is None and row["passed"] is None and row["error"]
            else:
                assert row["value"] is not None and row["error"] is None


def test_score_metrics_count_their_rows():
    fixture = dataset_fixture("evaluations.scores")["result"]
    rows = fixture["rows"]
    assert fixture["metrics"]["scored"] == sum(row["status"] == "scored" for row in rows)
    assert fixture["metrics"]["errors"] == sum(row["status"] == "error" for row in rows)
    assert fixture["metrics"]["stale"] == sum(row["stale"] for row in rows)
    assert fixture["metrics"]["conversations"] == len({(row["tenant_id"], row["conversation_id"]) for row in rows})


def test_ratings_zero_is_rated_and_unrated_has_no_row():
    fixture = dataset_fixture("feedback.conversation_ratings")["result"]
    ratings = [row["rating"] for row in fixture["rows"]]
    assert all(isinstance(r, int) and RATING_MIN <= r <= RATING_MAX for r in ratings)
    assert 0 in ratings
    assert fixture["metrics"]["rated"] == len(ratings)
    assert fixture["metrics"]["zero_ratings"] == ratings.count(0)
    assert fixture["metrics"]["mean_rating"] == mean(ratings)


def test_a_retained_rating_links_to_nothing():
    for row in dataset_fixture("feedback.conversation_ratings")["result"]["rows"]:
        if row["retained"]:
            assert row["tenant_id"] is None and row["conversation_id"] is None
        else:
            assert row["tenant_id"] and row["conversation_id"]


def test_simulation_runs_are_their_own_population():
    roles = {column.role for column in CONTRACTS["simulations.runs"].columns}
    assert not roles & {"conversation_tenant", "conversation_id"}
    fixture = dataset_fixture("simulations.runs")["result"]
    for row in fixture["rows"]:
        assert row["population"] == "simulation"
        assert row["status"] in SIMULATION_STATUSES and row["outcome"] in SIMULATION_OUTCOMES
        assert row["complete"] == (row["status"] not in {"queued", "running"})
        assert (row["outcome"] == "turn_limit") == (row["status"] == "failed")
    counts = {outcome: sum(row["outcome"] == outcome for row in fixture["rows"]) for outcome in SIMULATION_OUTCOMES}
    assert fixture["metrics"] == {
        "runs": len(fixture["rows"]),
        "passed": counts["passed"],
        "turn_limit": counts["turn_limit"],
        "cancelled": counts["cancelled"],
        "errors": counts["error"],
        "in_progress": counts["in_progress"],
    }


def test_build_refuses_a_dataset_missing_a_contract_panel():
    with pytest.raises(ValueError, match="missing default panels"):
        build(CONVERSATION_RATINGS, lambda q, c: DatasetResult(rows=[]), title="Ratings", panels=[])


def test_conformance_names_a_drifted_column():
    from rb2.analytics import Dataset

    drifted = Dataset(
        id=CONVERSATION_RATINGS.id,
        title="Ratings",
        columns=[*CONVERSATION_RATINGS.columns[:-1], Column("retained", "string")],
        metrics=CONVERSATION_RATINGS.metrics,
        panels=[DefaultPanel(id=panel, title=panel) for panel in CONVERSATION_RATINGS.panels],
        provider=lambda q, c: DatasetResult(rows=[]),
    )
    assert conformance(drifted) == ["columns differ from the contract"]


def test_a_provider_reads_its_extensions_running_state():
    seen = []

    def provider(query, context):
        seen.append((context.state_of("feedback"), context.state_of("absent")))
        return DatasetResult(rows=[], metrics={})

    dataset = build(
        CONVERSATION_RATINGS,
        provider,
        title="Ratings",
        panels=[DefaultPanel(id=panel, title=panel) for panel in CONVERSATION_RATINGS.panels],
    )
    _read(dataset, state_of={"feedback": "running"}.get)
    _read(dataset)
    assert seen == [("running", None), (None, None)]


class _RatingBody(BaseModel):
    """The rating body as the contract states it — the reference rb2-feedback must match."""

    model_config = ConfigDict(extra="forbid")
    rating: StrictInt = Field(ge=RATING_MIN, le=RATING_MAX)


def test_rating_examples_and_invalid_bodies():
    fixture = load("rating.json")
    for example in fixture["examples"]:
        body = example["request"]["body"]
        if example["request"]["method"] == "PUT" and example["response"]["status"] == 200:
            assert _RatingBody.model_validate(body).rating == example["response"]["body"]["rating"]
    for body in fixture["invalid_bodies"]:
        with pytest.raises(ValidationError):
            _RatingBody.model_validate_json(__import__("json").dumps(body))


def test_readiness_modules_report_only_their_own_states():
    fixture = load("readiness.json")
    for block in fixture["modules"].values():
        assert block["contract"] == "ragbits.insights.v1"
        assert block["state"] in {"ready", "no_data", "unconfigured"}
    states = set(load("status.json")["states"])
    assert {entry["state"] for entry in load("status.json")["features"]} <= states
