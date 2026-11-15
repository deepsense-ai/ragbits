"""VoxType file transcription. No daemon signals, clipboard writes or simulated keystrokes."""

from __future__ import annotations

import asyncio
import io
import os
import struct
import tempfile
import wave
from dataclasses import dataclass
from pathlib import Path

from rb2.voice import Audio, VoiceProviderError


def wav_16khz(data: bytes) -> bytes:
    """Normalize PCM16 WAV to the mono 16 kHz format VoxType accepts."""
    with wave.open(io.BytesIO(data), "rb") as source:
        if source.getsampwidth() != 2 or source.getcomptype() != "NONE":
            raise ValueError("VoxType needs PCM16 WAV")
        rate, channels = source.getframerate(), source.getnchannels()
        frames = source.readframes(source.getnframes())
    samples = [sum(frame) // channels for frame in struct.iter_unpack("<" + "h" * channels, frames)]
    if not samples:
        raise ValueError("Empty recording")
    converted = bytearray()
    for i in range(len(samples) * 16000 // rate):
        position = i * rate / 16000
        left = int(position)
        a, b = samples[left], samples[min(left + 1, len(samples) - 1)]
        converted.extend(struct.pack("<h", int(a + (b - a) * (position - left))))
    output = io.BytesIO()
    with wave.open(output, "wb") as target:
        target.setnchannels(1)
        target.setsampwidth(2)
        target.setframerate(16000)
        target.writeframes(converted)
    return output.getvalue()


def transcript(output: str) -> str:
    # VoxType 1.0.1 writes these file diagnostics to stdout even with --quiet.
    # Require the complete preamble, so spoken text with a similar prefix is preserved.
    lines = output.strip().splitlines()
    if (
        len(lines) >= 3
        and lines[0].startswith('Loading audio file: "')
        and lines[1].startswith("Audio format: ")
        and lines[2].startswith("Processing ")
    ):
        lines = lines[3:]
    return "\n".join(lines).strip()


@dataclass(frozen=True)
class VoxType:
    executable: str = "voxtype"
    timeout: float = 90

    async def transcribe(self, audio: Audio, *, language: str | None = None) -> str:
        if language:
            raise VoiceProviderError("VoxType language is configured in its own local settings")
        try:
            wav = wav_16khz(audio.data)
        except (ValueError, wave.Error, EOFError) as exc:
            raise VoiceProviderError("VoxType requires a PCM16 WAV recording") from exc
        with tempfile.TemporaryDirectory(prefix="ragbits-voxtype-") as directory:
            path = Path(directory) / "audio.wav"
            path.write_bytes(wav)
            # Files, rather than pipes, bound the memory used by a malfunctioning executable.
            with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
                process = None
                try:
                    process = await asyncio.create_subprocess_exec(
                        self.executable,
                        "--quiet",
                        "--flash-attention",
                        "transcribe",
                        str(path),
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=stdout,
                        stderr=stderr,
                    )
                    await asyncio.wait_for(process.wait(), self.timeout)
                    if process.returncode:
                        raise VoiceProviderError("VoxType transcription failed")
                    stdout.seek(0)
                    text = stdout.read(65537)
                    if len(text) > 65536:
                        raise VoiceProviderError("VoxType transcript exceeded 64 KB")
                    return transcript(text.decode("utf-8"))
                except (OSError, UnicodeError, asyncio.TimeoutError) as exc:
                    raise VoiceProviderError("VoxType transcription unavailable") from exc
                finally:
                    if process is not None and process.returncode is None:
                        process.kill()
                        await process.wait()


def voxtype(*, executable: str = "voxtype", timeout: float = 90) -> VoxType:
    return VoxType(executable, timeout)


def provider_from_env() -> VoxType | None:
    # Explicit opt-in: installing this package on a remote server does not enable local inference.
    if os.environ.get("RAGBITS_VOICE_VOXTYPE", "").lower() not in {"1", "true", "yes"}:
        return None
    return voxtype(executable=os.environ.get("RAGBITS_VOICE_VOXTYPE_EXECUTABLE", "voxtype"))


__all__ = ["VoxType", "voxtype", "provider_from_env"]
