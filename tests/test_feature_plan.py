from __future__ import annotations

import json
from pathlib import Path

import pytest
import rb2
from rb2.core.extension import Extension, Server
from rb2.web import WebChannel
from rb2.web.surface import WebSurface


def test_plan_explains_overrides_and_each_disable_source(monkeypatch) -> None:
    app = rb2.create_app()
    app.use(Extension(id="settings"))
    app.disable("memory")
    monkeypatch.setenv("RAGBITS_DISABLE_EXTENSIONS", "feedback")
    plan = app.inspect_features()
    settings = plan.explain("settings")
    assert settings.installed and settings.overridden and settings.enabled and settings.configured
    assert "app.use" in settings.sources
    assert plan.explain("memory").enabled is False
    assert "app.disable" in plan.explain("memory").sources
    assert plan.explain("feedback").enabled is False
    assert "RAGBITS_DISABLE_EXTENSIONS" in plan.explain("feedback").sources
    assert all(feature.bundled is None for feature in plan.features)


def test_bundle_does_not_enable_features(tmp_path: Path) -> None:
    app = rb2.create_app()
    app.disable("memory")
    plan = app.inspect_features()
    plugins = [feature.id for feature in plan.features if feature.ui_required] + ["memory", "future_feature"]
    manifest = tmp_path / "ragbits-ui.json"
    manifest.write_text(json.dumps({"plugins": plugins}))
    verified = plan.validate_frontend(manifest)
    assert verified.explain("memory").bundled is True
    assert verified.explain("memory").enabled is False
    assert verified.explain("future_feature").bundled is True
    assert verified.explain("future_feature").installed is False
    assert verified.explain("future_feature").enabled is False
    assert plan.explain("memory").bundled is None


@pytest.mark.parametrize(
    "payload", [None, {}, {"plugins": "example"}, {"plugins": ["example", "example"]}, {"plugins": []}]
)
def test_invalid_or_missing_frontend_fails_before_database_start(tmp_path: Path, payload) -> None:
    app = rb2.create_app().add_channel(WebChannel().set_frontend(tmp_path))
    (tmp_path / "index.html").write_text("<html></html>")
    if payload is not None:
        (tmp_path / "ragbits-ui.json").write_text(json.dumps(payload))
    feature = Extension(id="example", surfaces={"web": WebSurface(tmp_path)})
    opened = []

    def factory():
        opened.append(True)
        raise AssertionError("database must not open")

    with pytest.raises(ValueError, match="manifest"):
        app.fastapi(extensions={"example": feature}, db_factory=factory)
    assert not opened


def test_host_plan_records_exact_extension_set() -> None:
    app = rb2.create_app()
    app.disable("settings")
    host = app.fastapi(extensions={"settings": Extension(id="settings")})
    decision = host.state.feature_plan.explain("settings")
    assert decision.enabled
    assert "build extensions: included" in decision.sources
    assert "app.disable" not in decision.sources


def test_incompatible_configuration_fails_during_inspection() -> None:
    def configure(app):
        raise ValueError("incompatible options")

    app = rb2.create_app().use(Extension(id="example", server=Server(configure=configure)))
    with pytest.raises(ValueError, match="incompatible"):
        app.inspect_features()


def test_runtime_modules_require_compatible_host_and_complete_assets(tmp_path: Path) -> None:
    from rb2.web.surface import verify_ui_manifest

    root = tmp_path / "dist/runtime"
    root.mkdir(parents=True)
    extensions = {"probe": Extension(id="probe", surfaces={"web": WebSurface(tmp_path)})}
    manifest = tmp_path / "ragbits-ui.json"
    manifest.write_text('{"plugins":[],"runtimeApi":1}')
    (root / "manifest.json").write_text('{"apiVersion":2}')
    with pytest.raises(ValueError, match="unsupported plugin API"):
        verify_ui_manifest(tmp_path, extensions)
    (root / "manifest.json").write_text('{"apiVersion":1}')
    with pytest.raises(ValueError, match="index.js"):
        verify_ui_manifest(tmp_path, extensions)
    (root / "index.js").write_text("export default {name:'probe'}")
    verify_ui_manifest(tmp_path, extensions)
    manifest.write_text('{"plugins":[]}')
    with pytest.raises(ValueError, match="does not bundle"):
        verify_ui_manifest(tmp_path, extensions)


def test_inspection_only_reads_runtime_assets_for_missing_ui_on_compatible_hosts(tmp_path: Path) -> None:
    app = rb2.create_app().use(Extension(id="probe", surfaces={"web": WebSurface(tmp_path)}))
    plugins = [f.id for f in app.inspect_features().features if f.ui_required and f.id != "probe"]
    manifest = tmp_path / "ragbits-ui.json"
    root = tmp_path / "dist/runtime"
    root.mkdir(parents=True)
    (root / "manifest.json").write_text('{"apiVersion":1}')

    manifest.write_text(json.dumps({"plugins": plugins}))
    with pytest.raises(ValueError, match="does not bundle.*probe"):
        app.inspect_features(manifest)
    manifest.write_text(json.dumps({"plugins": [*plugins, "probe"], "runtimeApi": 1}))
    assert app.inspect_features(manifest).explain("probe").bundled is True

    manifest.write_text(json.dumps({"plugins": plugins, "runtimeApi": 1}))
    with pytest.raises(ValueError, match="index.js"):
        app.inspect_features(manifest)
    (root / "index.js").write_text("export default {name:'probe'}")
    assert app.inspect_features(manifest).explain("probe").bundled is False
