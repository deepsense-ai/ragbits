"""The ``/api/voice`` routes (ADR 0264). Built per app, so each server holds its own request window."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from rb2.ext import Principal
from rb2.ext.http import ExtensionState, FixedWindowLimit, enforce_cap, get_principal, principal_key

from . import EXTENSION_ID, Audio, VoiceState, max_audio_bytes, max_text_chars, requests_per_hour

logger = logging.getLogger("serve")

#: What a recording may be. ``application/octet-stream`` is not one: the provider needs the format.
_AUDIO_PREFIX = "audio/"
_LANGUAGE_MAX_CHARS = 16
_VOICE_MAX_CHARS = 128


class SpeechRequest(BaseModel):
    """Text to speak. ``extra="forbid"``: nothing else rides in."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1)
    voice: str | None = Field(default=None, max_length=_VOICE_MAX_CHARS)


def build_router() -> APIRouter:
    router = APIRouter()
    window = FixedWindowLimit(requests_per_hour)

    def spend(principal: Principal) -> None:
        enforce_cap(window, principal_key(principal), detail="too many voice requests recently; try again later")

    @router.post("/api/voice/transcriptions")
    async def transcribe(
        request: Request,
        language: str | None = None,
        principal: Principal = Depends(get_principal),
        state: VoiceState = ExtensionState(EXTENSION_ID),
    ) -> dict:
        """What was said in the recording in the body (``Content-Type: audio/...``). Answers
        ``{"text": ...}``; 404 when this server transcribes nothing."""
        if state.transcriber is None:
            raise HTTPException(status_code=404, detail="this server does not transcribe speech")
        media_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if not media_type.startswith(_AUDIO_PREFIX):
            raise HTTPException(status_code=415, detail="send the recording as audio/*")
        if language is not None and (not language.isalpha() or len(language) > _LANGUAGE_MAX_CHARS):
            raise HTTPException(status_code=422, detail="language is an ISO 639-1 code")
        spend(principal)
        limit = max_audio_bytes()
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > limit:
                raise HTTPException(status_code=413, detail="recording too large")
        if not body:
            raise HTTPException(status_code=422, detail="the recording is empty")
        try:
            text = await state.transcriber.transcribe(Audio(bytes(body), media_type), language=language)
        except Exception:
            logger.exception("voice: transcription failed for %s", principal_key(principal))
            raise HTTPException(status_code=502, detail="the speech service could not transcribe that") from None
        return {"text": text.strip()}

    @router.post("/api/voice/speech")
    async def speak(
        body: SpeechRequest,
        principal: Principal = Depends(get_principal),
        state: VoiceState = ExtensionState(EXTENSION_ID),
    ) -> Response:
        """``text`` spoken aloud, as the provider's audio bytes; 404 when this server speaks nothing."""
        if state.synthesizer is None:
            raise HTTPException(status_code=404, detail="this server does not speak replies")
        if len(body.text) > max_text_chars():
            raise HTTPException(status_code=413, detail="text too long to speak")
        spend(principal)
        try:
            audio = await state.synthesizer.synthesize(body.text, voice=body.voice)
        except Exception:
            logger.exception("voice: synthesis failed for %s", principal_key(principal))
            raise HTTPException(status_code=502, detail="the speech service could not speak that") from None
        return Response(content=audio.data, media_type=audio.media_type, headers={"Cache-Control": "no-store"})

    return router
