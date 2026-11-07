"""``ragbits-ui build``'s source resolution — which host app gets built, and where.

The composition and the Vite build need npm and a real image, so they are checked by building one
(`launcher/ragbits/assets/agent-image/Dockerfile`, judged by `ragbits-conform`) rather than here. What is worth pinning
here is the choice *before* npm runs, because it is the part with a decision in it: the app is the
one the installed channel declares (ADR 0034), an agent image builds a writable copy of the
workspace its distribution carries, a developer builds the checkout they are editing — and neither
should ever silently get the other.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest
from rb2 import ui_build
from rb2.web import host_app


def _workspace(root: Path, *, installed: bool = False) -> Path:
    """A directory shaped enough like the app workspace for the resolver to recognize it."""
    app = root / "apps" / "chat"
    app.mkdir(parents=True)
    (app / "package.json").write_text("{}")
    (root / "package-lock.json").write_text("{}")
    if installed:
        (root / "node_modules").mkdir()
    return app


def _args(**overrides) -> argparse.Namespace:
    return argparse.Namespace(**{"app_dir": None, "channel": None, "work_dir": None, "npm": "npm", **overrides})


def test_a_distribution_carrying_no_app_source_declares_the_checkout(monkeypatch, tmp_path):
    monkeypatch.setattr(host_app, "SHIPPED_APP", tmp_path / "absent")
    monkeypatch.delenv("RAGBITS_UI_APP", raising=False)
    checkout = _workspace(tmp_path / "channels" / "web")
    (checkout / "src").mkdir()
    monkeypatch.chdir(checkout / "src")
    assert host_app.host_app_dir() == checkout


def test_the_shipped_app_wins_over_a_surrounding_checkout_and_is_staged(monkeypatch, tmp_path):
    """An image has no checkout, so this only decides the odd case of both — and there the wheel's
    own app is the one its extensions were resolved against."""
    _workspace(tmp_path / "shipped")
    monkeypatch.setattr(host_app, "SHIPPED_APP", tmp_path / "shipped")
    monkeypatch.delenv("RAGBITS_UI_APP", raising=False)
    _workspace(tmp_path / "channels" / "web")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ui_build, "declared_host_apps", lambda: {"web": host_app.host_app_dir()})
    # `npm` is deliberately a command that cannot exist: node_modules is pre-created, so a resolver
    # that tried to install anyway would fail this test rather than quietly work.
    work = tmp_path / "work"
    work.mkdir()
    (work / "node_modules").mkdir()
    app_dir, staged = ui_build.resolve_app_dir(_args(work_dir=work, npm="npm-does-not-exist"))
    assert app_dir == work / "apps" / "chat"
    assert (app_dir / "package.json").is_file(), "the shipped source was copied, not just pointed at"
    assert staged is None, "a work directory the caller named is theirs to keep"


def test_an_installed_checkout_is_built_in_place(monkeypatch, tmp_path):
    checkout = _workspace(tmp_path / "channels" / "web", installed=True)
    monkeypatch.setattr(ui_build, "declared_host_apps", lambda: {"web": checkout})
    assert ui_build.resolve_app_dir(_args()) == (checkout, None)


def test_an_explicit_app_dir_outranks_the_channel(monkeypatch, tmp_path):
    monkeypatch.setattr(ui_build, "declared_host_apps", lambda: {"web": _workspace(tmp_path / "declared")})
    chosen = _workspace(tmp_path / "mine", installed=True)
    assert ui_build.resolve_app_dir(_args(app_dir=chosen)) == (chosen, None)


def test_two_declaring_channels_need_a_pick(monkeypatch, tmp_path):
    apps = {name: _workspace(tmp_path / name, installed=True) for name in ("web", "kiosk")}
    monkeypatch.setattr(ui_build, "declared_host_apps", lambda: apps)
    with pytest.raises(SystemExit) as failure:
        ui_build.resolve_app_dir(_args())
    assert "--channel" in str(failure.value)
    assert ui_build.resolve_app_dir(_args(channel="kiosk")) == (apps["kiosk"], None)


def test_with_no_app_anywhere_it_says_so_instead_of_guessing(monkeypatch):
    monkeypatch.setattr(ui_build, "declared_host_apps", dict)
    with pytest.raises(SystemExit) as failure:
        ui_build.resolve_app_dir(_args())
    assert "--app-dir" in str(failure.value)


def _extension_ui(root: Path, ext_id: str) -> Path:
    ui_dir = root / "extensions" / ext_id / "ui"
    ui_dir.mkdir(parents=True)
    (ui_dir / "package.json").write_text(f'{{"name": "@ragbits-ext/{ext_id}"}}')
    return ui_dir


def test_a_package_the_host_app_depends_on_is_imported_by_name(tmp_path):
    app = _workspace(tmp_path / "ui", installed=True)
    (app / "package.json").write_text('{"dependencies": {"@ragbits-ext/pets": "file:pets.tgz"}}')
    (tmp_path / "ui" / "node_modules" / "@ragbits-ext" / "pets").mkdir(parents=True)
    ui_build.write_composition(app, {"pets": _extension_ui(tmp_path, "pets")})
    assert "import pets from '@ragbits-ext/pets'" in (app / "src" / "plugins.gen.ts").read_text()
    assert "@source '../../../node_modules/@ragbits-ext/pets/dist';" in (app / "src" / "plugins.gen.css").read_text()
    spec = json.loads((app / "ragbits-ui.plugins.json").read_text())
    assert spec["plugins"] == [{"id": "pets", "package": "@ragbits-ext/pets"}]


def test_a_package_the_host_app_does_not_depend_on_is_imported_by_source_path(tmp_path):
    app = _workspace(tmp_path / "ui")
    ui_build.write_composition(app, {"files": _extension_ui(tmp_path, "files")})
    generated = (app / "src" / "plugins.gen.ts").read_text()
    assert "import files from '../../../../extensions/files/ui/src/index'" in generated
    assert "@source '../../../../extensions/files/ui/src';" in (app / "src" / "plugins.gen.css").read_text()
    spec = json.loads((app / "ragbits-ui.plugins.json").read_text())
    assert spec["plugins"] == [{"id": "files", "path": "../../../extensions/files/ui"}]
