"""Analytics' side of the Insights contract (ADR 0287): the readiness block discovery answers and the
application's shipped Insights layout."""

from __future__ import annotations

import contextlib
from types import SimpleNamespace

import pytest
import rb2.analytics
from fastapi.testclient import TestClient
from launcher_credential import Launcher
from rb2.analytics import Column, Dataset, DatasetResult, DefaultPanel, InsightsLayout, analytics
from rb2.analytics.access import SCOPE_ANALYTICS
from rb2.analytics.datasets import DatasetDefinitionError
from rb2.analytics.insights import CONTRACT
from rb2.experiments import experiments
from rb2.serve.app import build_fastapi_app
from rb2.web import WebChannel

from .insights_fixtures import fixture_dataset, fixture_datasets, load


@contextlib.contextmanager
def _client(db, monkeypatch, extensions):
    stub = Launcher()
    monkeypatch.setenv("RAGBITS_LAUNCHER", "1")
    monkeypatch.setenv("RAGBITS_LAUNCHER_PUBLIC_KEY", stub.public_key)
    monkeypatch.setenv("RAGBITS_INSTANCE_ID", stub.instance)
    for ext in extensions.values():
        if ext.configure:
            ext.configure(SimpleNamespace(agents=lambda: {}))
    app = build_fastapi_app(adapters={}, db=db, extensions={"web": WebChannel().extension(), **extensions})
    with TestClient(app, headers=stub.headers(SCOPE_ANALYTICS)) as client:
        yield client


def _discover(client) -> dict:
    answer = client.get("/api/analytics/datasets")
    assert answer.status_code == 200, answer.text
    return answer.json()


def _assert_readiness_shape(block: dict) -> None:
    """What the console's `readinessOf` accepts, and only the states a module may report."""
    assert block["contract"] == CONTRACT
    assert block["state"] in {"ready", "no_data", "unconfigured"}
    assert isinstance(block["summary"], str) and block["summary"]
    assert all(set(check) <= {"id", "label", "ok", "detail"} for check in block["checks"])
    assert block["next_action"] is None or set(block["next_action"]) == {"label", "route", "permission"}


def test_discovery_reports_ready_with_one_check_per_quality_dataset(db, monkeypatch):
    with _client(db, monkeypatch, {"analytics": analytics(datasets=fixture_datasets(), providers=False)}) as client:
        block = _discover(client)["insights"]
    _assert_readiness_shape(block)
    assert block["state"] == "ready"
    # The contract example's checks, in the Insights area's order.
    example = load("readiness.json")["modules"]["analytics"]["checks"]
    assert sorted(check["id"] for check in block["checks"]) == sorted(check["id"] for check in example)
    assert [check["id"] for check in block["checks"]] == [
        "dataset.evaluations.scores",
        "dataset.evaluations.batch_scores",
        "dataset.feedback.conversation_ratings",
        "dataset.simulations.runs",
    ]
    assert all(check["ok"] for check in block["checks"])
    assert block["summary"] == "Conversation analytics, 4 quality datasets, 10 default dataset panels"


def test_an_application_without_any_data_is_unconfigured_not_missing(db, monkeypatch):
    with _client(db, monkeypatch, {"analytics": analytics(native=False, providers=False)}) as client:
        discovered = _discover(client)
    assert discovered["datasets"] == []
    assert discovered["insights"]["state"] == "unconfigured"
    _assert_readiness_shape(discovered["insights"])


def test_a_quality_dataset_off_its_contract_fails_its_check_and_is_still_served(db, monkeypatch):
    def rows(query, context):
        return DatasetResult(rows=[])

    drifted = Dataset(
        id="feedback.conversation_ratings", title="Ratings", columns=[Column("rating", "integer")], provider=rows
    )
    with _client(db, monkeypatch, {"analytics": analytics(datasets=[drifted], providers=False)}) as client:
        discovered = _discover(client)
    (check,) = discovered["insights"]["checks"]
    assert check["ok"] is False and "columns differ" in check["detail"]
    assert [d["id"] for d in discovered["datasets"]] == ["feedback.conversation_ratings"]


def test_a_disabled_contributing_extension_drops_its_check_and_comes_back(db, monkeypatch):
    """A switched-off provider contributes no dataset and no readiness; re-enabled, both return."""
    monkeypatch.setattr(
        rb2.analytics,
        "discover_dataset_providers",
        lambda: {"experiments": (fixture_dataset("feedback.conversation_ratings"),)},
    )
    extensions = {"analytics": analytics(), "experiments": experiments()}
    with _client(db, monkeypatch, extensions) as client:
        runtime = client.app.state.runtime
        on = _discover(client)["insights"]["checks"]
        assert [check["id"] for check in on] == ["dataset.feedback.conversation_ratings"]

        async def switched_off():
            return frozenset({"experiments"})

        monkeypatch.setattr(runtime, "switched_off", switched_off)
        off = _discover(client)
        assert off["insights"]["checks"] == [] and off["insights"]["state"] == "ready"
        assert client.post("/api/analytics/datasets/feedback.conversation_ratings/query", json={}).status_code == 404

        async def nothing_off():
            return frozenset()

        monkeypatch.setattr(runtime, "switched_off", nothing_off)
        assert _discover(client)["insights"]["checks"] == on


# --- the shipped Insights layout ----------------------------------------------------------------


def _orders() -> Dataset:
    return Dataset(
        id="shop.orders",
        title="Orders",
        columns=[Column("total", "float", role="value")],
        panels=[DefaultPanel(id="revenue", title="Revenue")],
        provider=lambda query, context: DatasetResult(rows=[]),
    )


def test_discovery_carries_the_applications_insights_layout(db, monkeypatch):
    preset = InsightsLayout(
        panels=["evaluations.scores/pass-rate", "shop.orders/revenue", "annotation-label-distribution"],
        rest=False,
        title="Support quality",
    )
    feature = analytics(datasets=[_orders()], providers=False, insights=preset)
    with _client(db, monkeypatch, {"analytics": feature}) as client:
        discovered = _discover(client)
    assert discovered["layout"] == {
        "title": "Support quality",
        "panels": ["evaluations.scores/pass-rate", "shop.orders/revenue", "annotation-label-distribution"],
        "rest": False,
    }
    assert discovered["insights"]["summary"].endswith("3 default dataset panels; shipped layout: Support quality")


def test_without_a_layout_discovery_names_none(db, monkeypatch):
    with _client(db, monkeypatch, {"analytics": analytics(datasets=[_orders()], providers=False)}) as client:
        assert "layout" not in _discover(client)


@pytest.mark.parametrize(
    ("preset", "message"),
    [
        (InsightsLayout(panels=["shop.orders/missing"]), "declares no panel 'missing'"),
        (InsightsLayout(panels=["Shop Orders"]), "is not a panel id"),
        (InsightsLayout(panels=["revenue", "revenue"]), "twice"),
        (InsightsLayout(panels=[], rest=False), "at least one panel"),
        (InsightsLayout(panels=[f"p{i}" for i in range(51)]), "at most 50"),
    ],
)
def test_an_invalid_layout_fails_the_build_naming_the_problem(preset, message):
    with pytest.raises(DatasetDefinitionError, match=message):
        analytics(datasets=[_orders()], providers=False, insights=preset)


def test_a_layout_may_name_a_provided_panel_whose_extension_is_not_installed():
    """A provider that is absent here is only checked for shape: the panel is just not drawn."""
    analytics(providers=False, insights=InsightsLayout(panels=["simulations.runs/outcomes-per-target"]))
