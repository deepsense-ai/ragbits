# ragbits-desktop

The desktop channel for ragbits: a project's agent one hotkey away. After setup, your pet stays
in the bottom-right corner. **Hold** the hotkey to talk, **tap** it or click the pet to type.
Short answers appear beside the pet; longer text, code and rich content open a native overlay
sidebar. The pet is the one selected in the [`pets`](../../extensions/rb2-pets) extension;
without a selected pet the app shows the project's symbol. Authentication and interactive web
content open in the person's default browser. There is no embedded browser.

It has two halves:

| Half | Where | What |
|---|---|---|
| Server | `src/rb2/desktop` (Python, `rb2-desktop`) | `GET /api/desktop/config`, `POST /api/desktop/agui` (turns stamped `desktop`), `GET /api/desktop/download/<platform>` (the app, set up for this server) and the console description |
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

### Offering the app for download

Tell the channel where each platform's app binary is, and the server hands it out set up for itself:

```python
desktop(
    title="Travel desk",
    downloads={
        "linux": "/opt/ragbits-desktop/ragbits-desktop-linux",  # a path on the server
        "macos": "https://downloads.example.com/ragbits-desktop-macos",  # or an http(s) URL
        "windows": "/opt/ragbits-desktop/ragbits-desktop-windows.exe",
    },
)
```

`GET /api/desktop/download/<platform>` answers `ragbits-desktop-<platform>.zip`: the binary, a
`ragbits-desktop.toml` naming this server (its address, the suggested hotkey, no token) and a short
`README.txt`. The web chat's account row shows **Get the desktop app** to a reader on an offered
platform, and the console's Channels page links each download. The route is public. The zip holds no
credential, and the person signs in from the app's setup screen, which opens on this server.

A path is checked at boot. A URL is fetched once per process, without credentials, so a private
repository's release assets belong in the image as paths. The **Desktop app** workflow
(`.github/workflows/desktop-app.yml`) builds Linux (x86_64), macOS (Apple silicon) and Windows
(x86_64) binaries and attaches them to a release on a `desktop-v<version>` tag.

For the app to sign people in, serve the project as an OAuth authorization server —
`auth(authorization_server=True)` ([ADR 0267](../../docs/adr/0267-the-project-is-an-oauth-authorization-server-for-the-clients-a-person-connects.md)).
Add the web channel too for interactive content opened from the sidebar at `/conversation/<id>`.

A complete application — the agent, both channels, voice from whichever keys are set, and the pet —
is [`examples/desktop_assistant`](../../examples/desktop_assistant/README.md):
`mise run examples:desktop-assistant` starts it and the app together.

## App

```sh
cd channels/rb2-desktop/app
cargo run --release                          # voice and the native sidebar
cargo run --release --no-default-features    # text only, with the native sidebar
```

On Linux, voice needs ALSA's headers (`libasound2-dev`). The sidebar is native; no browser engine
or WebKit packages are required. The Linux app renders with wgpu (Vulkan or EGL) to avoid the
GLX startup path that can abort with `GLXBadWindow` under XWayland; select a backend with
`WGPU_BACKEND=vulkan` or `WGPU_BACKEND=gl`, and set `RUST_LOG=debug` for graphics and window
diagnostics. First start opens setup with the server address already filled
from the download. On a fresh installation, if that server requires sign-in and offers OAuth,
the app opens the default browser automatically. An existing browser session can be reused;
the browser still asks permission to connect this desktop. The download carries no credentials.
The automatic attempt runs once; after cancellation or failure, use **Sign in…** to retry.
Reopening setup, supplying a token, or changing the downloaded server keeps sign-in manual. The loopback callback returns credentials to the app. **Save and start** saves
the choices; the pet remains in the corner. Settings can be reopened from the gear on the pad or `--setup`.

The Linux web download is a single `.run` installer: run `sh ragbits-desktop-linux.run`. It carries
the app and settings and installs for the current user. The portable ZIP remains available at
`/api/desktop/download/linux`; other platforms use their ZIP bundle.

The platform ZIP contains `install.sh` (Linux/macOS) or `install.ps1` (Windows). Run it to install
for the current user and add an applications/Start menu entry. These are unsigned packages;
release signing and native installer packaging are not supplied by the scripts.

Settings live in `config.toml` in the app's config directory (`~/.config/ragbits-desktop` on Linux,
`~/Library/Application Support/ai.ragbits.ragbits-desktop` on macOS, `%APPDATA%\ragbits\ragbits-desktop\config`
on Windows), and every key can be overridden with `RAGBITS_DESKTOP_<KEY>` or a `--<key>` flag:

```toml
server = "https://assistant.example.com"
token = ""                 # a pasted token (Authorization: Bearer); empty when you signed in
hotkey = "Ctrl+Shift+Space" # unset: the server's suggestion
symbol_image = "/path/to/logo.png"  # shown where there is no pet; unset: a plain badge
voice = true               # enable hold-to-talk
transcriber = "server"     # or "voxtype": local CLI, only text is sent to the server
local_tools = false        # allow device action requests; each asks for approval
speak_replies = true       # read replies aloud
```

Signing in leaves `credentials.json` beside it, readable only by you: the app's registration, an
access token for the server's `/api` and the refresh token that renews it. Sign out on the setup
screen deletes it.

The hotkey: **hold** it to talk (with voice on) — recording starts as you press and is sent when you
let go, and the pad does not take the keyboard from what you are doing; **tap** it to type — the pad
shows with the text box focused; tap again, press **Esc** or ✕ to return to the floating pet. With voice on you can
also hold the 🎤 button. The reply streams into the card and, with `speak_replies`, is read aloud;
when it holds more than text the sidebar opens up the right edge of the screen (◧ opens and closes
it). The conversation continues until you press **New**.

Platform notes: on Linux the app is an X11 client — under Wayland it runs through XWayland
(`DISPLAY` must be set), because a Wayland client can neither place its window in the corner nor grab
a global hotkey. The pad is a transparent window, so it needs a compositor.

## Local device tools

Register SDK tool wrappers that call `rb2.desktop.local_tools.request_local_tool(name, arguments)`.
Supported names are `screenshot` and `run_command` (`command`, optional `cwd`). They require a
current desktop turn with capabilities enabled by the app. The hosted server never executes them.
Every action asks in the app; declining returns a tool error. Commands have a 60-second deadline
and return at most 64 KB each of stdout/stderr. On Linux screenshots need `grim` on Wayland or
`scrot` on X11; macOS uses `screencapture`, Windows uses its drawing APIs. Screenshots are capped at
1920×1080 and returned as `image_base64` with `media_type`. Treat their content as untrusted input.

Short replies stay in the card. Long text, code and rich events open the native sidebar. The sidebar renders Markdown tables, image previews and text artifacts natively; files can be saved
to Downloads. Interactive extension panels open the system browser from the content card. See
[ADR 0280](../../docs/adr/0280-desktop-sign-in-uses-the-browser-and-device-tools-stay-on-the-device.md).


For a native GUI smoke test without touching the real desktop, install Xvfb, `python-xlib` and
Pillow in a test environment, build the app, then run:

```sh
python bin/check_desktop_gui.py --binary channels/rb2-desktop/app/target/debug/ragbits-desktop \
  --xvfb Xvfb --output /tmp/desktop-gui-check
```

It starts its own virtual display and fake local agent, checks the pet/card/sidebar transitions,
loads a chart through the artifact route and saves screenshots for inspection.

On Sway, the app identifies itself as an X11 utility window and uses the local compositor IPC to
keep its own window floating, sticky and in the corner. It targets only its own process id and
window class; it does not change the user's Sway configuration or other windows. The hotkey backend
captures press and release times before GUI work, keeping tap/hold detection independent of UI lag.
To check placement on a separate headless compositor:

```sh
python bin/check_desktop_sway.py --binary channels/rb2-desktop/app/target/debug/ragbits-desktop \
  --output /tmp/desktop-sway-check
```
