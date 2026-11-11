"""ElevenLabs as a voice provider for ``rb2-voice`` (ADR 0264): Scribe transcribes, ElevenLabs TTS
speaks.

    from rb2.voice import voice
    from rb2.voice_elevenlabs import elevenlabs

    app.configure([voice(provider=elevenlabs(api_key=..., voice_id=...))])

Installed alone it configures itself from ``ELEVENLABS_API_KEY`` (and, optionally,
``ELEVENLABS_VOICE_ID``, ``ELEVENLABS_TTS_MODEL``, ``ELEVENLABS_STT_MODEL``, ``ELEVENLABS_BASE_URL``).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from urllib.parse import quote

import httpx
from rb2.voice import Audio, VoiceProviderError

DEFAULT_BASE_URL = "https://api.elevenlabs.io"
DEFAULT_STT_MODEL = "scribe_v1"
DEFAULT_TTS_MODEL = "eleven_multilingual_v2"
#: One of the premade voices every account has ("George"); a project names its own with ``voice_id``.
DEFAULT_VOICE_ID = "JBFqnCBsd6RMkjVDRZzb"
DEFAULT_OUTPUT_FORMAT = "mp3_44100_128"
DEFAULT_TIMEOUT_S = 60.0


def _media_type(output_format: str) -> str:
    codec = output_format.split("_", 1)[0]
    return {"mp3": "audio/mpeg", "opus": "audio/ogg", "pcm": "audio/pcm", "ulaw": "audio/basic"}.get(
        codec, "application/octet-stream"
    )


@dataclass
class ElevenLabsVoice:
    """A :class:`~rb2.voice.Transcriber` and :class:`~rb2.voice.Synthesizer` over ElevenLabs'
    ``/v1/speech-to-text`` and ``/v1/text-to-speech/{voice_id}``."""

    api_key: str = field(repr=False)
    voice_id: str = DEFAULT_VOICE_ID
    tts_model: str = DEFAULT_TTS_MODEL
    stt_model: str = DEFAULT_STT_MODEL
    output_format: str = DEFAULT_OUTPUT_FORMAT
    base_url: str = DEFAULT_BASE_URL
    timeout_s: float = DEFAULT_TIMEOUT_S
    #: For tests: an ``httpx`` transport to send through instead of the network.
    transport: httpx.AsyncBaseTransport | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not self.api_key or not self.api_key.strip():
            raise ValueError("elevenlabs() needs an API key")
        if not self.base_url.startswith("https://") and not self.base_url.startswith("http://localhost"):
            raise ValueError("base_url must be https (the API key rides on every request)")

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url.rstrip("/"),
            headers={"xi-api-key": self.api_key},
            timeout=self.timeout_s,
            transport=self.transport,
        )

    async def transcribe(self, audio: Audio, *, language: str | None = None) -> str:
        data = {"model_id": self.stt_model}
        if language:
            data["language_code"] = language
        async with self._client() as client:
            answer = await client.post(
                "/v1/speech-to-text",
                data=data,
                files={"file": ("recording", audio.data, audio.media_type)},
            )
        if answer.status_code != 200:
            raise VoiceProviderError(f"ElevenLabs speech-to-text answered {answer.status_code}: {answer.text[:300]}")
        text = answer.json().get("text")
        if not isinstance(text, str):
            raise VoiceProviderError("ElevenLabs speech-to-text answered without text")
        return text

    async def synthesize(self, text: str, *, voice: str | None = None) -> Audio:
        voice_id = quote(voice or self.voice_id, safe="")
        async with self._client() as client:
            answer = await client.post(
                f"/v1/text-to-speech/{voice_id}",
                params={"output_format": self.output_format},
                json={"text": text, "model_id": self.tts_model},
            )
        if answer.status_code != 200:
            raise VoiceProviderError(f"ElevenLabs text-to-speech answered {answer.status_code}: {answer.text[:300]}")
        return Audio(answer.content, _media_type(self.output_format))


def elevenlabs(
    *,
    api_key: str | None = None,
    voice_id: str = DEFAULT_VOICE_ID,
    tts_model: str = DEFAULT_TTS_MODEL,
    stt_model: str = DEFAULT_STT_MODEL,
    output_format: str = DEFAULT_OUTPUT_FORMAT,
    base_url: str = DEFAULT_BASE_URL,
) -> ElevenLabsVoice:
    """ElevenLabs, configured in code; ``api_key`` falls back to ``ELEVENLABS_API_KEY``."""
    return ElevenLabsVoice(
        api_key=api_key or os.environ.get("ELEVENLABS_API_KEY", ""),
        voice_id=voice_id,
        tts_model=tts_model,
        stt_model=stt_model,
        output_format=output_format,
        base_url=base_url,
    )


def provider_from_env() -> ElevenLabsVoice | None:
    """The ``rb2.voice.providers`` entry point: ElevenLabs where ``ELEVENLABS_API_KEY`` is set, else
    ``None``."""
    key = os.environ.get("ELEVENLABS_API_KEY", "").strip()
    if not key:
        return None
    return ElevenLabsVoice(
        api_key=key,
        voice_id=os.environ.get("ELEVENLABS_VOICE_ID") or DEFAULT_VOICE_ID,
        tts_model=os.environ.get("ELEVENLABS_TTS_MODEL") or DEFAULT_TTS_MODEL,
        stt_model=os.environ.get("ELEVENLABS_STT_MODEL") or DEFAULT_STT_MODEL,
        base_url=os.environ.get("ELEVENLABS_BASE_URL") or DEFAULT_BASE_URL,
    )


__all__ = ["ElevenLabsVoice", "elevenlabs", "provider_from_env"]
