"""Mistral as a voice provider for ``rb2-voice`` (ADR 0264): Voxtral transcribes, Voxtral TTS speaks.

    from rb2.voice import voice
    from rb2.voice_mistral import mistral

    app.configure([voice(provider=mistral(api_key=...))])

Installed alone it configures itself from ``MISTRAL_API_KEY`` (and, optionally,
``MISTRAL_TRANSCRIBE_MODEL``, ``MISTRAL_TTS_MODEL``, ``MISTRAL_TTS_VOICE``, ``MISTRAL_BASE_URL``).
"""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass, field

import httpx
from rb2.voice import Audio, VoiceProviderError

DEFAULT_BASE_URL = "https://api.mistral.ai"
DEFAULT_TRANSCRIBE_MODEL = "voxtral-mini-transcribe-3"
DEFAULT_TTS_MODEL = "voxtral-mini-tts-3-0"
#: A preset voice slug; a voice saved in the workspace is named by its id the same way.
DEFAULT_TTS_VOICE = "gb_jane_neutral"
DEFAULT_TIMEOUT_S = 60.0

#: ``response_format`` → the media type the bytes are served as.
_FORMATS = {"mp3": "audio/mpeg", "wav": "audio/wav", "flac": "audio/flac", "opus": "audio/ogg"}
#: A recording's media type → the file name the multipart upload gives it (the API reads the suffix).
_SUFFIXES = {
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/ogg": "ogg",
    "audio/webm": "webm",
    "audio/flac": "flac",
    "audio/mp4": "m4a",
    "audio/m4a": "m4a",
}


@dataclass
class MistralVoice:
    """A :class:`~rb2.voice.Transcriber` and :class:`~rb2.voice.Synthesizer` over Mistral's
    ``/v1/audio/transcriptions`` and ``/v1/audio/speech``."""

    api_key: str = field(repr=False)
    transcribe_model: str = DEFAULT_TRANSCRIBE_MODEL
    tts_model: str = DEFAULT_TTS_MODEL
    voice: str = DEFAULT_TTS_VOICE
    response_format: str = "mp3"
    base_url: str = DEFAULT_BASE_URL
    timeout_s: float = DEFAULT_TIMEOUT_S
    #: For tests: an ``httpx`` transport to send through instead of the network.
    transport: httpx.AsyncBaseTransport | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not self.api_key or not self.api_key.strip():
            raise ValueError("mistral() needs an API key")
        if self.response_format not in _FORMATS:
            raise ValueError(f"response_format must be one of {sorted(_FORMATS)}")
        if not self.base_url.startswith("https://") and not self.base_url.startswith("http://localhost"):
            raise ValueError("base_url must be https (the API key rides on every request)")

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {self.api_key}"},
            timeout=self.timeout_s,
            transport=self.transport,
        )

    async def transcribe(self, audio: Audio, *, language: str | None = None) -> str:
        suffix = _SUFFIXES.get(audio.media_type, "wav")
        data = {"model": self.transcribe_model}
        if language:
            data["language"] = language
        async with self._client() as client:
            answer = await client.post(
                "/v1/audio/transcriptions",
                data=data,
                files={"file": (f"recording.{suffix}", audio.data, audio.media_type)},
            )
        if answer.status_code != 200:
            raise VoiceProviderError(f"Mistral transcription answered {answer.status_code}: {answer.text[:300]}")
        text = answer.json().get("text")
        if not isinstance(text, str):
            raise VoiceProviderError("Mistral transcription answered without text")
        return text

    async def synthesize(self, text: str, *, voice: str | None = None) -> Audio:
        async with self._client() as client:
            answer = await client.post(
                "/v1/audio/speech",
                json={
                    "model": self.tts_model,
                    "input": text,
                    "voice_id": voice or self.voice,
                    "response_format": self.response_format,
                },
            )
        if answer.status_code != 200:
            raise VoiceProviderError(f"Mistral speech answered {answer.status_code}: {answer.text[:300]}")
        encoded = answer.json().get("audio_data")
        if not isinstance(encoded, str):
            raise VoiceProviderError("Mistral speech answered without audio_data")
        return Audio(base64.b64decode(encoded), _FORMATS[self.response_format])


def mistral(
    *,
    api_key: str | None = None,
    transcribe_model: str = DEFAULT_TRANSCRIBE_MODEL,
    tts_model: str = DEFAULT_TTS_MODEL,
    voice: str = DEFAULT_TTS_VOICE,
    response_format: str = "mp3",
    base_url: str = DEFAULT_BASE_URL,
) -> MistralVoice:
    """Mistral, configured in code; ``api_key`` falls back to ``MISTRAL_API_KEY``."""
    key = api_key or os.environ.get("MISTRAL_API_KEY", "")
    return MistralVoice(
        api_key=key,
        transcribe_model=transcribe_model,
        tts_model=tts_model,
        voice=voice,
        response_format=response_format,
        base_url=base_url,
    )


def provider_from_env() -> MistralVoice | None:
    """The ``rb2.voice.providers`` entry point: Mistral where ``MISTRAL_API_KEY`` is set, else ``None``."""
    key = os.environ.get("MISTRAL_API_KEY", "").strip()
    if not key:
        return None
    return MistralVoice(
        api_key=key,
        transcribe_model=os.environ.get("MISTRAL_TRANSCRIBE_MODEL") or DEFAULT_TRANSCRIBE_MODEL,
        tts_model=os.environ.get("MISTRAL_TTS_MODEL") or DEFAULT_TTS_MODEL,
        voice=os.environ.get("MISTRAL_TTS_VOICE") or DEFAULT_TTS_VOICE,
        base_url=os.environ.get("MISTRAL_BASE_URL") or DEFAULT_BASE_URL,
    )


__all__ = ["MistralVoice", "mistral", "provider_from_env"]
