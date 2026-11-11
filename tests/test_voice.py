"""The ``voice`` extension and its two providers (ADR 0264): the routes hand a recording to the
transcriber and text to the synthesizer, announce which directions are on, cap what they read, and
never pass a vendor's error to the client; Mistral and ElevenLabs speak their vendors' APIs."""

from __future__ import annotations

import base64
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from rb2.ext.testing import conformance
from rb2.serve.app import build_fastapi_app
from rb2.voice import Audio, Synthesizer, Transcriber, VoiceProviderError, extension, voice
from rb2.voice_elevenlabs import ElevenLabsVoice
from rb2.voice_elevenlabs import provider_from_env as elevenlabs_from_env
from rb2.voice_mistral import MistralVoice
from rb2.voice_mistral import provider_from_env as mistral_from_env


class Echo:
    """Both directions: says it heard the byte count, speaks the text back as bytes."""

    def __init__(self) -> None:
        self.heard: list[tuple[Audio, str | None]] = []
        self.spoken: list[tuple[str, str | None]] = []

    async def transcribe(self, audio: Audio, *, language: str | None = None) -> str:
        self.heard.append((audio, language))
        return f"  heard {len(audio.data)} bytes  "

    async def synthesize(self, text: str, *, voice: str | None = None) -> Audio:
        self.spoken.append((text, voice))
        return Audio(text.encode(), "audio/mpeg")


class EarsOnly:
    async def transcribe(self, audio: Audio, *, language: str | None = None) -> str:
        return "hi"


class Broken:
    async def transcribe(self, audio: Audio, *, language: str | None = None) -> str:
        raise VoiceProviderError("vendor said: account acct_123 over quota")

    async def synthesize(self, text: str, *, voice: str | None = None) -> Audio:
        raise VoiceProviderError("vendor said: account acct_123 over quota")


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch, tenant: str) -> None:
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    for name in (
        "MISTRAL_API_KEY",
        "ELEVENLABS_API_KEY",
        "RAGBITS_VOICE_TRANSCRIBER",
        "RAGBITS_VOICE_SYNTHESIZER",
        "RAGBITS_VOICE_MAX_AUDIO_BYTES",
        "RAGBITS_VOICE_MAX_TEXT_CHARS",
        "RAGBITS_VOICE_REQUESTS_PER_HOUR",
    ):
        monkeypatch.delenv(name, raising=False)


def client_for(db_conn, ext) -> TestClient:
    return TestClient(build_fastapi_app(adapters={}, db=db_conn, extensions={"voice": ext}))


def test_the_extension_conforms() -> None:
    assert conformance(lambda: voice(provider=Echo()), entry_point="voice") == []


def test_with_no_provider_configured_the_installed_extension_is_inert() -> None:
    built = extension()
    assert built.id == "voice"
    assert built.config() == {"enabled": False}
    assert not built.routers


def test_the_environment_configures_the_installed_providers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "m-key")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "e-key")
    monkeypatch.setenv("RAGBITS_VOICE_SYNTHESIZER", "mistral")
    built = extension()
    config = built.config()
    assert config["enabled"] and config["transcribe"] and config["speak"]
    # A named provider that is not configured is a boot error, not a silent fallback.
    monkeypatch.setenv("RAGBITS_VOICE_TRANSCRIBER", "nobody")
    with pytest.raises(ValueError, match="nobody"):
        extension()


def test_a_factory_with_nothing_to_do_is_refused() -> None:
    with pytest.raises(ValueError):
        voice()
    with pytest.raises(TypeError):
        voice(provider=object())  # type: ignore[arg-type]


def test_the_announcement_says_which_directions_are_on(db_conn) -> None:
    built = voice(transcriber=EarsOnly())
    assert built.config()["transcribe"] is True
    assert built.config()["speak"] is False
    assert isinstance(EarsOnly(), Transcriber) and not isinstance(EarsOnly(), Synthesizer)
    with client_for(db_conn, built) as client:
        assert client.post("/api/voice/speech", json={"text": "hi"}).status_code == 404


def test_a_recording_is_transcribed(db_conn) -> None:
    echo = Echo()
    with client_for(db_conn, voice(provider=echo)) as client:
        answer = client.post(
            "/api/voice/transcriptions?language=en", content=b"RIFF....", headers={"Content-Type": "audio/wav"}
        )
    assert answer.status_code == 200
    assert answer.json() == {"text": "heard 8 bytes"}
    [(audio, language)] = echo.heard
    assert audio.media_type == "audio/wav" and language == "en"


def test_what_is_not_a_recording_is_refused(db_conn, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAGBITS_VOICE_MAX_AUDIO_BYTES", "4")
    with client_for(db_conn, voice(provider=Echo())) as client:
        post = client.post
        assert (
            post("/api/voice/transcriptions", content=b"x", headers={"Content-Type": "text/plain"}).status_code == 415
        )
        audio = {"Content-Type": "audio/wav"}
        assert post("/api/voice/transcriptions", content=b"", headers=audio).status_code == 422
        assert post("/api/voice/transcriptions", content=b"12345", headers=audio).status_code == 413
        bad_language = post("/api/voice/transcriptions?language=e1/../", content=b"1", headers=audio)
        assert bad_language.status_code == 422


def test_text_is_spoken(db_conn) -> None:
    echo = Echo()
    with client_for(db_conn, voice(provider=echo)) as client:
        answer = client.post("/api/voice/speech", json={"text": "hello", "voice": "v1"})
        assert client.post("/api/voice/speech", json={"text": "hi", "tenant_id": "x"}).status_code == 422
    assert answer.status_code == 200
    assert answer.content == b"hello"
    assert answer.headers["content-type"] == "audio/mpeg"
    assert answer.headers["cache-control"] == "no-store"
    assert echo.spoken == [("hello", "v1")]


def test_text_over_the_cap_is_refused(db_conn, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAGBITS_VOICE_MAX_TEXT_CHARS", "3")
    with client_for(db_conn, voice(provider=Echo())) as client:
        assert client.post("/api/voice/speech", json={"text": "four"}).status_code == 413


def test_a_vendor_error_is_never_sent_to_the_client(db_conn) -> None:
    with client_for(db_conn, voice(provider=Broken())) as client:
        heard = client.post("/api/voice/transcriptions", content=b"1", headers={"Content-Type": "audio/wav"})
        spoken = client.post("/api/voice/speech", json={"text": "hi"})
    for answer in (heard, spoken):
        assert answer.status_code == 502
        assert "acct_123" not in answer.text


def test_requests_are_capped_per_person(db_conn, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAGBITS_VOICE_REQUESTS_PER_HOUR", "2")
    with client_for(db_conn, voice(provider=Echo())) as client:
        codes = [client.post("/api/voice/speech", json={"text": "hi"}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


# ---- providers ----


def recorder(handler):
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    return seen, httpx.MockTransport(respond)


async def test_mistral_transcribes_with_voxtral() -> None:
    seen, transport = recorder(lambda r: httpx.Response(200, json={"text": "bonjour", "model": "x"}))
    provider = MistralVoice(api_key="m-key", transport=transport)
    assert await provider.transcribe(Audio(b"wav-bytes", "audio/wav"), language="fr") == "bonjour"
    [request] = seen
    assert request.url == "https://api.mistral.ai/v1/audio/transcriptions"
    assert request.headers["authorization"] == "Bearer m-key"
    body = request.content
    assert b'name="model"\r\n\r\nvoxtral-mini-transcribe-3' in body
    assert b'name="language"\r\n\r\nfr' in body
    assert b'filename="recording.wav"' in body and b"wav-bytes" in body


async def test_mistral_speaks_with_voxtral_tts() -> None:
    encoded = base64.b64encode(b"mp3-bytes").decode()
    seen, transport = recorder(lambda r: httpx.Response(200, json={"audio_data": encoded}))
    provider = MistralVoice(api_key="m-key", transport=transport)
    audio = await provider.synthesize("hello", voice="fr_marie_neutral")
    assert audio == Audio(b"mp3-bytes", "audio/mpeg")
    [request] = seen
    assert request.url == "https://api.mistral.ai/v1/audio/speech"
    assert json.loads(request.content) == {
        "model": "voxtral-mini-tts-3-0",
        "input": "hello",
        "voice_id": "fr_marie_neutral",
        "response_format": "mp3",
    }


async def test_mistral_errors_are_provider_errors() -> None:
    _, transport = recorder(lambda r: httpx.Response(401, json={"message": "bad key"}))
    provider = MistralVoice(api_key="m-key", transport=transport)
    with pytest.raises(VoiceProviderError):
        await provider.synthesize("hello")
    with pytest.raises(VoiceProviderError):
        await provider.transcribe(Audio(b"x", "audio/wav"))


async def test_elevenlabs_transcribes_with_scribe() -> None:
    seen, transport = recorder(lambda r: httpx.Response(200, json={"text": "hello there"}))
    provider = ElevenLabsVoice(api_key="e-key", transport=transport)
    assert await provider.transcribe(Audio(b"ogg", "audio/ogg"), language="en") == "hello there"
    [request] = seen
    assert request.url == "https://api.elevenlabs.io/v1/speech-to-text"
    assert request.headers["xi-api-key"] == "e-key"
    assert b'name="model_id"\r\n\r\nscribe_v1' in request.content
    assert b'name="language_code"\r\n\r\nen' in request.content


async def test_elevenlabs_speaks_in_the_chosen_voice() -> None:
    seen, transport = recorder(lambda r: httpx.Response(200, content=b"mp3", headers={"content-type": "audio/mpeg"}))
    provider = ElevenLabsVoice(api_key="e-key", voice_id="default-voice", transport=transport)
    assert await provider.synthesize("hi") == Audio(b"mp3", "audio/mpeg")
    await provider.synthesize("hi", voice="../admin")
    first, second = seen
    assert first.url.path == "/v1/text-to-speech/default-voice"
    assert first.url.params["output_format"] == "mp3_44100_128"
    assert json.loads(first.content) == {"text": "hi", "model_id": "eleven_multilingual_v2"}
    # A voice id is one path segment, whatever the client sent.
    assert second.url.raw_path.startswith(b"/v1/text-to-speech/..%2Fadmin")


def test_providers_configure_themselves_only_when_their_key_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    assert mistral_from_env() is None and elevenlabs_from_env() is None
    monkeypatch.setenv("MISTRAL_API_KEY", "secret-m")
    monkeypatch.setenv("MISTRAL_TTS_VOICE", "fr_marie_neutral")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "secret-e")
    mistral, eleven = mistral_from_env(), elevenlabs_from_env()
    assert mistral is not None and mistral.voice == "fr_marie_neutral"
    assert eleven is not None
    # A provider logged by accident does not log its key.
    assert "secret-m" not in repr(mistral) and "secret-e" not in repr(eleven)


def test_a_provider_refuses_a_plaintext_endpoint() -> None:
    with pytest.raises(ValueError):
        MistralVoice(api_key="k", base_url="http://api.example.com")
    with pytest.raises(ValueError):
        ElevenLabsVoice(api_key="")
