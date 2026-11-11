# ragbits-desktop

The desktop channel for ragbits: a project's agent one hotkey away. The app stays hidden until you
press the hotkey anywhere on your desktop; then your **pet** comes up in the bottom-right corner of
the screen. **Hold** the hotkey to talk where the server offers voice — let go and what you said is
sent, and the reply is read back — or **tap** it to type. The pet is the one you chose in the
[`pets`](../../extensions/rb2-pets) extension, drawn from the same pixel frames as in the web
widget; where the server runs no `pets` (or you hid your pet) it is a **symbol**: the project's logo,
or a plain badge. A reply with more than text — an image, an artifact, sources, a plan, a
confirmation to click — opens the **sidebar** on the conversation, rendered by the web channel. See
[ADR 0263](../../docs/adr/0263-the-desktop-channel-is-a-native-app-over-its-own-agui-route.md) and
[ADR 0268](../../docs/adr/0268-the-desktop-app-starts-hidden-signs-in-itself-and-opens-a-sidebar-for-rich-replies.md).

It has two halves:

| Half | Where | What |
|---|---|---|
| Server | `src/rb2.desktop` (Python, `ragbits-desktop`) | `GET /api/desktop/config`, `POST /api/desktop/agui` (turns stamped `desktop`) and the console description |
| App | `app/` (Rust, `ragbits-desktop` binary) | the setup screen and sign-in, the global hotkey, the pad with the pet or symbol, recording and playback, the sidebar |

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

For the app to sign people in, serve the project as an OAuth authorization server —
`auth(authorization_server=True)` ([ADR 0267](../../docs/adr/0267-the-project-is-an-oauth-authorization-server-for-the-clients-a-person-connects.md)).
For the sidebar, add the web channel too: the sidebar shows its `/conversation/<id>`.

A complete application — the agent, both channels, voice from whichever keys are set, and the pet —
is [`examples/desktop_assistant`](../../examples/desktop_assistant/README.md):
`mise run examples:desktop-assistant` starts it and the app together.

## App

```sh
cd channels/rb2-desktop/app
cargo run --release                          # voice and the sidebar
cargo run --release --no-default-features    # text only, no webview: rich replies open the browser
```

On Linux, voice needs ALSA's headers (`libasound2-dev`) and the sidebar WebKitGTK's
(`libwebkit2gtk-4.1-dev`, `libgtk-3-dev`).

**The first start opens the setup screen**: the server's address, **Sign in…** (the server's own
sign-in and consent page, inside the app; *Use my browser* where your identity provider refuses
embedded pages) or a pasted token where the server has no sign-in, the hotkey (press the keys you
want), your pet, and voice. **Save and start** writes `config.toml`; the pad shows once, then waits
for the hotkey. ⚙ on the pad, or `--setup`, opens the screen again.

Settings live in `config.toml` in the app's config directory (`~/.config/ragbits-desktop` on Linux,
`~/Library/Application Support/ai.ragbits.ragbits-desktop` on macOS, `%APPDATA%\ragbits\ragbits-desktop\config`
on Windows), and every key can be overridden with `RAGBITS_DESKTOP_<KEY>` or a `--<key>` flag:

```toml
server = "https://assistant.example.com"
token = ""                 # a pasted token (Authorization: Bearer); empty when you signed in
hotkey = "Ctrl+Shift+Space" # unset: the server's suggestion
symbol_image = "/path/to/logo.png"  # shown where there is no pet; unset: a plain badge
voice = true               # use voice where the server offers it
speak_replies = true       # read replies aloud
```

Signing in leaves `credentials.json` beside it, readable only by you: the app's registration, an
access token for the server's `/api` and the refresh token that renews it. Sign out on the setup
screen deletes it.

The hotkey: **hold** it to talk (with voice on) — recording starts as you press and is sent when you
let go, and the pad does not take the keyboard from what you are doing; **tap** it to type — the pad
shows with the text box focused; tap again, press **Esc** or ✕ to hide it. With voice on you can
also hold the 🎤 button. The reply streams into the card and, with `speak_replies`, is read aloud;
when it holds more than text the sidebar opens up the right edge of the screen (◧ opens and closes
it). The conversation continues until you press **New**.

Platform notes: on Linux the app is an X11 client — under Wayland it runs through XWayland
(`DISPLAY` must be set), because a Wayland client can neither place its window in the corner nor grab
a global hotkey. The pad is a transparent window, so it needs a compositor.
