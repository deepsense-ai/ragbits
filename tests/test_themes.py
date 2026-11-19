"""Themes (ADR 0272): a theme is an extension with a ``theme`` part, discovered under
``rb2.themes``, worn by the chat through a generated stylesheet and by the admin console through
the tokens ``/api/console/feature-config`` carries."""

from __future__ import annotations

from pathlib import Path

import pytest
import rb2
from fastapi.testclient import TestClient
from rb2.core.registration import clear_registry
from rb2.core.theme import (
    THEME_GROUP,
    chat_stylesheet,
    console_theme_payload,
    installed_theme_ids,
    split_theme_name,
)
from rb2.db import Database
from rb2.ext import Extension
from rb2.ext.testing import conformance
from rb2.ext.theme import Palette, Theme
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


def acme(*, dark: bool = True, **theme: object) -> Extension:
    return Extension(
        "acme",
        theme=Theme(
            label="Acme",
            light=Palette(accent="#e4002b", page="#fffaf9"),
            dark=Palette(accent="#ff5a6e") if dark else None,
            **theme,  # type: ignore[arg-type]
        ),
    )


def serve(tmp_path: Path, app: rb2.RagbitsApp) -> TestClient:
    extensions = {
        **app.themes(),
        **{cid: ch if isinstance(ch, Extension) else ch.extension() for cid, ch in app.channels().items()},
    }
    return TestClient(app.fastapi(db_factory=lambda: Database.open(tmp_path / "themes.redb"), extensions=extensions))


# --- the contract: values are checked where the theme is built ----------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "url(https://evil.example/x.png)",
        "#fff; background: red",
        "#fff}body{display:none",
        "expression(alert(1))",
        "#12",
    ],
)
def test_a_palette_refuses_anything_but_a_colour(value: str) -> None:
    with pytest.raises(ValueError, match="not a CSS colour"):
        Palette(accent=value)


@pytest.mark.parametrize("value", ["#1b54ff", "#1b54ff80", "rgb(27 84 255 / 50%)", "oklch(0.6 0.15 250)", "white"])
def test_a_palette_takes_a_hex_a_colour_function_or_a_keyword(value: str) -> None:
    assert Palette(accent=value).accent == value


def test_a_theme_checks_its_base_its_face_and_its_radius() -> None:
    light = Palette(accent="#000")
    with pytest.raises(ValueError, match="extends"):
        Theme(light=light, extends="solarized")
    with pytest.raises(ValueError, match="font-family"):
        Theme(light=light, font_sans="Inter; } body { display: none")
    with pytest.raises(ValueError, match="length"):
        Theme(light=light, radius="calc(1px)")
    assert Theme(light=light, font_sans="'Inter', system-ui, sans-serif", radius="0.5rem").radius == "0.5rem"


def test_a_theme_answers_to_the_names_its_halves_allow() -> None:
    assert acme().theme.names("acme") == ["acme", "acme-dark", "acme-system"]
    assert acme(dark=False).theme.names("acme") == ["acme"]
    assert split_theme_name("acme-system") == ("acme", "system")
    assert split_theme_name("acme") == ("acme", "light")


# --- the chat's stylesheet ------------------------------------------------------------------------


def test_the_chat_stylesheet_keys_every_rule_on_the_theme_and_keeps_its_halves_apart(tmp_path: Path) -> None:
    extra = tmp_path / "acme.css"
    extra.write_text("[data-ragbits-theme='acme'] .agui-user { border-radius: 0; }\n")
    sheet = chat_stylesheet("acme", acme(radius="8px", stylesheet=extra).theme)

    deep = "[data-ragbits-theme='acme']" + "[data-ragbits-theme]" * 3
    light, dark = sheet.split(f"{deep}:not(.dark):not(.dark *) {{", 1)[1].split(f".dark {deep} {{", 1)
    assert "--agui-accent: #e4002b;" in light and "--agui-bg: #fffaf9;" in light
    # A role the dark palette leaves unset falls back to the base's dark value, not to the light one.
    assert "--agui-accent: #ff5a6e;" in dark and "--agui-bg" not in dark
    # Theme-wide tokens hold in both halves; derived tokens are mixed from the roles set.
    assert f"{deep} {{\n    --agui-radius: 8px;" in sheet
    assert "--agui-user-bubble: color-mix(in srgb, var(--agui-accent) 8%, var(--agui-surface));" in light
    # The theme's own stylesheet comes last, after the tokens it may refer to.
    assert sheet.rstrip().endswith("[data-ragbits-theme='acme'] .agui-user { border-radius: 0; }")


def test_the_web_channel_publishes_and_serves_an_added_theme(tmp_path: Path) -> None:
    app = rb2.create_app().add_theme(acme()).add_channel(WebChannel().set_themes(["acme", "acme-dark", "deepsense"]))
    with serve(tmp_path, app) as client:
        themes = client.get("/api/config").json()["ui"]["themes"]
        assert themes["available"] == ["acme", "acme-dark", "deepsense"]
        assert themes["custom"] == {
            "acme": {"label": "Acme", "extends": "deepsense", "dark": True, "stylesheet": "api/themes/acme.css"}
        }
        sheet = client.get("/api/themes/acme.css")
        assert sheet.status_code == 200
        assert sheet.headers["content-type"].startswith("text/css")
        assert "--agui-accent: #e4002b;" in sheet.text
        assert client.get("/api/themes/deepsense.css").status_code == 404


def test_a_dark_name_for_a_theme_with_no_dark_half_is_refused(tmp_path: Path) -> None:
    app = rb2.create_app().add_theme(acme(dark=False)).add_channel(WebChannel().set_themes(["acme", "acme-dark"]))
    with pytest.raises(ValueError, match="no dark half"), serve(tmp_path, app):
        pass


# --- the console's tokens -------------------------------------------------------------------------


def test_the_console_wears_the_web_channels_default_theme(tmp_path: Path, launcher) -> None:
    app = (
        rb2.create_app()
        .add_theme(acme(radius="4px"))
        .add_channel(WebChannel().set_themes(["acme-system", "deepsense"], default="acme-system"))
    )
    assert app.console_theme() == "acme-system"
    with serve(tmp_path, app) as client:
        theme = client.get(FEATURE_CONFIG, headers=launcher.headers("features-read")).json()["theme"]
    assert theme["id"] == "acme" and theme["label"] == "Acme" and theme["scheme"] == "system"
    light, dark = theme["tokens"]["light"], theme["tokens"]["dark"]
    assert light["--accent"] == "#e4002b" and light["--ground"] == "#fffaf9"
    assert light["--accent-soft"].startswith("color-mix(") and light["--ctl-radius"] == "calc(4px * 2)"
    # The console has no dark look of its own: what the dark palette leaves unset comes from ragbits's.
    assert dark["--accent"] == "#ff5a6e" and dark["--ground"] == "#17171e"


def test_the_console_keeps_its_own_look_for_a_built_in_theme(tmp_path: Path, launcher) -> None:
    app = (
        rb2.create_app()
        .add_theme(acme())
        .add_channel(WebChannel().set_themes(["deepsense", "acme"], default="deepsense"))
    )
    with serve(tmp_path, app) as client:
        assert "theme" not in client.get(FEATURE_CONFIG, headers=launcher.headers("features-read")).json()


def test_an_application_names_the_consoles_theme_itself(tmp_path: Path, launcher) -> None:
    app = rb2.create_app().add_theme(acme()).set_console_theme("acme-dark")
    with serve(tmp_path, app) as client:
        theme = client.get(FEATURE_CONFIG, headers=launcher.headers("features-read")).json()["theme"]
    assert theme["scheme"] == "dark"
    with pytest.raises(ValueError, match="add it with add_theme"):
        rb2.create_app().set_console_theme("ocean")


def test_every_added_theme_is_offered_to_the_consoles_theme_menu(tmp_path: Path, launcher) -> None:
    forest_like = Extension("forest_like", theme=Theme(label="Woods", light=Palette(accent="#2f6f4e")))
    app = rb2.create_app().add_theme(acme()).add_theme(forest_like)
    with serve(tmp_path, app) as client:
        body = client.get(FEATURE_CONFIG, headers=launcher.headers("features-read")).json()
    # No theme named for the console: it keeps its own look, but the menu still lists both.
    assert "theme" not in body
    offered = {theme["id"]: theme for theme in body["themes"]}
    assert list(offered) == ["acme", "forest_like"]
    assert offered["acme"]["scheme"] == "system" and offered["acme"]["tokens"]["dark"] is not None
    assert offered["forest_like"]["scheme"] == "light" and offered["forest_like"]["tokens"]["dark"] is None
    assert offered["forest_like"]["label"] == "Woods"


def test_a_project_with_no_theme_offers_an_empty_menu(tmp_path: Path, launcher) -> None:
    with serve(tmp_path, rb2.create_app()) as client:
        assert client.get(FEATURE_CONFIG, headers=launcher.headers("features-read")).json()["themes"] == []


def test_a_theme_without_a_dark_half_is_worn_light_in_the_console() -> None:
    assert console_theme_payload("acme", acme(dark=False).theme, "dark")["scheme"] == "light"


# --- discovery ------------------------------------------------------------------------------------


def test_an_installed_theme_is_added_by_its_id(tmp_path: Path) -> None:
    assert "forest" in installed_theme_ids()
    app = rb2.create_app().add_theme("forest").add_channel(WebChannel().set_themes(["forest", "forest-dark"]))
    assert app.themes()["forest"].theme.label == "Forest"
    with serve(tmp_path, app) as client:
        sheet = client.get("/api/themes/forest.css").text
    assert "--agui-accent: #2f6f4e;" in sheet and "[data-ragbits-theme='forest'] .agui-user" in sheet


def test_adding_a_theme_is_refused_for_what_is_not_one() -> None:
    with pytest.raises(ValueError, match="no installed theme 'ocean'"):
        rb2.create_app().add_theme("ocean")
    with pytest.raises(TypeError, match="theme part"):
        rb2.create_app().add_theme(Extension("plain"))
    with pytest.raises(ValueError, match="already added"):
        rb2.create_app().add_theme(acme()).add_theme(acme())


def test_the_reference_theme_conforms() -> None:
    from rb2.theme_forest import extension

    assert conformance(extension) == []
    assert THEME_GROUP == "rb2.themes"
