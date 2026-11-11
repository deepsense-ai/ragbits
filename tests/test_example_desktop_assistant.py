"""`examples/desktop_assistant` boots and serves what the desktop app boots on: its title, its agent,
the pet from `rb2-pets`, voice through whichever vendors have a key — and a turn from the app runs
its agent, stamped `desktop`."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest
from fastapi.testclient import TestClient
from rb2.core.registration import clear_registry
from rb2.db import Database
from rb2.voice_elevenlabs import ElevenLabsVoice
from rb2.voice_mistral import MistralVoice

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "desktop_assistant"


@pytest.fixture
def example(monkeypatch: pytest.MonkeyPatch, tenant: str):
    """The example's `server` module, imported fresh: its siblings import as `agent`, a name every
    example uses, so neither may outlive the test."""
    clear_registry()
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("PYDANTIC_AI_MODEL", "test")
    for name in ("MISTRAL_API_KEY", "ELEVENLABS_API_KEY", "RAGBITS_DISABLE_EXTENSIONS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.syspath_prepend(str(EXAMPLE))
    stale = {name: sys.modules.pop(name) for name in ("agent", "server") if name in sys.modules}

    def load() -> ModuleType:
        spec = importlib.util.spec_from_file_location("server", EXAMPLE / "server.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules["server"] = module
        spec.loader.exec_module(module)
        return module

    yield load
    for name in ("agent", "server"):
        sys.modules.pop(name, None)
    sys.modules.update(stale)
    clear_registry()


def serve(module: ModuleType, tmp_path: Path) -> TestClient:
    return TestClient(module.app.fastapi(db_factory=lambda: Database.open(tmp_path / "desk.redb")))


def test_the_desktop_app_boots_on_the_examples_channel(example, tmp_path: Path) -> None:
    with serve(example(), tmp_path) as client:
        config = client.get("/api/desktop/config").json()
        pet = client.get("/api/pets").json()
    assert config["title"] == "Desk Buddy"
    assert config["agent"] == "desk-buddy"
    assert config["hotkey"] == "Ctrl+Shift+Space"
    assert config["pets"] is True and pet["selected"] == "rabbit"
    # No key, no voice: the app is text-only.
    assert config["voice"] == {"enabled": False}


def test_a_turn_from_the_desktop_runs_the_agent(example, tmp_path: Path) -> None:
    with serve(example(), tmp_path) as client:
        answer = client.post(
            "/api/desktop/agui",
            json={
                "threadId": "desk-1",
                "runId": "r1",
                "state": {},
                "messages": [{"id": "u1", "role": "user", "content": "what time is it?"}],
                "tools": [],
                "context": [],
                "forwardedProps": {},
            },
        )
    assert answer.status_code == 200
    assert '"type":"TEXT_MESSAGE_CONTENT"' in answer.text
    assert '"toolCallName":"current_time"' in answer.text


@pytest.mark.parametrize(
    ("keys", "ears", "mouth"),
    [
        ({"MISTRAL_API_KEY": "m"}, MistralVoice, MistralVoice),
        ({"ELEVENLABS_API_KEY": "e"}, ElevenLabsVoice, ElevenLabsVoice),
        ({"MISTRAL_API_KEY": "m", "ELEVENLABS_API_KEY": "e"}, MistralVoice, ElevenLabsVoice),
    ],
)
def test_voice_comes_from_whichever_vendors_have_a_key(
    example, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, keys, ears, mouth
) -> None:
    for name, value in keys.items():
        monkeypatch.setenv(name, value)
    module = example()
    transcriber, synthesizer = module.voice_providers()
    assert isinstance(transcriber, ears) and isinstance(synthesizer, mouth)
    with serve(module, tmp_path) as client:
        announced = client.get("/api/desktop/config").json()["voice"]
    assert announced["enabled"] and announced["transcribe"] and announced["speak"]
