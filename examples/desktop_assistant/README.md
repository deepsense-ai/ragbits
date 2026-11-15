# Desk Buddy — the desktop channel

A Pydantic AI assistant one hotkey away on your desktop. Hold **Ctrl+Shift+Space** anywhere and say
your question, or tap it and type: your pet comes up in the bottom-right corner of the screen and
answers — out loud when voice is on. The same agent is on the web chat too, with one memory per
conversation whichever way you reach it; a reply with more than text opens the app's sidebar on it.

| What | Where it is set |
| --- | --- |
| The desktop channel — what the app boots on, and `/api/desktop/agui` | `app.add_channel(desktop(title=..., hotkey=..., agent=...))` in `server.py` |
| Voice — Voxtral, ElevenLabs, or Voxtral's ears with an ElevenLabs voice | `voice_providers()` in `server.py`, from `MISTRAL_API_KEY` / `ELEVENLABS_API_KEY` |
| The pet in the corner | `rb2-pets`, installed in the workspace — each person's pick from the web chat |
| The agent — short, plain answers for a small card and a speaker | `agent.py` |

See [ADR 0263](../../docs/adr/0263-the-desktop-channel-is-a-native-app-over-its-own-agui-route.md),
[ADR 0264](../../docs/adr/0264-voice-is-an-extension-with-transcriber-and-synthesizer-providers.md)
and [ADR 0273](../../docs/adr/0273-the-desktop-app-starts-hidden-signs-in-itself-and-opens-a-sidebar-for-rich-replies.md).

## Run it

```bash
mise run examples:desktop-assistant
```

That serves the agent on :8100 and starts the desktop app pointed at it. The app starts hidden: **hold**
the hotkey to talk (let go to send), **tap** it to type, tap again or press **Esc** to hide it. Put the
keys in `.env` at the repo root:

```bash
OPENAI_API_KEY=...          # or PYDANTIC_AI_MODEL=<provider>:<model> and its key; `test` runs offline
MISTRAL_API_KEY=...         # optional — Voxtral transcription and speech
ELEVENLABS_API_KEY=...      # optional — ElevenLabs; with both, Voxtral listens and ElevenLabs speaks
```

With neither voice key the app is text-only: the 🎤 button is not shown.

By hand, in two terminals:

```bash
RAGBITS_AUTH_DISABLED=1 uv run examples/desktop_assistant/server.py
cargo run --release --manifest-path channels/rb2-desktop/app/Cargo.toml -- --server http://localhost:8100
```

The default build needs ALSA's headers (`libasound2-dev`) for voice on Linux;
`--no-default-features` builds the app text-only. Both builds have a native sidebar.
Sign-in and interactive web content open in the system browser. On Linux the app runs on X11 (through XWayland under Wayland).
Without `--server` the app's first start is its setup screen; `--setup` opens it any time.

## Things to try

- **Pet or symbol.** Pick another pet — in the web chat (`cd channels/web && npm run dev:chat`, then
  http://localhost:5173), or with `curl -X PUT localhost:8100/api/pets -H 'Content-Type: application/json'
  -d '{"selected": "whale", "enabled": true}'` once the whale is unlocked — then call the desktop figure
  up again: it follows. `"enabled": false` hides the pet and the corner shows the symbol, as it does
  when the server runs with `RAGBITS_DISABLE_EXTENSIONS=pets`; give the app
  `--symbol-image path/to/logo.png` to make that symbol your logo.
- **Your own hotkey.** `--hotkey Alt+Space`, or `hotkey = "Alt+Space"` in the app's `config.toml` — the
  person's setting wins over the server's suggestion.
- **Which channel.** `user_context.channel_id` is `desktop` for a turn from the app and `web` for one
  from the chat UI; register `app.agent(name="desk-buddy", channel="desktop", handler=...)` to answer
  the desktop differently.

## Sign-in

`RAGBITS_AUTH_DISABLED=1` serves every request as the dev user — for this demo only. Against a
deployment with sign-in that serves `auth(authorization_server=True)`, **Sign in…** on the app's setup
screen does it: the deployment's own sign-in and consent page, inside the app. Otherwise give the app a
token the deployment recognises — on the setup screen, `token = "..."` in its `config.toml`, or
`RAGBITS_DESKTOP_TOKEN`. The app refuses to send one to a plaintext server that is not localhost.

`tests/test_example_desktop_assistant.py` boots this example offline and checks what the app boots
on, a turn through the desktop route, and the voice choice for each set of keys.
