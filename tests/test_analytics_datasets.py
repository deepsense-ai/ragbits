"""Application analytics datasets: definitions, the two fixed operations, and the example contracts.

What is pinned here is the library's side of the dataset contract — the console reads the same
example fixtures in ``launcher/console/src/analytics/datasets.test.ts``, and the launcher's relay and
permission gates are pinned in ``launcher/ragbits/src/admin.rs``.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from launcher_credential import Launcher
from rb2.analytics import (
    Column,
    Dataset,
    DatasetAccessDenied,
    DatasetDefinitionError,
    DatasetResult,
    DefaultPanel,
    Metric,
    TimeBucket,
    analytics,
)
from rb2.analytics import dataset_router as dataset_router_module
from rb2.analytics.access import SCOPE_ANALYTICS
from rb2.analytics.dataset_router import QueryBody, run_dataset
from rb2.serve.app import build_fastapi_app
from rb2.serve.application import RagbitsApp
from rb2.web import WebChannel

EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "analytics_datasets"

ROWS = [
    {"order_id": "a", "placed_on": datetime(2026, 1, 1, tzinfo=timezone.utc), "region": "emea", "total": 10.0},
    {"order_id": "b", "placed_on": datetime(2026, 1, 2, tzinfo=timezone.utc), "region": "amer", "total": 20.5},
    {"order_id": "c", "placed_on": datetime(2026, 1, 3), "region": "emea", "total": 3},
]


@pytest.fixture(autouse=True)
def _no_dataset_providers(monkeypatch):
    """These pin the application's own datasets; installed providers are tested in
    ``test_analytics_dataset_providers.py``."""
    monkeypatch.setattr("rb2.analytics.discover_dataset_providers", lambda: {})


def _columns() -> list[Column]:
    return [
        Column("order_id", "string", role="identifier"),
        Column("placed_on", "datetime", role="time", filters=("gte", "lt")),
        Column("region", "string", role="category", filters=("eq", "in")),
        Column("total", "float", role="value"),
    ]


def _in_memory(query, context) -> DatasetResult:
    matched = [row for row in ROWS if query.matches(row)]
    return DatasetResult(
        rows=matched[: query.limit],
        truncated=len(matched) > query.limit,
        total_rows=len(matched),
        metrics={"revenue": sum(row["total"] for row in matched)},
    )


def _dataset(**overrides) -> Dataset:
    fields = {
        "id": "shop.orders",
        "title": "Orders",
        "columns": _columns(),
        "metrics": [Metric("revenue", "revenue", format="currency_usd")],
        "panels": [
            DefaultPanel(
                id="by-day",
                title="Revenue per day",
                plugin="Y Line",
                columns=("total",),
                group_by=("day",),
                time_bucket=TimeBucket("placed_on", "D", name="day"),
            )
        ],
        "provider": _in_memory,
    }
    fields.update(overrides)
    return Dataset(**fields)


# --- definitions --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"id": "orders"}, "namespaced"),
        ({"id": "Shop.Orders"}, "namespaced"),
        ({"columns": [Column("x", "string"), Column("x", "integer")]}, "duplicate column"),
        ({"columns": [Column("bad name", "string")]}, "invalid column"),
        ({"columns": [Column("x", "decimal")]}, "unknown type"),  # type: ignore[arg-type]
        ({"columns": [Column("x", "string", role="time")]}, "not a datetime"),
        ({"columns": [Column("x", "string", filters=("gte",))]}, "range filters"),
        ({"columns": [Column("t", "string", role="conversation_tenant")]}, "conversation link"),
        ({"columns": [Column("t", "integer", role="conversation_id")]}, "must be a string"),
        ({"panels": [DefaultPanel(id="p", title="P", columns=("missing",))]}, "unknown column 'missing'"),
        ({"panels": [DefaultPanel(id="p", title="P", plugin="Heatmap")]}, "unsupported plugin"),  # type: ignore[arg-type]
        (
            {"panels": [DefaultPanel(id="p", title="P", time_bucket=TimeBucket("region", "D"))]},
            "not a datetime column",
        ),
        ({"panels": [DefaultPanel(id="p", title="P"), DefaultPanel(id="p", title="Q")]}, "duplicate panel"),
        ({"default_limit": 0}, "limits"),
        ({"max_limit": 1_000_000}, "limits"),
        ({"deadline_seconds": 0}, "deadline_seconds"),
        ({"metrics": [Metric("m", "M", format="money")]}, "unknown format"),  # type: ignore[arg-type]
        ({"provider": "module:function"}, "callable"),
    ],
)
def test_an_invalid_definition_fails_at_build_naming_the_dataset(overrides, message) -> None:
    with pytest.raises(DatasetDefinitionError, match=message) as raised:
        _dataset(**overrides)
    assert "analytics dataset" in str(raised.value)


def test_two_datasets_may_not_share_an_id() -> None:
    with pytest.raises(DatasetDefinitionError, match="duplicate analytics dataset"):
        analytics(datasets=[_dataset(), _dataset()])


def test_the_descriptor_is_data_only_and_never_carries_the_provider() -> None:
    descriptor = _dataset().descriptor()
    assert descriptor["id"] == "shop.orders"
    assert descriptor["columns"][1] == {
        "name": "placed_on",
        "type": "datetime",
        "title": "placed_on",
        "role": "time",
        "description": "",
        "filters": ["gte", "lt"],
    }
    assert descriptor["panels"][0]["time_bucket"] == {"column": "placed_on", "unit": "D", "name": "day"}
    assert descriptor["limits"]["max_rows"] == 100_000
    assert "provider" not in repr(descriptor) and "_in_memory" not in repr(descriptor)


def test_use_replaces_the_installed_default_with_the_configured_feature() -> None:
    app = RagbitsApp()
    configured = analytics(datasets=[_dataset()])
    app.use(configured)
    assert app._resolve_extensions()["analytics"] is configured


# --- routes -------------------------------------------------------------------------------------


@contextlib.contextmanager
def _client(db, monkeypatch, extension, *, signed: bool = True):
    stub = Launcher()
    monkeypatch.setenv("RAGBITS_LAUNCHER", "1")
    monkeypatch.setenv("RAGBITS_LAUNCHER_PUBLIC_KEY", stub.public_key)
    monkeypatch.setenv("RAGBITS_INSTANCE_ID", stub.instance)
    extension.configure(SimpleNamespace(agents=lambda: {"classifier": object()}))
    app = build_fastapi_app(adapters={}, db=db, extensions={"web": WebChannel().extension(), "analytics": extension})
    headers = stub.headers(SCOPE_ANALYTICS) if signed else {}
    with TestClient(app, headers=headers) as client:
        yield client


def test_both_operations_refuse_a_call_the_launcher_did_not_sign(db, monkeypatch) -> None:
    with _client(db, monkeypatch, analytics(datasets=[_dataset()]), signed=False) as client:
        assert client.get("/api/analytics/datasets").status_code == 401
        assert client.post("/api/analytics/datasets/shop.orders/query", json={}).status_code == 401


def test_discovery_is_authenticated_and_the_public_config_names_no_schema(db, monkeypatch) -> None:
    with _client(db, monkeypatch, analytics(datasets=[_dataset()])) as client:
        discovered = client.get("/api/analytics/datasets").json()
        public = client.get("/api/config").json()["features"]["analytics"]
    assert discovered["schema_version"] == 1
    assert [dataset["id"] for dataset in discovered["datasets"]] == ["shop.orders"]
    assert public["datasets"] == {"endpoint": "/api/analytics/datasets"}
    for private in ("shop.orders", "placed_on", "Revenue per day"):
        assert private not in repr(public)


def test_a_feature_without_datasets_exposes_no_dataset_operation(db, monkeypatch) -> None:
    """Discovery still answers — it carries the Insights readiness — but lists nothing to read."""
    with _client(db, monkeypatch, analytics(providers=False)) as client:
        discovered = client.get("/api/analytics/datasets").json()
        assert discovered["datasets"] == [] and discovered["insights"]["state"] == "ready"
        assert client.post("/api/analytics/datasets/shop.orders/query", json={}).status_code == 404
        assert "datasets" not in client.get("/api/config").json()["features"]["analytics"]


def test_a_datasets_only_feature_serves_no_native_facts(db, monkeypatch) -> None:
    with _client(db, monkeypatch, analytics(datasets=[_dataset()], native=False)) as client:
        assert client.get("/api/analytics/facts").status_code == 404
        assert client.get("/api/analytics/pulse").status_code == 404
        assert client.get("/api/analytics/datasets").status_code == 200
        panel = client.get("/api/config").json()["features"]["analytics"]["panel"]
    assert panel == {"title": "Analytics", "endpoint": "/api/analytics/datasets", "native": False}


def test_a_read_returns_validated_rows_metrics_and_completeness(db, monkeypatch) -> None:
    with _client(db, monkeypatch, analytics(datasets=[_dataset()])) as client:
        body = client.post(
            "/api/analytics/datasets/shop.orders/query",
            json={"limit": 1, "filters": [{"column": "region", "op": "eq", "value": "emea"}]},
        ).json()
    assert body["dataset"] == {"id": "shop.orders", "version": 1}
    # The naive datetime reads as UTC, and the integer total is a float on the wire.
    assert body["rows"] == [
        {"order_id": "a", "placed_on": "2026-01-01T00:00:00+00:00", "region": "emea", "total": 10.0}
    ]
    assert body["metrics"] == {"revenue": 13.0}
    assert body["stats"] == {
        "returned_rows": 1,
        "limit": 1,
        "truncated": True,
        "complete": True,
        "total_rows": 2,
        "stop_reason": None,
    }


def test_a_range_filter_compares_datetimes(db, monkeypatch) -> None:
    with _client(db, monkeypatch, analytics(datasets=[_dataset()])) as client:
        body = client.post(
            "/api/analytics/datasets/shop.orders/query",
            json={"filters": [{"column": "placed_on", "op": "gte", "value": "2026-01-02T00:00:00Z"}]},
        ).json()
    assert [row["order_id"] for row in body["rows"]] == ["b", "c"]


@pytest.mark.parametrize(
    "body",
    [
        {"limit": 0},
        {"limit": 100_001},
        {"limit": True},
        {"filters": [{"column": "nope", "op": "eq", "value": "x"}]},
        {"filters": [{"column": "total", "op": "eq", "value": 1}]},
        {"filters": [{"column": "region", "op": "gte", "value": "a"}]},
        {"filters": [{"column": "region", "op": "in", "value": []}]},
        {"filters": [{"column": "placed_on", "op": "gte", "value": "yesterday"}]},
        {"filters": [{"column": "region", "op": "eq", "value": "x"}] * 17},
        {"sql": "select * from orders"},
    ],
)
def test_a_malformed_query_is_refused(db, monkeypatch, body) -> None:
    with _client(db, monkeypatch, analytics(datasets=[_dataset()])) as client:
        response = client.post("/api/analytics/datasets/shop.orders/query", json=body)
    assert response.status_code == 422, response.text


def test_an_unknown_dataset_is_not_found(db, monkeypatch) -> None:
    with _client(db, monkeypatch, analytics(datasets=[_dataset()])) as client:
        response = client.post("/api/analytics/datasets/shop.refunds/query", json={})
    assert response.status_code == 404
    assert response.json()["error"] == "unknown_dataset"


def _answer(dataset: Dataset, body: dict | None = None, **kwargs):
    return asyncio.run(run_dataset(dataset, QueryBody(**(body or {})), db=None, operator=None, **kwargs))


def test_the_limit_holds_even_when_a_provider_ignores_it() -> None:
    greedy = _dataset(provider=lambda query, context: DatasetResult(rows=ROWS))
    body = _answer(greedy, {"limit": 2})
    assert body["stats"]["returned_rows"] == 2
    assert body["stats"]["truncated"] is True


def test_empty_data_is_an_answer_not_a_failure() -> None:
    body = _answer(_dataset(provider=lambda query, context: DatasetResult(rows=[])))
    assert body["rows"] == [] and body["stats"]["truncated"] is False


def test_a_provider_failure_is_reported_distinctly_from_empty_data() -> None:
    def broken(query, context):
        raise RuntimeError("warehouse unreachable")

    response = _answer(_dataset(provider=broken))
    assert response.status_code == 502
    assert b'"provider_failed"' in response.body
    # The cause is logged, never echoed to the browser.
    assert b"warehouse" not in response.body


@pytest.mark.parametrize(
    "rows",
    [
        [{"order_id": "a", "surprise": 1}],
        [{"order_id": 7}],
        [{"total": "12.00"}],
        [{"total": float("nan")}],
        [{"placed_on": "not a date"}],
        ["not a row"],
    ],
)
def test_a_provider_answer_outside_its_declaration_is_a_contract_error(rows) -> None:
    response = _answer(_dataset(provider=lambda query, context: DatasetResult(rows=rows)))
    assert response.status_code == 502
    assert b'"provider_contract"' in response.body


def test_an_undeclared_metric_is_a_contract_error() -> None:
    response = _answer(_dataset(provider=lambda query, context: DatasetResult(rows=[], metrics={"profit": 1})))
    assert response.status_code == 502


def test_the_application_can_refuse_an_operator_the_launcher_admitted() -> None:
    seen: list[str | None] = []

    def strict(query, context):
        seen.append(context.operator)
        raise DatasetAccessDenied("orders are finance-only")

    dataset = _dataset(provider=strict)
    response = asyncio.run(run_dataset(dataset, QueryBody(), db=None, operator="ada@example.com"))
    assert response.status_code == 403
    assert seen == ["ada@example.com"]


def test_the_operator_rides_the_signed_call_to_the_provider(db, monkeypatch) -> None:
    seen: list[str | None] = []

    def recording(query, context):
        seen.append(context.operator)
        return DatasetResult(rows=[])

    with _client(db, monkeypatch, analytics(datasets=[_dataset(provider=recording)])) as client:
        client.post("/api/analytics/datasets/shop.orders/query?operator=ada%40example.com", json={})
    assert seen == ["ada@example.com"]


def test_a_provider_that_outlives_its_deadline_times_out(monkeypatch) -> None:
    monkeypatch.setattr(dataset_router_module, "GRACE_SECONDS", 0.05)

    async def slow(query, context):
        await asyncio.sleep(5)
        return DatasetResult(rows=[])

    response = _answer(_dataset(provider=slow, deadline_seconds=0.05))
    assert response.status_code == 504
    assert b'"provider_timeout"' in response.body


def test_a_caller_that_goes_away_cancels_a_synchronous_provider() -> None:
    observed = threading.Event()

    def patient(query, context):
        stop = time.monotonic() + 5
        while time.monotonic() < stop:
            if context.cancelled():
                observed.set()
                return DatasetResult(rows=[], complete=False, stop_reason=context.stop_reason())
            time.sleep(0.01)
        return DatasetResult(rows=[])

    async def gone() -> bool:
        return True

    body = _answer(_dataset(provider=patient), disconnected=gone)
    assert observed.is_set()
    assert body["stats"]["complete"] is False
    assert body["stats"]["stop_reason"] == "cancelled"


# --- the two example configurations -------------------------------------------------------------


def _fixtures_module():
    spec = importlib.util.spec_from_file_location("analytics_dataset_fixtures", EXAMPLES / "fixtures.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("name", ["support_desk", "shop_orders"])
def test_the_committed_console_fixture_is_what_the_example_serves(name) -> None:
    """Regenerate with ``uv run python examples/analytics_datasets/fixtures.py``."""
    fixtures = _fixtures_module()
    assert (EXAMPLES / "fixtures" / f"{name}.json").read_text() == fixtures.render(name)


def test_the_two_examples_are_materially_different_configurations() -> None:
    fixtures = _fixtures_module()
    support, shop = fixtures.build("support_desk"), fixtures.build("shop_orders")
    support_ids = {column["name"] for column in support["discovery"]["datasets"][0]["columns"]}
    shop_ids = {column["name"] for column in shop["discovery"]["datasets"][0]["columns"]}
    assert support_ids.isdisjoint(shop_ids)
    assert support["features"]["analytics"]["panel"]["native"] is True
    assert shop["features"]["analytics"]["panel"]["native"] is False
    roles = {column["role"] for column in support["discovery"]["datasets"][0]["columns"]}
    assert {"conversation_tenant", "conversation_id"} <= roles


def test_the_shop_example_serves_through_its_own_app(db, monkeypatch) -> None:
    spec = importlib.util.spec_from_file_location("shop_orders_example", EXAMPLES / "shop_orders.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    extension = module.build_app()._resolve_extensions()["analytics"]
    with _client(db, monkeypatch, extension) as client:
        body = client.post(
            "/api/analytics/datasets/shop.orders/query",
            json={"limit": 5, "filters": [{"column": "region", "op": "in", "value": ["emea", "apac"]}]},
        ).json()
    assert {row["region"] for row in body["rows"]} <= {"emea", "apac"}
    assert body["stats"]["truncated"] is True
    assert body["metrics"]["orders"] == 400


@pytest.mark.parametrize("flag", ["complete", "truncated"])
@pytest.mark.parametrize("value", ["false", 0, None])
def test_provider_completeness_flags_are_not_coerced(flag, value) -> None:
    response = _answer(_dataset(provider=lambda query, context: DatasetResult(rows=[], **{flag: value})))
    assert response.status_code == 502
    assert b'"provider_contract"' in response.body


def test_socket_disconnect_reaches_the_dataset_provider() -> None:
    """A relay closing its upstream socket reaches the real route's cooperative context."""
    import socket
    import threading
    import time

    import uvicorn
    from fastapi import FastAPI
    from rb2.analytics.access import require_launcher_read
    from rb2.analytics.dataset_router import dataset_router

    entered = threading.Event()
    stopped = threading.Event()

    async def patient(query, context):
        entered.set()
        while not context.cancelled():
            await asyncio.sleep(0.01)
        stopped.set()
        return DatasetResult(rows=[], complete=False, stop_reason=context.stop_reason())

    app = FastAPI()
    # Authorization is covered by signed-token route tests above. This test isolates socket
    # disconnect delivery through ASGI to the actual dataset route and provider context.
    app.dependency_overrides[require_launcher_read] = lambda: None
    app.include_router(dataset_router([_dataset(provider=patient)]))
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    address = listener.getsockname()
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
    thread = threading.Thread(target=lambda: server.run(sockets=[listener]), daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 3
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.started
        with socket.create_connection(address, timeout=3) as caller:
            caller.sendall(
                b"POST /api/analytics/datasets/shop.orders/query HTTP/1.1\r\n"
                b"Host: localhost\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"
            )
            assert entered.wait(3), "request did not reach provider"
        assert stopped.wait(3), "provider did not observe upstream disconnect"
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        listener.close()
    assert not thread.is_alive()


# --- retired layouts: legacy ids, shipped order, and an application's saved-panel import ---------


def test_a_default_panel_declares_the_saved_ids_and_order_it_answers_for() -> None:
    panel = DefaultPanel(id="by-day", title="Revenue per day", legacy_ids=("shop-revenue", "old:by_day"), order=3)
    descriptor = _dataset(panels=[panel]).descriptor()["panels"][0]
    assert descriptor["legacy_ids"] == ["shop-revenue", "old:by_day"]
    assert descriptor["order"] == 3
    # Undeclared, neither key appears: an existing application's descriptor is unchanged.
    plain = _dataset().descriptor()["panels"][0]
    assert "legacy_ids" not in plain and "order" not in plain


@pytest.mark.parametrize(
    ("panel", "message"),
    [
        (DefaultPanel(id="p", title="P", legacy_ids=("../facts",)), "legacy_ids"),
        (DefaultPanel(id="p", title="P", legacy_ids=tuple(f"id-{n}" for n in range(9))), "legacy_ids"),
        (DefaultPanel(id="p", title="P", order=True), "order"),  # type: ignore[arg-type]
        (DefaultPanel(id="p", title="P", order=5000), "order"),
    ],
)
def test_malformed_legacy_ids_or_order_fail_at_build(panel, message) -> None:
    with pytest.raises(DatasetDefinitionError, match=message):
        _dataset(panels=[panel])


def test_a_saved_panel_id_resolves_to_exactly_one_panel() -> None:
    first = _dataset(panels=[DefaultPanel(id="a", title="A", legacy_ids=("old-a",))])
    second = _dataset(id="shop.refunds", panels=[DefaultPanel(id="b", title="B", legacy_ids=("old-a",))])
    with pytest.raises(DatasetDefinitionError, match="ambiguous"):
        analytics(datasets=[first, second])
    # A current panel id (`dataset/panel`) can never be declared as a saved one: no slash is allowed.
    with pytest.raises(DatasetDefinitionError, match="legacy_ids"):
        _dataset(id="shop.refunds", panels=[DefaultPanel(id="b", title="B", legacy_ids=("shop.orders/a",))])


def test_a_layout_import_needs_datasets_to_import_onto() -> None:
    with pytest.raises(DatasetDefinitionError, match="layout_import"):
        analytics(layout_import=lambda operator: [])


def test_the_layout_import_reads_the_operators_panels_mapped_onto_datasets(db, monkeypatch) -> None:
    from rb2.analytics import ImportedPanel

    seen: list[str | None] = []

    async def earlier(operator):
        seen.append(operator)
        return [ImportedPanel("shop.orders", "Old revenue", {"plugin": "Y Bar", "columns": ["total"]})]

    with _client(db, monkeypatch, analytics(datasets=[_dataset()], layout_import=earlier)) as client:
        assert client.get("/api/analytics/datasets").json()["imports"] is True
        answer = client.get("/api/analytics/datasets/imports?operator=ada%40example.com")
    assert answer.status_code == 200
    assert answer.json() == {
        "panels": [
            {"dataset": "shop.orders", "title": "Old revenue", "config": {"plugin": "Y Bar", "columns": ["total"]}}
        ]
    }
    assert seen == ["ada@example.com"]


def test_without_a_layout_import_there_is_no_import_operation(db, monkeypatch) -> None:
    with _client(db, monkeypatch, analytics(datasets=[_dataset()])) as client:
        assert "imports" not in client.get("/api/analytics/datasets").json()
        assert client.get("/api/analytics/datasets/imports").status_code == 404


def test_the_layout_import_refuses_an_unsigned_call(db, monkeypatch) -> None:
    extension = analytics(datasets=[_dataset()], layout_import=lambda operator: [])
    with _client(db, monkeypatch, extension, signed=False) as client:
        assert client.get("/api/analytics/datasets/imports").status_code == 401


@pytest.mark.parametrize(
    ("answer", "status", "error"),
    [
        (lambda operator: [object()], 502, "import_contract"),
        (lambda operator: [_imported("other.table")], 502, "import_contract"),
        (lambda operator: [_imported("shop.orders", config={"x": float("nan")})], 502, "import_contract"),
        (lambda operator: [_imported("shop.orders", config={"x": "y" * 70_000})], 502, "import_contract"),
        (lambda operator: [_imported("shop.orders")] * 51, 502, "import_contract"),
        (lambda operator: (_ for _ in ()).throw(RuntimeError("store down")), 502, "import_failed"),
        (lambda operator: (_ for _ in ()).throw(DatasetAccessDenied("not yours")), 403, "access_denied"),
    ],
)
def test_a_failing_or_malformed_import_is_an_error_never_an_empty_answer(answer, status, error) -> None:
    response = asyncio.run(dataset_router_module.run_import([_dataset()], answer, "ada@example.com"))
    assert response.status_code == status
    assert error in response.body.decode()


def _imported(dataset: str, config: dict | None = None):
    from rb2.analytics import ImportedPanel

    return ImportedPanel(dataset, "Panel", config if config is not None else {"plugin": "Datagrid"})
