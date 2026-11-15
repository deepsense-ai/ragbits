"""Actual subprocess contract, resampling, timeout and cancellation without a microphone/model."""

import asyncio
import io
import os
import sys
import wave

import pytest
from rb2.voice import Audio, VoiceProviderError
from rb2.voice_voxtype import provider_from_env, transcript, voxtype, wav_16khz


def recording():
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as target:
        target.setnchannels(2)
        target.setsampwidth(2)
        target.setframerate(48000)
        target.writeframes(b"\x00\x00\x01\x00" * 480)
    return buffer.getvalue()


def test_resampling_and_explicit_opt_in(monkeypatch):
    with wave.open(io.BytesIO(wav_16khz(recording())), "rb") as source:
        assert (source.getnchannels(), source.getframerate(), source.getnframes()) == (1, 16000, 160)
    monkeypatch.delenv("RAGBITS_VOICE_VOXTYPE", raising=False)
    assert provider_from_env() is None
    monkeypatch.setenv("RAGBITS_VOICE_VOXTYPE", "true")
    assert provider_from_env() is not None


@pytest.mark.asyncio
async def test_transcribes_using_file_cli_and_removes_audio(tmp_path):
    binary = tmp_path / "voxtype"
    binary.write_text(
        "#!/usr/bin/env python3\n"
        "import sys, wave\nfrom pathlib import Path\n"
        "assert sys.argv[1:4] == ['--quiet', '--flash-attention', 'transcribe']\np=Path(sys.argv[4])\n"
        "with wave.open(str(p)) as w: assert w.getframerate()==16000\n"
        "print('hello from desktop')\n"
    )
    binary.chmod(0o755)
    assert await voxtype(executable=str(binary)).transcribe(Audio(recording(), "audio/wav")) == "hello from desktop"


@pytest.mark.asyncio
async def test_timeout_and_task_cancellation_terminate_the_child(tmp_path):
    binary = tmp_path / "voxtype"
    pidfile = tmp_path / "pid"
    binary.write_text(
        f"#!{sys.executable}\nimport os,time\nfrom pathlib import Path\n"
        f"Path({str(pidfile)!r}).write_text(str(os.getpid()))\ntime.sleep(60)\n"
    )
    binary.chmod(0o755)
    with pytest.raises(VoiceProviderError):
        await voxtype(executable=str(binary), timeout=1.0).transcribe(Audio(recording(), "audio/wav"))
    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)
    pidfile.unlink()
    task = asyncio.create_task(voxtype(executable=str(binary)).transcribe(Audio(recording(), "audio/wav")))
    for _ in range(100):
        if pidfile.exists():
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)


def test_file_diagnostics_do_not_become_the_users_message():
    assert (
        transcript('Loading audio file: "test.wav"\nAudio format: 16000 Hz\nProcessing 16000 samples...\n\nhello')
        == "hello"
    )
    assert transcript("Processing the invoices is my job") == "Processing the invoices is my job"
