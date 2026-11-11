# rb2-voice

Speech in and out for ragbits: `POST /api/voice/transcriptions` turns a recording into text and
`POST /api/voice/speech` turns a reply into audio, each through a **voice provider** (ADR 0264).
The extension owns the routes, the caps and the `features.voice` announcement; the provider owns
the vendor call.

```python
from rb2.voice import voice
from rb2.voice_elevenlabs import elevenlabs
from rb2.voice_mistral import mistral

app.configure([voice(transcriber=mistral(), synthesizer=elevenlabs(voice_id="..."))])
```

`voice(provider=...)` uses one provider for both directions. With nothing configured in code, the
installed providers configure themselves from the environment (`rb2.voice.providers`): set
`MISTRAL_API_KEY` or `ELEVENLABS_API_KEY`, and pick between several with
`RAGBITS_VOICE_TRANSCRIBER` / `RAGBITS_VOICE_SYNTHESIZER` (a provider's entry-point name). With none
configured the feature is installed but inert: `features.voice` is `{"enabled": false}`.

Providers that ship: `rb2-voice-mistral` (Voxtral transcription and Voxtral TTS) and
`rb2-voice-elevenlabs` (Scribe and ElevenLabs TTS). A provider of your own implements
`Transcriber.transcribe` and/or `Synthesizer.synthesize`.

Caps: `RAGBITS_VOICE_MAX_AUDIO_BYTES` (default 10 MB), `RAGBITS_VOICE_MAX_TEXT_CHARS` (default 5000),
`RAGBITS_VOICE_REQUESTS_PER_HOUR` (default 240 per person, `0` disables).
