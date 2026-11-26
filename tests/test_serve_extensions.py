"""The serve-extension seam (``rb2.core.extension``): discovery, wiring, identity, and the
deploy-time UI manifest check.

An extension is a feature distribution's declared contribution to the server — routers, SQL,
config announcements, lifespan, turn hooks, and (as source) its frontend plugin. These tests drive
``build_fastapi_app(extensions=...)`` with explicit instances (the same object entry-point
discovery would produce) and pin what each declarative part does; ``discover_extensions`` itself
is exercised against installed metadata.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient
from rb2.core.extension import (
    Extension,
    Server,
    discover_extensions,
    normalize_extensions,
)
from rb2.serve.app import build_fastapi_app
from rb2.web import WebChannel
from rb2.web.surface import UI_MANIFEST_NAME, WebSurface, web_plugin_ids


def test_extension_contributions_are_grouped_and_flat_access_is_read_only():
    @asynccontextmanager
    async def lifespan(ctx):
        yield ctx.db

    extension = Extension("demo", server=Server(lifespan=lifespan))
    assert extension.lifespan is lifespan
    with pytest.raises(AttributeError):
        extension.lifespan = lifespan
    with pytest.raises(TypeError, match="lifespan"):
        Extension("demo", lifespan=lifespan)


@pytest.fixture
def app_db(db_conn) -> dict:
    """The shared embedded database, as the ``build_fastapi_app(db=...)`` kwarg. The lifespan's
    ``apply_schemas`` is idempotent, so re-running it against the session db is free — extension
    wiring tests stay focused on wiring while running the real boot path."""
    return {"db": db_conn}


def _router() -> APIRouter:
    router = APIRouter()

    @router.get("/api/ext-ping")
    async def ping() -> dict:
        return {"pong": True}

    return router


def test_extension_router_config_and_ui_plugins_are_wired(tmp_path: Path, app_db):
    events: list[str] = []

    @asynccontextmanager
    async def lifespan(ctx):
        events.append("enter")
        yield
        events.append("exit")

    ext = Extension(
        id="demo",
        surfaces={"web": WebSurface(ui_dir=tmp_path / "ui")},
        server=Server(routers=[_router()], config=lambda: {"knob": 7}, lifespan=lifespan),
    )
    app = build_fastapi_app(adapters={}, extensions={"web": WebChannel().extension(), "demo": ext}, **app_db)
    with TestClient(app) as client:
        assert events == ["enter"]
        assert client.get("/api/ext-ping").json() == {"pong": True}
        config = client.get("/api/config").json()
        assert config["features"] == {"demo": {"knob": 7}, "web": {}}  # the web channel is an extension too
        # ui.plugins is derived: exactly the ids of enabled extensions that ship UI.
        assert config["ui"]["plugins"] == ["demo"]
    assert events == ["enter", "exit"]


def test_no_extensions_still_serves_empty_features(app_db):
    app = build_fastapi_app(adapters={}, extensions={"web": WebChannel().extension()}, **app_db)
    with TestClient(app) as client:
        config = client.get("/api/config").json()
        assert config["features"] == {"web": {}}  # only the channel itself
        assert config["ui"]["plugins"] == []


def test_extension_config_is_snapshotted_at_build(app_db):
    calls: list[int] = []

    def config() -> dict:
        calls.append(1)
        return {"n": len(calls)}

    app = build_fastapi_app(
        adapters={},
        extensions={"web": WebChannel().extension(), "demo": Extension(id="demo", server=Server(config=config))},
        **app_db,
    )
    with TestClient(app) as client:
        assert client.get("/api/config").json()["features"]["demo"] == {"n": 1}
        assert client.get("/api/config").json()["features"]["demo"] == {"n": 1}
    assert calls == [1]


def _dist(tmp_path: Path, manifest: dict | None) -> Path:
    dist = tmp_path / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html>")
    if manifest is not None:
        (dist / UI_MANIFEST_NAME).write_text(json.dumps(manifest))
    return dist


def test_ui_manifest_missing_extension_ui_fails_boot(tmp_path: Path):
    dist = _dist(tmp_path, {"plugins": ["other"]})
    ext = Extension(id="demo", surfaces={"web": WebSurface(ui_dir=tmp_path / "ui")})
    with pytest.raises(ValueError, match="does not bundle the UI of enabled extension"):
        build_fastapi_app(adapters={}, extensions={"web": WebChannel(frontend_dir=dist).extension(), "demo": ext})


def test_ui_manifest_superset_and_legacy_dist_boot(tmp_path: Path, caplog):
    ext = Extension(id="demo", surfaces={"web": WebSurface(ui_dir=tmp_path / "ui")})
    # A dist bundling MORE than this server enables is fine — ui.plugins just won't name it.
    dist = _dist(tmp_path, {"plugins": ["demo", "extra"]})
    build_fastapi_app(adapters={}, extensions={"web": WebChannel(frontend_dir=dist).extension(), "demo": ext})
    # A legacy dist (no manifest) warns instead of failing: it predates ragbits-ui build.
    legacy = _dist(tmp_path / "legacy", None)
    with caplog.at_level("WARNING", logger="serve"):
        build_fastapi_app(adapters={}, extensions={"web": WebChannel(frontend_dir=legacy).extension(), "demo": ext})
    assert any(UI_MANIFEST_NAME in message for message in caplog.messages)


def test_web_plugin_ids_lists_only_ui_shipping_extensions(tmp_path: Path):
    exts = normalize_extensions(
        {
            "a": Extension(id="a"),
            "b": Extension(id="b", surfaces={"web": WebSurface(ui_dir=tmp_path)}),
        }
    )
    assert web_plugin_ids(exts) == ["b"]


def test_extension_maps_are_validated_and_sorted():
    normalized = normalize_extensions(
        {
            "zeta": Extension(id="zeta"),
            "alpha": Extension(id="alpha"),
        }
    )
    assert list(normalized) == ["alpha", "zeta"]

    with pytest.raises(ValueError, match="does not match Extension.id"):
        normalize_extensions({"alias": Extension(id="actual")})
    for bad_id in ("", "Demo", "demo-plugin", "demo.plugin", " demo", "0demo"):
        with pytest.raises(ValueError, match=r"is not \[a-z\]\[a-z0-9_\]\*"):
            normalize_extensions({bad_id: Extension(id=bad_id)})
    with pytest.raises(ValueError, match=r"is not \[a-z\]\[a-z0-9_\]\*"):
        normalize_extensions({123: Extension(id=123)})  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="not Extension"):
        normalize_extensions({"wrong": object()})  # type: ignore[arg-type]


def test_fastapi_builder_rejects_extension_aliases():
    with pytest.raises(ValueError, match="does not match Extension.id"):
        build_fastapi_app(adapters={}, extensions={"web": WebChannel().extension(), "alias": Extension(id="actual")})


def test_entry_point_name_must_match_extension_id(monkeypatch):
    class MismatchedEntryPoint:
        name = "alias"

        @staticmethod
        def load():
            return lambda: Extension(id="actual")

    monkeypatch.setattr(
        "rb2.core.extension.importlib.metadata.entry_points",
        lambda *, group: [MismatchedEntryPoint()],
    )
    with pytest.raises(ValueError, match="entry-point name and extension id must match"):
        discover_extensions()


def test_discovery_skips_a_stale_entry_point_whose_module_was_removed(monkeypatch, caplog):
    class StaleEntryPoint:
        name = "removed"
        module = "ragbits_removed"

        @staticmethod
        def load():
            raise ModuleNotFoundError("No module named 'ragbits_removed'", name="ragbits_removed")

    monkeypatch.setattr(
        "rb2.core.extension.importlib.metadata.entry_points",
        lambda *, group: [StaleEntryPoint()],
    )
    with caplog.at_level("WARNING", logger="serve"):
        assert discover_extensions() == {}
    assert any("removed" in message for message in caplog.messages)


def test_discovery_does_not_hide_a_missing_dependency_of_an_installed_extension(monkeypatch):
    class BrokenEntryPoint:
        name = "broken"
        module = "ragbits_broken"

        @staticmethod
        def load():
            raise ModuleNotFoundError("No module named 'dependency'", name="dependency")

    monkeypatch.setattr(
        "rb2.core.extension.importlib.metadata.entry_points",
        lambda *, group: [BrokenEntryPoint()],
    )
    with pytest.raises(ModuleNotFoundError, match="dependency"):
        discover_extensions()


def test_ragbits_app_use_disable_and_configure(monkeypatch, app_db):
    import rb2

    configured: list[object] = []
    ext = Extension(id="demo", server=Server(config=lambda: {"on": True}, configure=configured.append))
    app = rb2.create_app().use(ext).add_channel(WebChannel())  # /api/config is the web channel's
    fastapi_app = app.fastapi(adapters={}, **app_db)
    with TestClient(fastapi_app) as client:
        # discovery brings every installed extension (e.g. otel); use() adds ours alongside
        assert client.get("/api/config").json()["features"]["demo"] == {"on": True}
    assert configured == [app]

    # disable() and the launcher's env knob both drop it again
    assert "demo" not in rb2.create_app().use(ext).disable("demo")._resolve_extensions()
    monkeypatch.setenv("RAGBITS_DISABLE_EXTENSIONS", " demo ,other")
    assert "demo" not in rb2.create_app().use(ext)._resolve_extensions()


def test_use_rejects_non_extension():
    import rb2

    with pytest.raises(TypeError, match="use\\(\\) takes a serve Extension"):
        rb2.create_app().use(object())  # type: ignore[arg-type]


def test_discover_extensions_returns_installed_set():
    found = discover_extensions()
    assert "otel" in found, "the installed rb2-otel distribution must be discovered"
    # Installed-is-on holds for annotations too (ADR 0010): it is discovered like any other and
    # stays inert until a dimension is registered, in code or from the launcher's record.
    assert "annotations" in found, "the installed rb2-analytics distribution must be discovered"
    for ext_id, ext in found.items():
        assert isinstance(ext, Extension) and ext.id == ext_id
