"""An application that withholds conversation content from the console (ADR 0231):
``RagbitsApp.withhold_conversations()`` leaves every content route the launcher reads unmounted, and
the launcher-only feature config says so."""

from __future__ import annotations

from pathlib import Path

import pytest
import rb2
from fastapi.testclient import TestClient
from rb2.core.registration import clear_registry
from rb2.db import Database

FEATURE_CONFIG = "/api/console/feature-config"

#: Every route that serves the launcher conversation content, with the scope that opens it.
CONTENT_ROUTES = [
    ("/api/host/conversations", "host-conversations"),
    ("/api/host/conversations/acme.example/c1", "host-conversations"),
    ("/api/host/conversations/acme.example/c1/blobs/" + "a" * 64, "host-conversations"),
    ("/api/host/inspect/tables/conversations", "host-inspect"),
    ("/api/console/channels/slack/locations/C1/conversations", "channels-conversations"),
]


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_registry()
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
    # The console reads are served where the host is the record authority.
    monkeypatch.setenv("RAGBITS_STORAGE_AUTHORITY", "host")


def serve(tmp_path: Path, *, withhold: bool) -> TestClient:
    app = rb2.create_app()
    if withhold:
        assert app.withhold_conversations() is app
    server = app.fastapi(db_factory=lambda: Database.open(tmp_path / "host.redb"), extensions={})
    return TestClient(server)


def test_withholding_is_off_until_the_application_asks() -> None:
    app = rb2.create_app()
    assert not app.conversations_withheld()
    app.withhold_conversations()
    assert app.conversations_withheld()


@pytest.mark.parametrize(("path", "scope"), CONTENT_ROUTES)
def test_a_withholding_host_does_not_serve_content_to_the_launcher(tmp_path, launcher, path, scope) -> None:
    with serve(tmp_path, withhold=True) as client:
        assert client.get(path, headers=launcher.headers(scope)).status_code == 404


@pytest.mark.parametrize(("path", "scope"), CONTENT_ROUTES)
def test_a_host_that_does_not_withhold_still_mounts_the_content_routes(tmp_path, launcher, path, scope) -> None:
    with serve(tmp_path, withhold=False) as client:
        # Mounted: a call without the launcher's token is refused rather than not found.
        assert client.get(path).status_code == 401


def test_a_withholding_host_still_serves_analytics_and_reports(tmp_path, launcher) -> None:
    with serve(tmp_path, withhold=True) as client:
        for path, scope in (
            ("/api/host/capabilities", "host-analytics"),
            ("/api/host/analytics/facts", "host-analytics"),
            ("/api/host/reports", "host-reports"),
        ):
            assert client.get(path, headers=launcher.headers(scope)).status_code == 200, path


@pytest.mark.parametrize(("withhold", "published"), [(True, "withheld"), (False, "served")])
def test_the_feature_config_says_whether_conversations_are_withheld(tmp_path, launcher, withhold, published) -> None:
    with serve(tmp_path, withhold=withhold) as client:
        document = client.get(FEATURE_CONFIG, headers=launcher.headers("features-read")).json()
        assert document["console"] == {"conversations": published}
