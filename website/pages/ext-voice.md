---
title: voice
head_title: voice · ragbits v2 extensions
eyebrow: Extension
lede: Speech in and out: one route turns a recording into text, another turns a reply into audio, each through a voice provider you choose.
meta:
  - Package <code>rb2-voice</code>, with the providers <code>rb2-voice-mistral</code>, <code>rb2-voice-elevenlabs</code> and <code>rb2-voice-voxtype</code>
  - Shows up in the desktop app and the API
---

## Use case {#use-case}

**Talk to the helpdesk.** A warehouse worker with full hands holds a key, asks about an order, and hears the answer.
{: .uc }

Acme Helpdesk is the support agent every extension page uses as its example. With voice on, the desktop app records the question, the server transcribes it, the text goes to the agent as an ordinary message, and the reply is read back. The agent function does not change: it never sees audio.

## Set it up {#set-it-up}

```bash
uv add rb2-voice rb2-voice-mistral rb2-voice-elevenlabs   # the extension, and the providers you want
```

Voice stays off until it has a voice provider: the object that makes the vendor call. Installed with none, it serves no routes. You give it one in either of two ways: pass it to `voice(...)` in `app.configure([...])`, or install a provider package and set its API key, with nothing in code.

Voxtral (Mistral), ElevenLabs and VoxType ship as packages. One provider can do both directions, or you can split them: a transcriber for speech to text, a synthesizer for text to speech.

```python title="server.py"
from rb2.voice import voice
from rb2.voice_elevenlabs import elevenlabs
from rb2.voice_mistral import mistral

app.configure(
    [
        voice(
            transcriber=mistral(), synthesizer=elevenlabs(voice_id="...")
        ),  # keys from MISTRAL_API_KEY and ELEVENLABS_API_KEY
    ]
)
```

Any class with a `transcribe` method, a `synthesize` method, or both is a provider. The example app runs offline, so it uses one of its own: every recording reads as the same sentence, and every reply is half a second of silence.

```python title="server.py"
import wave
from io import BytesIO

from rb2.voice import Audio, voice


class SilentVoice:
    async def transcribe(self, audio: Audio, *, language: str | None = None) -> str:
        return "Where is my order A-10432?"

    async def synthesize(self, text: str, *, voice: str | None = None) -> Audio:
        out = BytesIO()
        with wave.open(out, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(8000)
            wav.writeframes(b"\x00\x00" * 4000)
        return Audio(data=out.getvalue(), media_type="audio/wav")


app.configure([voice(provider=SilentVoice())])
```

To configure nothing in code, leave `voice` out of the list and set `MISTRAL_API_KEY` or `ELEVENLABS_API_KEY`. Each installed provider package turns itself on where its key is set.

VoxType transcribes on the server's own machine with no vendor call and no key. Install the `voxtype` CLI and its model there, add `rb2-voice-voxtype`, and pass `voice(transcriber=voxtype())` (`from rb2.voice_voxtype import voxtype`), or set `RAGBITS_VOICE_VOXTYPE=1` and `RAGBITS_VOICE_TRANSCRIBER=voxtype` to configure it from the environment. It takes PCM16 WAV, gives each recording 90 seconds, and does not speak: pair it with a synthesizer for spoken replies. The [desktop app](channel-desktop.html) can instead run VoxType on the person's own computer, so that only text reaches the server.

## What people see {#what-people-see}

<figure class="diagram"><svg viewBox="0 0 760 210" role="img" aria-label="Voice flow: the desktop app records speech and posts it to /api/voice/transcriptions, where the transcriber turns it into text; the text is an ordinary turn; the reply is posted to /api/voice/speech, where the synthesizer turns it into audio that the app plays.">
  <defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path class="arrowhead" d="M0,0 L10,5 L0,10 z"/></marker></defs>
  <rect class="box" x="10" y="70" width="140" height="70" rx="10"/><text class="t" x="80" y="100" text-anchor="middle">Desktop app</text><text class="s" x="80" y="120" text-anchor="middle">hold to talk · play</text>
  <rect class="box hot" x="215" y="16" width="230" height="64" rx="10"/><text class="m" x="330" y="40" text-anchor="middle">POST /api/voice/transcriptions</text><text class="s" x="330" y="62" text-anchor="middle">Transcriber · Voxtral or Scribe</text>
  <rect class="box" x="510" y="70" width="240" height="70" rx="10"/><text class="t" x="630" y="100" text-anchor="middle">A turn of the agent</text><text class="s" x="630" y="120" text-anchor="middle">the text, like any typed message</text>
  <rect class="box hot" x="215" y="130" width="230" height="64" rx="10"/><text class="m" x="330" y="154" text-anchor="middle">POST /api/voice/speech</text><text class="s" x="330" y="176" text-anchor="middle">Synthesizer · Voxtral TTS or ElevenLabs</text>
  <path class="wire" d="M150,90 C185,90 185,48 213,48"/><text class="s" x="160" y="62">audio</text>
  <path class="wire" d="M445,48 C480,48 480,95 508,95"/><text class="s" x="462" y="62">text</text>
  <path class="wire" d="M508,118 C480,118 480,162 447,162"/><text class="s" x="462" y="152">reply</text>
  <path class="wire" d="M213,162 C185,162 185,122 152,122"/><text class="s" x="160" y="152">audio</text>
</svg><figcaption>The desktop app is the client that uses voice today. Between the two routes, the text is a turn like any typed message.</figcaption></figure>

- **In the desktop app:** hold the hotkey, or the microphone button, to talk. The recording is sent when you let go. With `speak_replies` on in the app's settings, the reply is read aloud.
- **In the web chat:** nothing. It has no microphone yet.
- **In the API:** any client of your own can call the two routes. `features.voice` in `/api/config` tells it whether this server transcribes, speaks, or both, and the size limits.

## Options {#options}

| Option | Default | What it does |
| --- | --- | --- |
| `provider` | `None` | One provider for every direction it can do: transcribing, speaking, or both. |
| `transcriber` | `None` | The provider for speech to text. Takes precedence over `provider` for that direction. |
| `synthesizer` | `None` | The provider for text to speech. Takes precedence over `provider` for that direction. |

`voice()` needs at least one of the three. A direction left empty is not offered. The caps and the provider keys are environment variables:

<div class="table"><table>
<thead><tr><th>Variable</th><th>Default</th><th>What it does</th></tr></thead>
<tbody>
<tr><td><code>RAGBITS_VOICE_MAX_AUDIO_BYTES</code></td><td>10485760 (10 MB)</td><td>The largest recording the server reads. A larger one is answered 413.</td></tr>
<tr><td><code>RAGBITS_VOICE_MAX_TEXT_CHARS</code></td><td>5,000</td><td>The longest text the server speaks. A longer one is answered 413.</td></tr>
<tr><td><code>RAGBITS_VOICE_REQUESTS_PER_HOUR</code></td><td>240</td><td>One person's voice requests per hour, both routes together. Each is a paid vendor call. Over the cap is answered 429; <code>0</code> removes the cap.</td></tr>
<tr><td><code>MISTRAL_API_KEY</code></td><td>unset</td><td class="wrap-code">The key <code>mistral()</code> reads, and what turns <code>rb2-voice-mistral</code> on with nothing in code. <code>MISTRAL_TRANSCRIBE_MODEL</code>, <code>MISTRAL_TTS_MODEL</code>, <code>MISTRAL_TTS_VOICE</code> and <code>MISTRAL_BASE_URL</code> then override its defaults (<code>voxtral-mini-transcribe-3</code>, <code>voxtral-mini-tts-3-0</code>, the voice <code>gb_jane_neutral</code>).</td></tr>
<tr><td><code>ELEVENLABS_API_KEY</code></td><td>unset</td><td class="wrap-code">The same for <code>rb2-voice-elevenlabs</code>. <code>ELEVENLABS_VOICE_ID</code>, <code>ELEVENLABS_TTS_MODEL</code>, <code>ELEVENLABS_STT_MODEL</code> and <code>ELEVENLABS_BASE_URL</code> override its defaults (<code>eleven_multilingual_v2</code> to speak, <code>scribe_v1</code> to transcribe).</td></tr>
<tr><td><code>RAGBITS_VOICE_TRANSCRIBER</code><br><code>RAGBITS_VOICE_SYNTHESIZER</code></td><td>first by name</td><td>Which provider does each direction when the environment configures more than one: <code>mistral</code>, <code>elevenlabs</code> or, for transcribing, <code>voxtype</code>. Read only when no provider is given in code. With both keys set and neither variable, <code>elevenlabs</code> does both.</td></tr>
<tr><td><code>RAGBITS_VOICE_VOXTYPE</code></td><td>unset</td><td><code>1</code> turns <code>rb2-voice-voxtype</code> on with nothing in code. It transcribes only, so name it with <code>RAGBITS_VOICE_TRANSCRIBER=voxtype</code>.</td></tr>
</tbody></table></div>

## How it works {#how-it-works}

- **Transcribing.** `POST /api/voice/transcriptions` takes the recording as the request body, with a `Content-Type` of `audio/*` and an optional `language` query parameter (an ISO 639-1 code). It answers `{"text": ...}`.
- **Speaking.** `POST /api/voice/speech` takes JSON with `text` and an optional `voice` (the provider's voice id). It answers the audio bytes with the provider's media type.
- **Not part of the turn.** Neither route starts a turn. The client transcribes first, sends the text as any other message, and asks for speech from the reply it already has.
- **Providers.** The extension owns the routes, the caps and the announcement in `/api/config`. The provider owns the vendor call. When it fails, the error is logged on the server and the client gets a 502 with a generic message, never the vendor's text.
- **Nothing is stored.** A recording and the audio made from a reply live for one request. There are no tables, so there is nothing to erase with a conversation or a tenant.
- **When it is off.** With no provider there are no routes, and `features.voice` reads `{"enabled": false}`, so the desktop app offers no voice. With one direction only, the other route answers 404.
- **What an operator can switch.** The three caps, the provider keys, and `RAGBITS_DISABLE_EXTENSIONS=voice`, which removes it at deploy. Wrap the entry in `behind_feature_flag(...)` to let an operator switch it at runtime from the console.

## Related {#related}

- [pets](ext-pets.html): the companion the desktop app shows while you talk.
- [auth](ext-auth.html): who the hourly cap counts a request against.
- [Channels](channels.html): how a message reaches the agent. Voice is not a channel: it hands a channel the text to send.
- [Configure in one place](extensions.html#configure-in-one-place): feature flags and what an operator can switch.
- Source: [`extensions/rb2-voice`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-voice), [`rb2-voice-mistral`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-voice-mistral) [`rb2-voice-elevenlabs`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-voice-elevenlabs) and [`rb2-voice-voxtype`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-voice-voxtype), used in [`examples/extension_tour`](https://github.com/deepsense-ai/ragbits/tree/main/examples/extension_tour).

<div class="next" data-ext-next></div>
