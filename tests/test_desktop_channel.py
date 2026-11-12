"""The desktop channel's server half (ADR 0263): the app boots on ``/api/desktop/config``, which
carries the voice capability as the ``voice`` extension announces it, and its turns go through
``/api/desktop/agui`` stamped ``desktop``."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest
from ag_ui.core import (
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
)
from fastapi.testclient import TestClient
from rb2.desktop import DesktopChannel, desktop, validate_hotkey
from rb2.ext.testing import conformance
from rb2.pets import extension as pets_extension
from rb2.serve.app import build_fastapi_app
from rb2.voice import Audio, voice
from rb2.web import WebChannel


class ChannelRecorder:
    """Records which channel admitted each turn and answers ``ok``."""

    def __init__(self, sdk: str) -> None:
        self.sdk = sdk
        self.channels: list[str | None] = []

    def stream(self, ctx):
        return self._gen(ctx)

    async def _gen(self, ctx):
        self.channels.append(ctx.channel_id)
        thread, run = ctx.run_input.thread_id, ctx.run_input.run_id
        yield RunStartedEvent(thread_id=thread, run_id=run)
        yield TextMessageStartEvent(message_id="m1", role="assistant")
        yield TextMessageContentEvent(message_id="m1", delta="ok")
        yield TextMessageEndEvent(message_id="m1")
        yield RunFinishedEvent(thread_id=thread, run_id=run)


class Speaker:
    async def synthesize(self, text: str, *, voice: str | None = None) -> Audio:
        return Audio(b"", "audio/mpeg")


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch, tenant: str) -> None:
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("BASE_URL", "http://localhost:8000")


def payload(thread: str, agent: str | None = None) -> dict:
    return {
        "threadId": thread,
        "runId": "run-1",
        "messages": [{"id": "u1", "role": "user", "content": "hello"}],
        "tools": [],
        "context": [],
        "state": None,
        "forwardedProps": {"agent": agent} if agent else {},
    }


def test_the_channel_conforms() -> None:
    assert conformance(desktop, entry_point="desktop") == []


def test_a_hotkey_is_modifiers_and_one_key() -> None:
    assert validate_hotkey("ctrl + shift + space") == "ctrl+shift+space"
    assert validate_hotkey("Super+F12") == "Super+F12"
    for wrong in ("space", "Ctrl+", "Ctrl+Shift+Hyper", "Hyper+K", "Ctrl+PageUpDown"):
        with pytest.raises(ValueError):
            validate_hotkey(wrong)


def test_the_app_boots_on_the_channels_suggestions_and_the_voice_capability(db_conn) -> None:
    extensions = {
        "desktop": desktop(title="Travel desk"),
        "voice": voice(synthesizer=Speaker()),
        "pets": pets_extension(),
    }
    with TestClient(build_fastapi_app(adapters={}, db=db_conn, extensions=extensions)) as client:
        config = client.get("/api/desktop/config").json()
    assert config["channel"] == "desktop"
    assert config["title"] == "Travel desk"
    assert config["pets"] is True
    assert config["hotkey"] == "Ctrl+Shift+Space"
    assert config["voice"]["enabled"] is True
    assert config["voice"]["speak"] is True and config["voice"]["transcribe"] is False


def test_without_voice_or_pets_the_app_is_told_so(db_conn) -> None:
    with TestClient(build_fastapi_app(adapters={}, db=db_conn, extensions={"desktop": desktop()})) as client:
        config = client.get("/api/desktop/config").json()
    # Without voice nothing is spoken; without pets the app shows a symbol.
    assert config["voice"] == {"enabled": False}
    assert config["pets"] is False


def test_a_desktop_turn_is_stamped_desktop_and_one_over_agui_web(db_conn) -> None:
    agent = ChannelRecorder("assistant")
    app = build_fastapi_app(adapters={"assistant": agent}, db=db_conn, extensions={"desktop": desktop()})
    with TestClient(app) as client:
        streamed = client.post("/api/desktop/agui", json=payload("desk-1", "assistant"))
        client.post("/agui", json=payload("desk-2", "assistant"))
    assert streamed.status_code == 200
    assert streamed.headers["content-type"].startswith("text/event-stream")
    assert '"delta":"ok"' in streamed.text
    assert agent.channels == ["desktop", "web"]


def test_the_channels_agent_is_asked_for_when_the_app_names_none(db_conn) -> None:
    chosen, other = ChannelRecorder("concierge"), ChannelRecorder("assistant")
    app = build_fastapi_app(
        adapters={"assistant": other, "concierge": chosen},
        db=db_conn,
        extensions={"desktop": desktop(agent="concierge")},
    )
    with TestClient(app) as client:
        client.post("/api/desktop/agui", json=payload("desk-3"))
    assert chosen.channels == ["desktop"] and other.channels == []


async def test_the_console_description_carries_a_starter_config_and_no_secret() -> None:
    class Runtime:
        async def current_feature_config(self) -> dict:
            return {}

    description = await DesktopChannel(hotkey="Alt+Space").describe(Runtime())  # type: ignore[arg-type]
    [starter] = description.files
    assert 'hotkey = "Alt+Space"' in starter.content
    assert 'server = "http://localhost:8000"' in starter.content
    assert any("Voice is off" in problem for problem in description.problems)
    assert [endpoint.url for endpoint in description.endpoints] == [
        "http://localhost:8000/api/desktop/config",
        "http://localhost:8000/api/desktop/agui",
    ]
    assert description.links == ()


@pytest.fixture
def linux_binary(tmp_path: Path) -> Path:
    binary = tmp_path / "ragbits-desktop-linux"
    binary.write_bytes(b"\x7fELF the app")
    return binary


def test_a_download_is_the_app_with_settings_naming_this_server(db_conn, linux_binary: Path) -> None:
    extensions = {
        "web": WebChannel().extension(),
        "desktop": desktop(hotkey="Alt+Space", downloads={"linux": linux_binary}),
    }
    with TestClient(build_fastapi_app(adapters={}, db=db_conn, extensions=extensions)) as client:
        # Public: the person downloading it has not signed the app in yet, and the zip holds no credential.
        answer = client.get("/api/desktop/download/linux")
        again = client.get("/api/desktop/download/linux")
        missing = client.get("/api/desktop/download/windows")
        features = client.get("/api/config").json()["features"]
    assert answer.status_code == 200
    assert answer.headers["content-type"] == "application/zip"
    assert "ragbits-desktop-linux.zip" in answer.headers["content-disposition"]
    assert again.content == answer.content
    assert missing.status_code == 404
    # The web chat links to the reader's own platform from this.
    assert features["desktop"] == {"downloads": ["linux"]}

    archive = zipfile.ZipFile(io.BytesIO(answer.content))
    assert sorted(archive.namelist()) == [
        "ragbits-desktop/README.txt",
        "ragbits-desktop/ragbits-desktop",
        "ragbits-desktop/ragbits-desktop.toml",
    ]
    app = archive.getinfo("ragbits-desktop/ragbits-desktop")
    assert archive.read(app) == b"\x7fELF the app"
    assert (app.external_attr >> 16) & 0o111, "the app unzips executable"
    settings = archive.read("ragbits-desktop/ragbits-desktop.toml").decode()
    assert 'server = "http://localhost:8000"' in settings
    assert 'hotkey = "Alt+Space"' in settings
    assert 'token = ""' in settings


def test_downloads_are_checked_at_boot(tmp_path: Path, linux_binary: Path) -> None:
    with pytest.raises(ValueError, match="not a platform"):
        DesktopChannel(downloads={"amiga": linux_binary})
    with pytest.raises(ValueError, match="is not a file"):
        DesktopChannel(downloads={"linux": tmp_path / "absent"})
    channel = DesktopChannel(downloads={"windows": "https://example.com/ragbits-desktop.exe", "linux": linux_binary})
    # In the order the web chat and the console list them, whatever order the main file named them in.
    assert channel.feature_config() == {"downloads": ["linux", "windows"]}


async def test_the_console_links_each_download(linux_binary: Path) -> None:
    class Runtime:
        async def current_feature_config(self) -> dict:
            return {}

    description = await DesktopChannel(downloads={"linux": linux_binary}).describe(Runtime())  # type: ignore[arg-type]
    assert [(link.label, link.url) for link in description.links] == [
        ("Download for Linux", "http://localhost:8000/api/desktop/download/linux")
    ]
    assert dict((fact.label, fact.value) for fact in description.facts)["App downloads"] == "Linux"
