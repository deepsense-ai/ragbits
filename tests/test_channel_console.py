"""The console's channel list (ADR 0181): ``GET /api/console/channels`` lists every channel the
application added, each as it describes itself, and only to a launcher call carrying ``channels-read``."""

from __future__ import annotations

from pathlib import Path

import pytest
import rb2
from fastapi.testclient import TestClient
from rb2.core.channel import Channel, ChannelAction, ChannelActionRefused, ChannelDescription, ChannelFact
from rb2.core.extension import Extension
from rb2.core.registration import clear_registry
from rb2.core.runtime import AgentRuntime
from rb2.db import Database
from rb2.web import WebChannel

CHANNELS = "/api/console/channels"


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
    monkeypatch.setenv("BASE_URL", "https://ragbits.example.com/travel")
    monkeypatch.setenv("AGUI_ALLOWED_ORIGINS", "")
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")


async def describe_bot(runtime: AgentRuntime) -> ChannelDescription:
    return ChannelDescription(title="Bot", facts=(ChannelFact.credential("Token", "xoxb-secret"),))


async def explode(runtime: AgentRuntime) -> ChannelDescription:
    raise RuntimeError("token sk-proj-abcdefghijklmnopqrstuvwxyz0123456789ABCD refused")


async def idle(runtime: AgentRuntime) -> None:
    return None


def serve(tmp_path: Path, *channels: WebChannel | Extension) -> TestClient:
    app = rb2.create_app()
    for channel in channels:
        app.add_channel(channel)
    return TestClient(app.fastapi(db_factory=lambda: Database.open(tmp_path / "channels.redb")))


def test_an_app_with_no_channel_lists_none(tmp_path: Path, launcher) -> None:
    with serve(tmp_path) as client:
        answer = client.get(CHANNELS, headers=launcher.headers("channels-read"))
        assert answer.status_code == 200
        assert answer.json() == {"channels": []}
        assert answer.headers["cache-control"] == "no-store"


def test_each_channel_is_listed_as_it_describes_itself(tmp_path: Path, launcher) -> None:
    bot = Extension(id="bot", channel=Channel(start=idle, describe=describe_bot))
    bare = Extension(id="hook", channel=Channel(mount=lambda runtime, app: None))
    with serve(tmp_path, WebChannel().set_title("Travel"), bot, bare) as client:
        answer = client.get(CHANNELS, headers=launcher.headers("channels-read")).json()
    listed = {entry["id"]: entry for entry in answer["channels"]}

    assert list(listed) == ["bot", "hook", "web"]
    assert listed["bot"]["parts"] == ["task"]
    assert listed["bot"]["facts"] == [{"label": "Token", "value": "set", "help": None, "secret": True}]
    assert "xoxb-secret" not in str(listed)
    hook = listed["hook"]
    assert (hook["title"], hook["parts"], hook["described"]) == ("hook", ["routes"], False)
    web = listed["web"]
    assert web["described"] and web["problems"] == []
    facts = {fact["label"]: fact["value"] for fact in web["facts"]}
    assert (facts["Title"], facts["Uploads"]) == ("Travel", "off")
    assert web["endpoints"][0]["url"] == "https://ragbits.example.com/travel/api/config"


def test_a_channel_that_fails_to_describe_itself_shows_the_failure_screened(tmp_path: Path, launcher) -> None:
    broken = Extension(id="broken", channel=Channel(start=idle, describe=explode))
    with serve(tmp_path, broken) as client:
        (entry,) = client.get(CHANNELS, headers=launcher.headers("channels-read")).json()["channels"]

    (problem,) = entry["problems"]
    assert problem.startswith("Describing the channel failed: RuntimeError")
    assert "sk-proj-abcdefghijklmnopqrstuvwxyz0123456789ABCD" not in problem


def test_only_a_launcher_call_for_channels_read_is_served(tmp_path: Path, launcher) -> None:
    with serve(tmp_path) as client:
        assert client.get(CHANNELS).status_code == 401
        for scope in ("admin", "features-read", "tools-read"):
            assert client.get(CHANNELS, headers=launcher.headers(scope)).status_code == 401


# --- channel actions (ADR 0198) -------------------------------------------------------------------


async def administer_bot(runtime: AgentRuntime, action: ChannelAction) -> dict:
    if action.name == "refuse":
        raise ChannelActionRefused("A direct message is one person's, never a shared location.")
    return {"name": action.name, "by": action.by, "location": action.location, "arguments": dict(action.arguments)}


def test_an_action_reaches_the_channel_stamped_with_the_operator_and_only_under_manage(
    tmp_path: Path, launcher
) -> None:
    bot = Extension(id="bot", channel=Channel(start=idle, describe=describe_bot, administer=administer_bot))
    hook = Extension(id="hook", channel=Channel(mount=lambda runtime, app: None))
    body = {"name": "enable", "by": "ada@example.com", "location": "C1", "arguments": {"channel_type": "channel"}}
    with serve(tmp_path, bot, hook) as client:
        answer = client.post(f"{CHANNELS}/bot/actions", json=body, headers=launcher.headers("channels-manage"))
        assert answer.status_code == 200 and answer.headers["cache-control"] == "no-store"
        assert answer.json() == {"result": body}
        # Reading channels is not changing them; nor is an unsigned call.
        assert client.post(
            f"{CHANNELS}/bot/actions", json=body, headers=launcher.headers("channels-read")
        ).status_code in (
            401,
            403,
        )
        assert client.post(f"{CHANNELS}/bot/actions", json=body).status_code in (401, 403)
        # A channel that administers nothing, and one the app did not add.
        for channel in ("hook", "nobody"):
            missing = client.post(
                f"{CHANNELS}/{channel}/actions", json=body, headers=launcher.headers("channels-manage")
            )
            assert missing.status_code == 404
        refused = client.post(
            f"{CHANNELS}/bot/actions", json={**body, "name": "refuse"}, headers=launcher.headers("channels-manage")
        )
        assert refused.status_code == 422 and "one person's" in refused.json()["detail"]
        # The operator is the launcher's stamp: a body without it, or with fields the route does not take, is refused.
        unstamped = {k: v for k, v in body.items() if k != "by"}
        assert (
            client.post(
                f"{CHANNELS}/bot/actions", json=unstamped, headers=launcher.headers("channels-manage")
            ).status_code
            == 422
        )
