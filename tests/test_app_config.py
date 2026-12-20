"""The app config: a project's values declared in one class with their defaults, the
console's routes over its editable ones, and ragbits's own settings reading through it."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Annotated

import pytest
import rb2
from fastapi.testclient import TestClient
from pydantic import Field
from rb2.config import setting
from rb2.core.app_config import CONSOLE_VALUES, AppConfigError, describe, describe_groups
from rb2.core.config import DEFAULT_TURNS_PER_HOUR, turns_per_hour
from rb2.db import Database
from rb2.serve import configuration

CONFIG = "/api/console/config"


class Config(rb2.AppConfig):
    model: Annotated[str, rb2.Env("TEST_APP_MODEL")] = "openai:gpt-4o-mini"
    """The model the agent runs on."""

    welcome_title: Annotated[str, rb2.Editable()] = "Hi there"
    """The chat's landing-page title."""

    turns_per_hour: Annotated[int, Field(ge=0), rb2.Env("RAGBITS_TURNS_PER_HOUR"), rb2.Editable()] = 30

    starters: Annotated[list[str], rb2.Env("TEST_APP_STARTERS")] = ["Hello"]

    api_key: Annotated[str | None, rb2.Env("TEST_APP_API_KEY"), rb2.Secret()] = None


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "TEST_APP_MODEL",
        "TEST_APP_STARTERS",
        "TEST_APP_API_KEY",
        "RAGBITS_TURNS_PER_HOUR",
        "RAGBITS_DISABLE_EXTENSIONS",
        "RAGBITS_AGGREGATE_URL",
        "RAGBITS_AGGREGATE_TOKEN",
        "RAGBITS_FRONTEND_DIST",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BASE_URL", "http://localhost:8000")
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "")
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    # Only what the app itself configures: the workspace has every extension installed.
    monkeypatch.setattr(configuration, "discover_extensions", lambda: {})


@pytest.fixture
def serve(tmp_path: Path) -> Iterator:
    def build(config: rb2.AppConfig, filename: str = "app.redb") -> TestClient:
        app = rb2.create_app().set_app_config(config)
        server = app.fastapi(db_factory=lambda: Database.open(tmp_path / filename))

        @server.get("/settings-probe")
        async def probe():
            return [turns_per_hour(), setting("RAGBITS_TURNS_PER_HOUR"), setting("RAGBITS_SHARE_LOOKUPS_PER_HOUR")]

        return TestClient(server)

    yield build


# --- the class --------------------------------------------------------------------------------


def test_a_field_is_its_default_until_the_environment_says_otherwise(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Config().model == "openai:gpt-4o-mini"
    monkeypatch.setenv("TEST_APP_MODEL", "anthropic:claude-haiku-4-5")
    monkeypatch.setenv("TEST_APP_STARTERS", '["One", "Two"]')
    monkeypatch.setenv("RAGBITS_TURNS_PER_HOUR", "12")
    config = Config()
    assert (config.model, config.starters, config.turns_per_hour) == ("anthropic:claude-haiku-4-5", ["One", "Two"], 12)


def test_an_empty_environment_value_reads_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_APP_MODEL", "  ")
    assert Config().model == "openai:gpt-4o-mini"


def test_a_field_with_no_env_reads_nothing_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WELCOME_TITLE", "from the environment")
    assert Config().welcome_title == "Hi there"


def test_a_keyword_wins_and_is_validated() -> None:
    assert Config(turns_per_hour="7").turns_per_hour == 7
    with pytest.raises(AppConfigError, match="turns_per_hour"):
        Config(turns_per_hour=-1)
    with pytest.raises(TypeError, match="no field"):
        Config(nope=1)


def test_a_malformed_environment_value_fails_at_boot_naming_the_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAGBITS_TURNS_PER_HOUR", "lots")
    with pytest.raises(AppConfigError, match="RAGBITS_TURNS_PER_HOUR='lots'"):
        Config()


def test_a_secret_is_never_echoed(monkeypatch: pytest.MonkeyPatch) -> None:
    class Keyed(rb2.AppConfig):
        retries: Annotated[int, rb2.Env("TEST_APP_API_KEY"), rb2.Secret()] = 1

    monkeypatch.setenv("TEST_APP_API_KEY", "sk-not-a-number")
    with pytest.raises(AppConfigError) as refused:
        Keyed()
    assert "sk-not-a-number" not in str(refused.value)
    monkeypatch.delenv("TEST_APP_API_KEY")
    config = Config(api_key="sk-live")
    assert "sk-live" not in repr(config)
    listed = {entry["name"]: entry for entry in describe(config)}["api_key"]
    assert (listed["value"], listed["set"], listed["secret"]) == (None, True, True)


def test_a_required_field_without_a_value_fails_naming_its_variable() -> None:
    class Required(rb2.AppConfig):
        token: Annotated[str, rb2.Env("TEST_APP_API_KEY")]

    with pytest.raises(AppConfigError, match="set TEST_APP_API_KEY"):
        Required()
    assert Required(token="t").token == "t"


def test_values_are_read_only() -> None:
    config = Config()
    with pytest.raises(AttributeError, match="read-only"):
        config.welcome_title = "Changed"  # type: ignore[misc]


def test_a_declaration_the_class_cannot_honour_fails_when_the_class_is_defined() -> None:
    with pytest.raises(TypeError, match="both Secret and Editable"):

        class Both(rb2.AppConfig):
            key: Annotated[str, rb2.Secret(), rb2.Editable()] = ""

    with pytest.raises(TypeError, match="default is not valid"):

        class BadDefault(rb2.AppConfig):
            count: int = "many"  # type: ignore[assignment]


def test_the_attribute_docstring_is_the_fields_description() -> None:
    described = {entry["name"]: entry for entry in describe(Config())}
    assert described["welcome_title"]["description"] == "The chat's landing-page title."
    assert described["welcome_title"]["label"] == "Welcome title"
    assert described["turns_per_hour"]["schema"] == {"minimum": 0, "type": "integer"}


def test_a_subclass_may_change_an_inherited_default() -> None:
    class Branded(Config):
        welcome_title = "Welcome to Acme"

    branded = Branded()
    assert branded.welcome_title == "Welcome to Acme"
    assert {entry["name"]: entry["editable"] for entry in describe(branded)}["welcome_title"] is True


# --- the console's routes ---------------------------------------------------------------------


def test_the_console_lists_every_field_with_where_its_value_came_from(serve, launcher, monkeypatch) -> None:
    monkeypatch.setenv("RAGBITS_TURNS_PER_HOUR", "12")
    with serve(Config()) as client:
        listed = client.get(CONFIG, headers=launcher.headers("config-read")).json()
    assert listed["config"] == "Config"
    rows = {row["name"]: row for row in listed["fields"]}
    assert list(rows) == ["model", "welcome_title", "turns_per_hour", "starters", "api_key"]
    assert (rows["turns_per_hour"]["value"], rows["turns_per_hour"]["source"]) == (12, "environment")
    assert (rows["welcome_title"]["value"], rows["welcome_title"]["source"]) == ("Hi there", "default")
    assert rows["welcome_title"]["editable"] and not rows["model"]["editable"]
    assert rows["api_key"]["value"] is None and rows["api_key"]["set"] is False


def test_an_operator_changes_an_editable_value_and_it_applies_at_once(serve, launcher) -> None:
    config = Config()
    with serve(config) as client:
        saved = client.put(
            f"{CONFIG}/welcome_title",
            json={"value": "Ask me about trips", "updated_by": "ada@example.com"},
            headers=launcher.headers("config-manage"),
        )
        assert saved.status_code == 200, saved.text
        assert (saved.json()["value"], saved.json()["source"], saved.json()["updated_by"]) == (
            "Ask me about trips",
            "console",
            "ada@example.com",
        )
        assert config.welcome_title == "Ask me about trips"


def test_a_console_value_survives_a_restart_and_a_reset_returns_the_default(serve, launcher) -> None:
    with serve(Config()) as client:
        client.put(f"{CONFIG}/welcome_title", json={"value": "Kept"}, headers=launcher.headers("config-manage"))
    restarted = Config()
    with serve(restarted) as client:
        assert restarted.welcome_title == "Kept"
        reset = client.delete(f"{CONFIG}/welcome_title", headers=launcher.headers("config-manage"))
        assert (reset.json()["value"], reset.json()["source"]) == ("Hi there", "default")
        assert restarted.welcome_title == "Hi there"


def test_the_console_cannot_change_what_the_class_did_not_mark_editable(serve, launcher) -> None:
    manage = launcher.headers("config-manage")
    with serve(Config()) as client:
        assert client.put(f"{CONFIG}/model", json={"value": "x"}, headers=manage).status_code == 409
        assert client.put(f"{CONFIG}/api_key", json={"value": "x"}, headers=manage).status_code == 409
        assert client.put(f"{CONFIG}/nope", json={"value": "x"}, headers=manage).status_code == 404
        assert client.delete(f"{CONFIG}/model", headers=manage).status_code == 409


def test_a_value_its_field_refuses_is_a_422_and_changes_nothing(serve, launcher) -> None:
    config = Config()
    with serve(config) as client:
        refused = client.put(f"{CONFIG}/turns_per_hour", json={"value": -5}, headers=launcher.headers("config-manage"))
        assert refused.status_code == 422
        assert "turns_per_hour" in refused.json()["detail"]
        assert config.turns_per_hour == 30


def test_the_routes_take_only_their_own_launcher_scope(serve, launcher) -> None:
    with serve(Config()) as client:
        assert client.get(CONFIG).status_code == 401
        assert client.get(CONFIG, headers=launcher.headers("features-read")).status_code == 401
        change = {"value": "x"}
        assert client.put(f"{CONFIG}/welcome_title", json=change).status_code == 401
        assert (
            client.put(f"{CONFIG}/welcome_title", json=change, headers=launcher.headers("config-read")).status_code
            == 401
        )
        assert client.delete(f"{CONFIG}/welcome_title", headers=launcher.headers("config-read")).status_code == 401


def test_a_stored_value_the_class_now_refuses_falls_back_to_the_default(tmp_path: Path, launcher) -> None:
    db = Database.open(tmp_path / "app.redb")
    from rb2.core.app_config import SCHEMA
    from rb2.db import apply_schemas

    apply_schemas(db, {"app_config": SCHEMA}, {})
    with db.write_sync("app_config", replicate=False) as txn:
        txn.put(CONSOLE_VALUES, ("turns_per_hour",), {"value": "not a number"})
    db.close()
    config = Config()
    app = rb2.create_app().set_app_config(config)
    with TestClient(app.fastapi(db_factory=lambda: Database.open(tmp_path / "app.redb"))):
        assert config.turns_per_hour == 30


# --- ragbits's own settings, read through the app config -----------------------------------------


def test_a_field_bound_to_a_ragbits_setting_is_what_ragbits_reads_while_the_server_runs(serve, launcher) -> None:
    assert turns_per_hour() == DEFAULT_TURNS_PER_HOUR
    config = Config()
    with serve(config) as client:
        assert client.get("/settings-probe").json() == [30, "30", None]
        client.put(f"{CONFIG}/turns_per_hour", json={"value": 5}, headers=launcher.headers("config-manage"))
        assert client.get("/settings-probe").json() == [5, "5", None]
    assert turns_per_hour() == DEFAULT_TURNS_PER_HOUR


def test_overlapping_servers_keep_their_own_limits(serve) -> None:
    with serve(Config(turns_per_hour=1)) as first, serve(Config(turns_per_hour=0), "other.redb") as second:
        assert first.get("/settings-probe").json()[0] == 1
        assert second.get("/settings-probe").json()[0] == 0
        assert turns_per_hour() == DEFAULT_TURNS_PER_HOUR


# --- groups -----------------------------------------------------------------------------------


class Copy(rb2.ConfigGroup):
    """What a visitor reads before the first message."""

    title: Annotated[str, rb2.Editable()] = "Hi there"
    """The title above the first message."""

    starters: list[str] = ["Hello"]


class Caps(rb2.ConfigGroup):
    turns_per_hour: Annotated[int, Field(ge=0), rb2.Env("RAGBITS_TURNS_PER_HOUR"), rb2.Editable()] = 30


class Landing(rb2.ConfigGroup):
    """The landing page."""

    copy: Copy


class Grouped(rb2.AppConfig):
    model: str = "openai:gpt-4o-mini"

    landing: Landing

    caps: Caps
    """Ragbits's own caps."""


def test_a_groups_fields_are_read_through_the_group(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAGBITS_TURNS_PER_HOUR", "12")
    config = Grouped()
    assert (config.landing.copy.title, config.caps.turns_per_hour, config.model) == (
        "Hi there",
        12,
        "openai:gpt-4o-mini",
    )
    with pytest.raises(AttributeError, match="read-only"):
        config.caps.turns_per_hour = 5
    with pytest.raises(AttributeError, match="no field 'nope'"):
        config.caps.nope  # noqa: B018
    assert Grouped(caps={"turns_per_hour": 7}, landing={"copy": {"title": "Yo"}}).landing.copy.title == "Yo"


def test_the_console_lists_groups_in_order_with_their_descriptions() -> None:
    described = describe(Grouped())
    assert [(row["name"], row["group"], row["label"]) for row in described] == [
        ("model", "", "Model"),
        ("landing.copy.title", "landing.copy", "Title"),
        ("landing.copy.starters", "landing.copy", "Starters"),
        ("caps.turns_per_hour", "caps", "Turns per hour"),
    ]
    assert describe_groups(Grouped()) == [
        {"name": "landing", "label": "Landing", "description": "The landing page."},
        {"name": "landing.copy", "label": "Copy", "description": "What a visitor reads before the first message."},
        {"name": "caps", "label": "Caps", "description": "Ragbits's own caps."},
    ]
    assert described[1]["description"] == "The title above the first message."


def test_a_group_has_no_default_and_is_never_built_on_its_own() -> None:
    with pytest.raises(TypeError, match="a group has no default"):

        class Defaulted(rb2.AppConfig):
            caps: Caps = Caps  # type: ignore[assignment]

    with pytest.raises(TypeError, match="config group"):
        Caps()


def test_an_operator_changes_a_grouped_value_by_its_path(serve, launcher) -> None:
    config = Grouped()
    manage = launcher.headers("config-manage")
    with serve(config) as client:
        listed = client.get(CONFIG, headers=launcher.headers("config-read")).json()
        assert [group["name"] for group in listed["groups"]] == ["landing", "landing.copy", "caps"]
        saved = client.put(f"{CONFIG}/caps.turns_per_hour", json={"value": 4}, headers=manage)
        assert (saved.status_code, saved.json()["name"], saved.json()["group"]) == (200, "caps.turns_per_hour", "caps")
        assert config.caps.turns_per_hour == 4
        assert client.get("/settings-probe").json() == [4, "4", None]
        assert client.put(f"{CONFIG}/landing.copy.title", json={"value": "Yo"}, headers=manage).status_code == 200
        assert config.landing.copy.title == "Yo"
        assert client.put(f"{CONFIG}/landing.copy.starters", json={"value": []}, headers=manage).status_code == 409
        assert client.put(f"{CONFIG}/caps", json={"value": 1}, headers=manage).status_code == 404
