# ragbits-desktop

The desktop channel for ragbits: a project's agent one hotkey away. Press the hotkey anywhere on your
desktop and your **pet** pops up in the bottom-right corner of the screen with a box to type into —
the pet you chose in the [`pets`](../../extensions/rb2-pets) extension, drawn from the same pixel
frames as in the web widget. Where the server runs no `pets` (or you hid your pet) it is a
**symbol** instead: the project's logo, or a plain badge. Where the server offers voice, hold the
microphone button to speak instead, and hear the reply read back. See [ADR 0263](../../docs/adr/0263-the-desktop-channel-is-a-native-app-over-its-own-agui-route.md).

It has two halves:

| Half | Where | What |
|---|---|---|
| Server | `src/rb2.desktop` (Python, `ragbits-desktop`) | `GET /api/desktop/config`, `POST /api/desktop/agui` (turns stamped `desktop`) and the console description |
| App | `app/` (Rust, `ragbits-desktop` binary) | the global hotkey, the overlay with the pet or symbol, the text box, recording and playback |

## Server

```python
import rb2
from rb2.desktop import desktop
from rb2.voice import voice
from rb2.voice_mistral import mistral

app = (
    rb2.create_app()
    .agent(name="assistant", handler=assistant)
    .add_channel(desktop(title="Travel desk", hotkey="Ctrl+Shift+Space"))
    .configure([voice(provider=mistral())])  # rb2-pets, when installed, supplies the pet
)
```

`desktop(...)` takes suggestions the app boots on — `title`, `hotkey`, `agent` (the agent the app's
turns ask for) and `speak_replies`. The pet is the `pets` extension's and voice is the `voice`
extension's ([`rb2-voice`](../../extensions/rb2-voice/README.md)); the channel only reads whether
each is on, and the app asks `/api/pets` and `/api/voice/*` itself. `add_channel("desktop")` adds
the channel with the defaults.

The console's Channels page lists the channel with a ready-made `config.toml` for the app.

A complete application — the agent, both channels, voice from whichever keys are set, and the pet —
is [`examples/desktop_assistant`](../../examples/desktop_assistant/README.md):
`mise run examples:desktop-assistant` starts it and the app together.

## App

```sh
cd channels/rb2-desktop/app
cargo run --release                    # voice on (needs ALSA headers on Linux: libasound2-dev)
cargo run --release --no-default-features   # text only
```

Settings live in `config.toml` in the app's config directory (`~/.config/ragbits-desktop` on Linux,
`~/Library/Application Support/ai.ragbits.ragbits-desktop` on macOS, `%APPDATA%\ragbits\ragbits-desktop\config`
on Windows), and every key can be overridden with `RAGBITS_DESKTOP_<KEY>` or a `--<key>` flag:

```toml
server = "https://assistant.example.com"
token = ""                 # Authorization: Bearer <token>, for a deployment with sign-in
hotkey = "Ctrl+Shift+Space" # unset: the server's suggestion
symbol_image = "/path/to/logo.png"  # shown where there is no pet; unset: a plain badge
voice = true               # use voice where the server offers it
speak_replies = true       # read replies aloud
```

In the overlay: **Enter** sends, **Esc** hides it, the hotkey toggles it; with voice on, hold the
🎤 button to record and release it to send what you said. The reply streams into the card and, with
`speak_replies`, is read aloud. The conversation continues until you press **New**.

Platform notes: the hotkey is a system-wide grab (`global-hotkey`) — on Linux it needs an X11 session
(or XWayland); a pure Wayland session does not allow global grabs. The overlay is a transparent
window, so on Linux it needs a compositor.
