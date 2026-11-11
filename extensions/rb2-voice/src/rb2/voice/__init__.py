"""Speech in and out for the ragbits serving layer (ADR 0264).

Two routes and an announcement: ``POST /api/voice/transcriptions`` turns a recording into text,
``POST /api/voice/speech`` turns text into audio, and ``features.voice`` tells a client which of the
two this server offers. Neither route starts a turn — a channel that takes a spoken message
transcribes it here and sends the text as any other message, and speaks the reply it already has.
Nothing is stored: a recording and the audio made from a reply live for one request.

The vendor call is a **voice provider**'s (ADR 0260's *provider* kind): an object with
``transcribe`` (a :class:`Transcriber`), ``synthesize`` (a :class:`Synthesizer`), or both. An
application hands them to :func:`voice`; with none handed over, the installed providers configure
themselves from the environment under the ``rb2.voice.providers`` entry-point group, and with
none configured there either the feature is installed but inert.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from importlib.metadata import entry_points
from typing import Any, Protocol, runtime_checkable

from rb2.ext import Extension, Server, inert

logger = logging.getLogger("serve")

EXTENSION_ID = "voice"

#: Where an installed provider declares its from-the-environment factory: a zero-argument callable
#: answering the provider, or ``None`` when its credentials are not set here (ADR 0260, ADR 0264).
PROVIDERS_ENTRY_POINT = "rb2.voice.providers"

DEFAULT_MAX_AUDIO_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_TEXT_CHARS = 5_000
DEFAULT_REQUESTS_PER_HOUR = 240


@dataclass(frozen=True)
class Audio:
    """One recording or one spoken reply: the bytes and what they are (``audio/wav``,
    ``audio/mpeg``, …)."""

    data: bytes
    media_type: str


class VoiceProviderError(Exception):
    """The provider could not do what was asked. ``str(exc)`` is logged, never sent to the client —
    a vendor's error quotes request ids and sometimes the account."""


@runtime_checkable
class Transcriber(Protocol):
    """Speech to text: what a person said in ``audio``. ``language`` is an ISO 639-1 hint, or
    ``None`` for the provider to detect."""

    async def transcribe(self, audio: Audio, *, language: str | None = None) -> str: ...


@runtime_checkable
class Synthesizer(Protocol):
    """Text to speech: ``text`` spoken in ``voice`` — the provider's voice id, or ``None`` for the
    voice it was configured with."""

    async def synthesize(self, text: str, *, voice: str | None = None) -> Audio: ...


@dataclass(frozen=True)
class VoiceState:
    """What the lifespan yields and the routes read (ADR 0256)."""

    transcriber: Transcriber | None
    synthesizer: Synthesizer | None


def _int_env(name: str, default: int, *, minimum: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from None
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}, got {value}")
    return value


def max_audio_bytes() -> int:
    """The largest recording ``/api/voice/transcriptions`` reads (``RAGBITS_VOICE_MAX_AUDIO_BYTES``)."""
    return _int_env("RAGBITS_VOICE_MAX_AUDIO_BYTES", DEFAULT_MAX_AUDIO_BYTES, minimum=1)


def max_text_chars() -> int:
    """The longest text ``/api/voice/speech`` speaks (``RAGBITS_VOICE_MAX_TEXT_CHARS``)."""
    return _int_env("RAGBITS_VOICE_MAX_TEXT_CHARS", DEFAULT_MAX_TEXT_CHARS, minimum=1)


def requests_per_hour() -> int:
    """One person's voice requests per hour, both routes together (``RAGBITS_VOICE_REQUESTS_PER_HOUR``,
    ``0`` disables). Each is a paid vendor call."""
    from rb2.ext.config import hourly_cap

    return hourly_cap("RAGBITS_VOICE_REQUESTS_PER_HOUR", DEFAULT_REQUESTS_PER_HOUR)


def installed_providers_from_env() -> dict[str, Any]:
    """Every installed provider its environment configures, by entry-point name. One installed but
    not configured answers ``None`` and is left out."""
    found: dict[str, Any] = {}
    for entry in sorted(entry_points(group=PROVIDERS_ENTRY_POINT), key=lambda e: e.name):
        provider = entry.load()()
        if provider is not None:
            found[entry.name] = provider
    return found


def _pick(providers: dict[str, Any], kind: type, variable: str) -> Any | None:
    """The provider ``variable`` names, or the first (by name) that can do ``kind``."""
    named = os.environ.get(variable, "").strip()
    if named:
        chosen = providers.get(named)
        if chosen is None:
            raise ValueError(f"{variable}={named!r} names no configured voice provider (have: {sorted(providers)})")
        if not isinstance(chosen, kind):
            raise ValueError(f"{variable}={named!r} names a provider that is not a {kind.__name__}")
        return chosen
    return next((provider for provider in providers.values() if isinstance(provider, kind)), None)


def voice(
    *,
    provider: Transcriber | Synthesizer | None = None,
    transcriber: Transcriber | None = None,
    synthesizer: Synthesizer | None = None,
) -> Extension:
    """Speech in and out through the providers given: ``provider`` for whichever directions it can
    do, ``transcriber`` / ``synthesizer`` for one direction each (and over ``provider``'s). A
    direction left empty is not offered."""
    if provider is not None:
        if not isinstance(provider, (Transcriber, Synthesizer)):
            raise TypeError(f"{type(provider).__name__} is neither a Transcriber nor a Synthesizer")
        if transcriber is None and isinstance(provider, Transcriber):
            transcriber = provider
        if synthesizer is None and isinstance(provider, Synthesizer):
            synthesizer = provider
    if transcriber is not None and not isinstance(transcriber, Transcriber):
        raise TypeError(f"transcriber {type(transcriber).__name__} has no transcribe()")
    if synthesizer is not None and not isinstance(synthesizer, Synthesizer):
        raise TypeError(f"synthesizer {type(synthesizer).__name__} has no synthesize()")
    if transcriber is None and synthesizer is None:
        raise ValueError("voice() needs a provider that can transcribe or synthesize")
    return _build(VoiceState(transcriber=transcriber, synthesizer=synthesizer))


def extension() -> Extension:
    """The entry point's answer: the providers the environment configures, or an inert ``voice``."""
    providers = installed_providers_from_env()
    transcriber = _pick(providers, Transcriber, "RAGBITS_VOICE_TRANSCRIBER")
    synthesizer = _pick(providers, Synthesizer, "RAGBITS_VOICE_SYNTHESIZER")
    if transcriber is None and synthesizer is None:
        return inert(EXTENSION_ID)
    return _build(VoiceState(transcriber=transcriber, synthesizer=synthesizer))


def _build(state: VoiceState) -> Extension:
    from contextlib import asynccontextmanager

    from .router import build_router

    def _config() -> dict:
        # Served in the public /api/config: capabilities and limits, never which vendor or key.
        return {
            "enabled": True,
            "transcribe": state.transcriber is not None,
            "speak": state.synthesizer is not None,
            "max_audio_bytes": max_audio_bytes(),
            "max_text_chars": max_text_chars(),
        }

    @asynccontextmanager
    async def _lifespan(_ctx: Any):
        yield state

    return Extension(
        EXTENSION_ID,
        server=Server(routers=[build_router()], config=_config, lifespan=_lifespan),
    )


#: A provider's from-the-environment factory, as ``rb2.voice.providers`` declares it.
ProviderFactory = Callable[[], "Transcriber | Synthesizer | None"]

__all__ = [
    "EXTENSION_ID",
    "PROVIDERS_ENTRY_POINT",
    "Audio",
    "ProviderFactory",
    "Synthesizer",
    "Transcriber",
    "VoiceProviderError",
    "VoiceState",
    "extension",
    "installed_providers_from_env",
    "voice",
]
