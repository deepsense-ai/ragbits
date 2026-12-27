# rb2-voice-mistral

Mistral as a voice provider for [`rb2-voice`](https://ragbits.dev/ext-voice.html): **Voxtral** transcribes
(`/v1/audio/transcriptions`, default model `voxtral-mini-transcribe-3`) and **Voxtral TTS** speaks
(`/v1/audio/speech`, default model `voxtral-mini-tts-3-0`, voice `gb_jane_neutral`).

```python
from rb2.voice import voice
from rb2.voice_mistral import mistral

app.configure([voice(provider=mistral(voice="gb_jane_neutral"))])
```

Installed alone it offers itself wherever `MISTRAL_API_KEY` is set; `MISTRAL_TRANSCRIBE_MODEL`,
`MISTRAL_TTS_MODEL`, `MISTRAL_TTS_VOICE` and `MISTRAL_BASE_URL` override the defaults.
