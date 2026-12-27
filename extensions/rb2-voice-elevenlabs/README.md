# rb2-voice-elevenlabs

ElevenLabs as a voice provider for [`rb2-voice`](https://ragbits.dev/ext-voice.html): **Scribe** transcribes
(`/v1/speech-to-text`, default model `scribe_v1`) and ElevenLabs TTS speaks
(`/v1/text-to-speech/{voice_id}`, default model `eleven_multilingual_v2`, MP3 44.1 kHz).

```python
from rb2.voice import voice
from rb2.voice_elevenlabs import elevenlabs

app.configure([voice(provider=elevenlabs(voice_id="JBFqnCBsd6RMkjVDRZzb"))])
```

Installed alone it offers itself wherever `ELEVENLABS_API_KEY` is set; `ELEVENLABS_VOICE_ID`,
`ELEVENLABS_TTS_MODEL`, `ELEVENLABS_STT_MODEL` and `ELEVENLABS_BASE_URL` override the defaults.
