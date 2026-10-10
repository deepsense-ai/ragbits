from __future__ import annotations

import pytest
import rb2
from rb2.core.extension import Extension


@pytest.fixture(autouse=True)
def no_env_disables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RAGBITS_DISABLE_EXTENSIONS", raising=False)


def test_configure_uses_extensions_and_disables_entries() -> None:
    app = rb2.create_app().configure([Extension(id="settings"), rb2.disabled("memory")])
    plan = app.inspect_features()
    assert "app.use" in plan.explain("settings").sources
    assert plan.explain("memory").enabled is False


@pytest.mark.parametrize(
    ("debug", "chosen", "skipped"), [(False, "settings", "feedback"), (True, "feedback", "settings")]
)
def test_in_debug_picks_one_side(debug: bool, chosen: str, skipped: str) -> None:
    app = rb2.create_app().configure(
        [rb2.in_debug(Extension(id="settings"), debug=Extension(id="feedback"))], debug=debug
    )
    plan = app.inspect_features()
    assert "app.use" in plan.explain(chosen).sources
    assert "app.use" not in plan.explain(skipped).sources


def test_in_debug_can_disable_an_extension_only_in_debug() -> None:
    entries = [rb2.in_debug(Extension(id="memory"), debug=rb2.disabled("memory"))]
    assert rb2.create_app().configure(entries).inspect_features().explain("memory").enabled
    assert not rb2.create_app().configure(entries, debug=True).inspect_features().explain("memory").enabled
