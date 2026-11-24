"""Provided analytics datasets (ADR 0270): another extension's datasets, served while it is enabled."""

from __future__ import annotations

import contextlib
import importlib.metadata
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from launcher_credential import Launcher
from rb2.analytics import (
    Column,
    Dataset,
    DatasetResult,
    analytics,
    discover_dataset_providers,
    provided_datasets,
)
from rb2.analytics.access import SCOPE_ANALYTICS
from rb2.analytics.datasets import DatasetDefinitionError
from rb2.experiments import experiments
from rb2.serve.app import build_fastapi_app
from rb2.web import WebChannel


def _rows(query, context):
    return DatasetResult(rows=[{"n": 1}])


def _dataset(ident: str) -> Dataset:
    return Dataset(id=ident, title="T", columns=[Column("n", "integer")], provider=_rows)


class _EntryPoint:
    def __init__(self, name, answer):
        self.name, self._answer = name, answer

    def load(self):
        return self._answer


def test_a_provider_must_namespace_its_datasets_by_its_own_id():
    assert [d.id for d in provided_datasets("probe", [_dataset("probe.rows")])] == ["probe.rows"]
    with pytest.raises(DatasetDefinitionError, match="must be named probe"):
        provided_datasets("probe", [_dataset("shop.orders")])


def test_a_broken_provider_is_left_out(monkeypatch):
    def boom():
        raise RuntimeError("no")

    eps = [
        _EntryPoint("probe", lambda: [_dataset("probe.rows")]),
        _EntryPoint("bad", boom),
        _EntryPoint("thief", lambda: [_dataset("shop.orders")]),
    ]
    monkeypatch.setattr(
        importlib.metadata, "entry_points", lambda group: eps if group == "rb2.analytics.datasets" else []
    )
    assert {k: [d.id for d in v] for k, v in discover_dataset_providers().items()} == {"probe": ["probe.rows"]}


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


def _ids(client) -> list[str]:
    return [d["id"] for d in client.get("/api/analytics/datasets").json()["datasets"]]


def test_an_enabled_providers_datasets_are_discovered_and_read(db, monkeypatch):
    with _client(db, monkeypatch, {"analytics": analytics(), "experiments": experiments()}) as client:
        assert {"experiments.assignments", "experiments.conversations", "experiments.scores"} <= set(_ids(client))
        read = client.post("/api/analytics/datasets/experiments.assignments/query", json={})
        assert read.status_code == 200 and read.json()["rows"] == []


def test_a_provider_whose_extension_is_not_enabled_contributes_nothing(db, monkeypatch):
    with _client(db, monkeypatch, {"analytics": analytics()}) as client:
        assert not any(i.startswith("experiments.") for i in _ids(client))
        assert client.post("/api/analytics/datasets/experiments.assignments/query", json={}).status_code == 404


def test_a_switched_off_provider_contributes_nothing(db, monkeypatch):
    extensions = {"analytics": analytics(), "experiments": experiments()}
    with _client(db, monkeypatch, extensions) as client:
        runtime = client.app.state.runtime

        async def switched_off():
            return frozenset({"experiments"})

        monkeypatch.setattr(runtime, "switched_off", switched_off)
        assert not any(i.startswith("experiments.") for i in _ids(client))


def test_providers_can_be_turned_off_by_the_application(db, monkeypatch):
    with _client(db, monkeypatch, {"analytics": analytics(providers=False), "experiments": experiments()}) as client:
        assert client.get("/api/analytics/datasets").json()["datasets"] == []
        assert client.post("/api/analytics/datasets/experiments.assignments/query", json={}).status_code == 404
