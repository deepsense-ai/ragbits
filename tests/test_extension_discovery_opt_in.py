"""``rb2.create_app(discover_extensions=False)``: only app-declared extensions are built."""

from __future__ import annotations

import pytest
import rb2
from rb2.ext import Extension
from rb2.ext.theme import Palette, Theme
from rb2.serve import configuration
from rb2.web import WebChannel


def _refuse_discovery() -> dict[str, Extension]:
    raise AssertionError("an undeclared extension factory must not be loaded")


@pytest.fixture
def no_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RAGBITS_DISABLE_EXTENSIONS", raising=False)
    monkeypatch.setattr(configuration, "discover_extensions", _refuse_discovery)


def _theme() -> Extension:
    return Extension("acme", theme=Theme(label="Acme", light=Palette(accent="#e4002b")))


def _enabled(plan) -> set[str]:
    return {feature.id for feature in plan.features if feature.enabled}


def test_only_declared_extensions_channels_and_themes_are_built(no_discovery) -> None:
    app = (
        rb2.create_app(discover_extensions=False)
        .use(Extension(id="settings"))
        .add_channel(WebChannel())
        .add_theme(_theme())
    )
    plan = app.inspect_features()
    assert _enabled(plan) == {"settings", "web", "acme"}

    host = app.fastapi()
    assert _enabled(host.state.feature_plan) == _enabled(plan)


def test_undeclared_installed_extension_is_explained(no_discovery) -> None:
    plan = rb2.create_app(discover_extensions=False).inspect_features()
    undeclared = [feature for feature in plan.features if feature.installed]
    assert undeclared, "the workspace installs at least one extension"
    for feature in undeclared:
        assert not feature.enabled
        assert "discovery off: not declared" in feature.sources


def test_disable_and_environment_remove_declared_ids(no_discovery, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAGBITS_DISABLE_EXTENSIONS", "memory")
    app = rb2.create_app(discover_extensions=False).configure(
        [Extension(id="settings"), Extension(id="memory"), rb2.disabled("feedback"), Extension(id="feedback")]
    )
    plan = app.inspect_features()
    assert _enabled(plan) == {"settings"}
    assert "RAGBITS_DISABLE_EXTENSIONS" in plan.explain("memory").sources
    assert "app.disable" in plan.explain("feedback").sources
    assert _enabled(app.fastapi().state.feature_plan) == {"settings"}


def test_exact_extensions_override_still_wins(no_discovery) -> None:
    app = rb2.create_app(discover_extensions=False).use(Extension(id="settings"))
    host = app.fastapi(extensions={"memory": Extension(id="memory")})
    decision = host.state.feature_plan.explain("memory")
    assert decision.enabled
    assert "build extensions: included" in decision.sources
    assert not host.state.feature_plan.explain("settings").enabled


def test_default_still_discovers(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[bool] = []

    def discovered() -> dict[str, Extension]:
        calls.append(True)
        return {"settings": Extension(id="settings")}

    monkeypatch.delenv("RAGBITS_DISABLE_EXTENSIONS", raising=False)
    monkeypatch.setattr(configuration, "discover_extensions", discovered)
    plan = rb2.create_app().inspect_features()
    assert calls and plan.explain("settings").enabled


def test_discover_extensions_must_be_a_boolean() -> None:
    with pytest.raises(TypeError, match="discover_extensions"):
        rb2.create_app(discover_extensions="no")  # type: ignore[arg-type]
