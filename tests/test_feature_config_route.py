"""The launcher's read of the feature config (ADR 0173): ``GET /api/console/feature-config`` is
core's, served whatever channels the application added, with the feature flags applied, and only to
a launcher call carrying ``features-read``."""

from __future__ import annotations

from pathlib import Path

import pytest
import rb2
from fastapi.testclient import TestClient
from rb2.core.extension import Extension
from rb2.core.registration import clear_registry
from rb2.db import Database
from rb2.web import WebChannel

FEATURE_CONFIG = "/api/console/feature-config"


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


def probe_extension() -> Extension:
    return Extension(id="probe", config=lambda: {"mode": "full"})


def serve(tmp_path: Path, *, channels: dict[str, Extension], default: bool = True) -> TestClient:
    probe = probe_extension()
    app = rb2.create_app().configure([rb2.behind_feature_flag(probe, default=default)])
    server = app.fastapi(
        db_factory=lambda: Database.open(tmp_path / "features.redb"),
        extensions={"probe": probe, **channels},
    )
    return TestClient(server)


def test_an_app_with_no_channel_serves_its_feature_config(tmp_path: Path, launcher) -> None:
    with serve(tmp_path, channels={}) as client:
        assert client.get("/api/config").status_code == 404
        answer = client.get(FEATURE_CONFIG, headers=launcher.headers("features-read"))
        assert answer.status_code == 200
        assert answer.json()["features"]["probe"] == {"mode": "full"}


def test_the_feature_config_has_the_flags_applied(tmp_path: Path, launcher) -> None:
    with serve(tmp_path, channels={}, default=False) as client:
        read = launcher.headers("features-read")
        assert client.get(FEATURE_CONFIG, headers=read).json()["features"]["probe"] == {"enabled": False}

        client.put("/api/console/features/probe", json={"enabled": True}, headers=launcher.headers("features-manage"))
        assert client.get(FEATURE_CONFIG, headers=read).json()["features"]["probe"] == {"mode": "full"}


def test_only_a_launcher_call_for_features_read_is_served(tmp_path: Path, launcher) -> None:
    with serve(tmp_path, channels={}) as client:
        assert client.get(FEATURE_CONFIG).status_code == 401
        for scope in ("admin", "features-manage", "analytics"):
            assert client.get(FEATURE_CONFIG, headers=launcher.headers(scope)).status_code == 401


def test_the_web_channel_serves_the_same_features(tmp_path: Path, launcher) -> None:
    with serve(tmp_path, channels={"web": WebChannel().extension()}, default=False) as client:
        read = launcher.headers("features-read")
        served = client.get(FEATURE_CONFIG, headers=read).json()["features"]
        assert client.get("/api/config").json()["features"] == served

        client.put("/api/console/features/probe", json={"enabled": True}, headers=launcher.headers("features-manage"))
        published = client.get("/api/config").json()["features"]
        assert published == client.get(FEATURE_CONFIG, headers=read).json()["features"]
        assert published["probe"] == {"mode": "full"}


def test_public_client_configuration_is_channel_independent(tmp_path: Path) -> None:
    with serve(tmp_path, channels={}) as client:
        answer = client.get("/api/client-config")
        assert answer.status_code == 200
        assert set(answer.json()) == {"authentication", "features"}
        assert answer.json()["features"]["probe"] == {"mode": "full"}
        assert client.get(FEATURE_CONFIG).status_code == 401


def test_public_and_web_config_share_live_values(tmp_path: Path, launcher) -> None:
    with serve(tmp_path, channels={"web": WebChannel().extension()}, default=False) as client:
        for enabled in (False, True):
            client.put(
                "/api/console/features/probe", json={"enabled": enabled}, headers=launcher.headers("features-manage")
            )
            common = client.get("/api/client-config").json()
            web = client.get("/api/config").json()
            assert all(web[key] == value for key, value in common.items())
            assert "ui" in web and "ui" not in common
