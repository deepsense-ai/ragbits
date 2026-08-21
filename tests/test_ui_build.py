"""``ragbits-ui build``'s source resolution — which chat app gets built, and where.

The composition and the Vite build need npm and a real image, so they are checked by building one
(`infra/docker/agent/Dockerfile`, judged by `ragbits-conform`) rather than here. What is worth pinning
here is the choice *before* npm runs, because it is the part with a decision in it: an agent image
builds the app its distribution carries, a developer builds the checkout they are editing, and
neither should ever silently get the other.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest
from rb2 import ui_build


def _app(root: Path) -> Path:
    """A directory shaped enough like the app for the resolver to recognize it."""
    app = root / "apps" / "chat"
    app.mkdir(parents=True)
    (app / "package.json").write_text("{}")
    return app


def _args(**overrides) -> argparse.Namespace:
    return argparse.Namespace(**{"app_dir": None, "work_dir": None, "npm": "npm", **overrides})


def test_a_distribution_carrying_no_app_source_reports_none(monkeypatch, tmp_path):
    monkeypatch.setattr(ui_build, "SHIPPED_UI", tmp_path / "absent")
    assert ui_build.shipped_app_source() is None


def test_the_shipped_app_is_staged_and_wins_over_a_surrounding_checkout(monkeypatch, tmp_path):
    """An image has no checkout, so this only decides the odd case of both — and there the wheel's
    own app is the one its extensions were resolved against."""
    _app(tmp_path / "shipped")
    monkeypatch.setattr(ui_build, "SHIPPED_UI", tmp_path / "shipped")
    monkeypatch.setattr(ui_build, "checkout_app_dir", lambda: _app(tmp_path / "checkout"))
    # `npm` is deliberately a command that cannot exist: node_modules is pre-created, so a resolver
    # that tried to install anyway would fail this test rather than quietly work.
    work = tmp_path / "work"
    work.mkdir()
    (work / "node_modules").mkdir()
    app_dir, staged = ui_build.resolve_app_dir(_args(work_dir=work, npm="npm-does-not-exist"))
    assert app_dir == work / "apps" / "chat"
    assert (app_dir / "package.json").is_file(), "the shipped source was copied, not just pointed at"
    assert staged is None, "a work directory the caller named is theirs to keep"


def test_a_checkout_is_built_in_place_when_the_distribution_ships_nothing(monkeypatch, tmp_path):
    monkeypatch.setattr(ui_build, "SHIPPED_UI", tmp_path / "absent")
    checkout = _app(tmp_path / "checkout")
    monkeypatch.setattr(ui_build, "checkout_app_dir", lambda: checkout)
    assert ui_build.resolve_app_dir(_args()) == (checkout, None)


def test_an_explicit_app_dir_outranks_both(monkeypatch, tmp_path):
    _app(tmp_path / "shipped")
    monkeypatch.setattr(ui_build, "SHIPPED_UI", tmp_path / "shipped")
    monkeypatch.setattr(ui_build, "checkout_app_dir", lambda: _app(tmp_path / "checkout"))
    chosen = tmp_path / "mine"
    assert ui_build.resolve_app_dir(_args(app_dir=chosen)) == (chosen, None)


def test_with_no_app_anywhere_it_says_so_instead_of_guessing(monkeypatch, tmp_path):
    monkeypatch.setattr(ui_build, "SHIPPED_UI", tmp_path / "absent")
    monkeypatch.setattr(ui_build, "checkout_app_dir", lambda: None)
    with pytest.raises(SystemExit) as failure:
        ui_build.resolve_app_dir(_args())
    assert "--app-dir" in str(failure.value)
