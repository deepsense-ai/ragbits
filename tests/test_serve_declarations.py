"""Search activation through its factory and disable switches."""

from __future__ import annotations

import pytest
import rb2
from fastapi.testclient import TestClient
from rb2.core.extension import Extension
from rb2.web import WebChannel


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    for name in (
        "RAGBITS_DISABLE_EXTENSIONS",
        "RAGBITS_AGGREGATE_URL",
        "RAGBITS_AGGREGATE_TOKEN",
        "RAGBITS_FRONTEND_DIST",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BASE_URL", "http://localhost:8000")
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "")
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")


@pytest.mark.parametrize("mode", ["installed", "configured", "disabled", "environment-disabled"])
def test_search_activation_uses_its_factory_and_disable_switches(db_conn, monkeypatch, mode):
    from rb2.search import search
    from rb2.serve import configuration
    from rb2.serve.routes import api_endpoints

    monkeypatch.setattr(
        configuration,
        "discover_extensions",
        lambda: {
            "search": search(conversation_limit=20, result_limit=5),
            "web": WebChannel().extension(),
        },
    )
    app = rb2.create_app()
    if mode == "configured":
        app.configure([search(conversation_limit=20, result_limit=2)])
    elif mode == "disabled":
        app.disable("search")
    elif mode == "environment-disabled":
        monkeypatch.setenv("RAGBITS_DISABLE_EXTENSIONS", "search")
    server = app.fastapi(db=db_conn)
    endpoints = set(api_endpoints(server.routes))
    with TestClient(server) as client:
        features = client.get("/api/config").json()["features"]
        if mode in {"disabled", "environment-disabled"}:
            assert "search" not in features
            assert ("/api/search", "GET") not in endpoints
        else:
            assert features["search"]["enabled"] is True
            assert features["search"]["result_limit"] == (2 if mode == "configured" else 5)
            assert ("/api/search", "GET") in endpoints
