---
title: Desktop app
eyebrow: Guide
lede: Put your agent one hotkey away on a person's desktop: add the desktop channel, hand out the app set up for your server, and know what it shows itself and what it leaves to the web chat.
---

## What it is

The desktop channel has two halves. The **server half** is the Python package `rb2-desktop`, added to your app like any channel. The **app** is the native `ragbits-desktop` executable. The release workflow builds Linux binaries for x86_64 and arm64 and a universal macOS binary. The server also accepts a `windows` download if you supply your own Windows executable.

After setup the app starts hidden and waits for a global hotkey. On the hotkey a small *pad* comes up in the bottom-right corner of the screen: a figure and a card. **Tap** the hotkey to type a message. **Hold** it to talk, where the server offers [voice](ext-voice.html): the recording is sent when you let go. The reply streams into the card and can be read aloud.

The figure is the person's pet where the [pets](ext-pets.html) extension is installed and they have not hidden it. Otherwise it is a symbol: an image you give the app, or a plain badge.

It suits a quick question to an agent people already use in the web chat. Turns from the app are ordinary turns of the same agent, recorded with the channel id `desktop`.

## Add the channel

```bash
uv add rb2-desktop rb2-auth
```

This example uses `rb2-auth` for browser sign-in. Remove the scaffold’s local `RAGBITS_AUTH_DISABLED=1` override and [create the launcher owner](operate.html) on first start. Keep your agent registration and point `downloads` at files you supply. Each platform has one entry, so choose the Linux binary for your users’ CPU.

```python title="server.py"
import os

import rb2
from rb2.web import WebChannel
from rb2.auth import auth
from rb2.desktop import desktop

app = rb2.create_app()
app.configure([auth(authorization_server=True)])  # lets the app sign people in
app.add_channel(  # enables Open in browser
    WebChannel().set_frontend(os.environ.get("RAGBITS_FRONTEND_DIST")).set_title("Acme Helpdesk")
)
app.add_channel(
    desktop(
        title="Acme Helpdesk",
        hotkey="Ctrl+Shift+Space",
        agent="helpdesk",
        downloads={
            "linux": "/opt/ragbits-desktop/ragbits-desktop-linux-x86_64",  # a path on the server
            "macos": "https://downloads.example.com/ragbits-desktop-macos",  # or an http(s) URL
        },
    )
)
```

| Argument | Default | What it does |
| --- | --- | --- |
| `title` | `"Assistant"` | The name the app shows. Must not be empty. |
| `hotkey` | `"Ctrl+Shift+Space"` | The suggested hotkey: modifiers and one key joined by `+`. A hotkey the app cannot bind fails at boot. |
| `agent` | `None` | The agent the app's turns ask for. Unset, the server's default. A request that names an agent itself keeps its own. |
| `speak_replies` | `True` | Whether the app reads replies aloud by default, where the server can speak. |
| `downloads` | `None` | Where each platform's app binary is: `linux`, `macos`, `windows` mapped to a path on the server or an `http(s)` URL. A platform left out is not offered. |

Everything but `downloads` is a suggestion the app boots on. A person's own settings win. `app.add_channel("desktop")` adds the channel with the defaults.

The channel owns neither the pet nor voice. It reports whether each is on, and the app calls the pets and voice routes itself. To offer voice, configure the [voice](ext-voice.html) extension.

### The routes

| Route | What it is |
| --- | --- |
| `GET /api/desktop/config` | What the app boots on: the title, the suggested hotkey, the agent, whether pets is on, and what voice offers. Needs a credential. |
| `POST /api/desktop/agui` | The run endpoint, the same as `POST /agui` with the turn stamped `desktop`. Needs a credential, and holds each person to the hourly turn cap (`RAGBITS_TURNS_PER_HOUR`). |
| `GET /api/desktop/download/{platform}` | The app for `linux`, `macos` or `windows`, zipped. Public. 404 for a platform that is not offered. |
| `GET /api/desktop/install/linux` | Self-extracting Linux installer when a Linux download is configured. |
| `GET /api/desktop/install/{platform}.sh` | Bash installer for a configured `linux` or `macos` download. Requires `curl` and `unzip`. |

## How a person gets the app

For each configured platform, `GET /api/desktop/download/<platform>` returns a `ragbits-desktop-<platform>.zip` bundle with four files.

- The app binary
- `ragbits-desktop.toml` with the server address, suggested hotkey and an empty token
- `README.txt` with startup instructions
- A per-user installer, `install.sh` on Linux and macOS or `install.ps1` on Windows

The downloads are public and contain no credentials. Linux users get a self-extracting `.run` file from the UI. Other platforms get the zip.

The web chat's account row shows *Get the desktop app* to a reader on an offered platform, and the console's **Channels → Desktop** page links every download. The same console page offers a starter `config.toml` for an app obtained some other way.

A path is checked when the server starts. A URL is fetched on the first download, without credentials, so a private repository's release assets belong in the image as paths. Each zip is built once per process; restart the server after changing a binary.

<div class="note warn"><span class="glyph">!</span><p>The server does not verify the binary it hands out: there is no checksum or signature check, and no size limit on a fetched URL. Point <code>downloads</code> only at binaries you built or trust.</p></div>

## First start and sign-in

Run the installer or unpack the zip and start the executable beside `ragbits-desktop.toml`. On first launch the app uses that file to fill in the server address. Once you save your settings, your own `config.toml` takes precedence.

1. Check the server address. If the downloaded app detects that sign-in is required and available, it opens your default browser. Choose *Sign in* to start it manually or retry.
2. Sign in and approve access in the browser. Return to the app to choose a hotkey and voice settings.
3. Choose *Save and start*. The app writes `config.toml` and waits hidden for the hotkey.

Sign-in needs `auth(authorization_server=True)`: the app registers itself as an OAuth client of the project and receives a token for the project's `/api` routes, which covers the desktop, pets and voice routes and nothing outside `/api`. The [MCP channel](channel-mcp.html#how-a-client-authenticates) page describes the same authorization server. Where a deployment serves none, the setup screen takes a pasted bearer token instead, for a deployment whose identity setup issues one. The app refuses to send a pasted token to a plain `http://` server that is not localhost.

A sign-in is kept in `credentials.json` in the app's config directory, readable only by the person on Linux and macOS. It is not stored in the operating system's keychain. *Sign out* on the setup screen deletes it. `ragbits-desktop --setup` opens the setup screen again at any time.

## What works there, compared with the web chat

The card streams text and shows tool names as they run. The native sidebar opens for long replies, tables, fenced code and rich content. It can preview images without a browser.

Use *Open in browser* to continue in the web chat, including interactions that need the web UI. This requires the web channel and a signed-in browser session. A pasted desktop token does not sign the browser in.

- The conversation continues across hotkey presses until the person presses *New*.
- To answer the desktop differently, register `app.agent(name="helpdesk", channel="desktop", handler=...)`, or read `user_context.channel_id`.

## The app's settings

Settings live in `config.toml` in the app's config directory: `~/.config/ragbits-desktop` on Linux, `~/Library/Application Support/ai.ragbits.ragbits-desktop` on macOS, `%APPDATA%\ragbits\ragbits-desktop\config` on Windows. Each key can be overridden by an environment variable, and that by a flag.

| Key | Environment | Flag | Meaning |
| --- | --- | --- | --- |
| `server` | `RAGBITS_DESKTOP_SERVER` | `--server` | The server's address. Default `http://localhost:8000`. |
| `token` | `RAGBITS_DESKTOP_TOKEN` | `--token` | A pasted bearer token. Empty when the person signed in. |
| `hotkey` | `RAGBITS_DESKTOP_HOTKEY` | `--hotkey` | Unset, the server's suggestion. |
| `symbol_image` | `RAGBITS_DESKTOP_SYMBOL_IMAGE` | `--symbol-image` | The PNG shown where there is no pet. Unset, a plain badge. |
| `voice` | `RAGBITS_DESKTOP_VOICE` | `--voice`, `--no-voice` | Use voice where the server offers it. Default on. |
| `transcriber` | `RAGBITS_DESKTOP_TRANSCRIBER` | `--transcriber` | `server` (the default) sends the recording to the server's voice provider. `voxtype` transcribes on this computer with the VoxType CLI and sends only the text; it needs no API key, and spoken replies still come from the server. Setup offers it as *VoxType (on this computer)*. |
| `speak_replies` | `RAGBITS_DESKTOP_SPEAK_REPLIES` | `--speak`, `--quiet` | Read replies aloud. Unset, the server's suggestion. |

`--config <path>` or `RAGBITS_DESKTOP_CONFIG` names another settings file.

## Build the app

The app is a Rust program in [`channels/rb2-desktop/app`](https://github.com/deepsense-ai/ragbits/tree/main/channels/rb2-desktop/app), with its own Cargo workspace.

```bash
cd channels/rb2-desktop/app
cargo run --release                          # voice and the sidebar
cargo run --release --no-default-features    # text only, still with the native sidebar
```

The default `voice` feature enables recording and playback. On Linux the workflow installs `libasound2-dev` for audio and `libx11-dev`, `libxi-dev`, `libxrandr-dev`, `libxcursor-dev` and `libgl1-mesa-dev` for the window system.

The repository's *Desktop app* workflow builds three binaries: `ragbits-desktop-linux-x86_64`, `ragbits-desktop-linux-aarch64` and `ragbits-desktop-macos`, which runs on both Intel and Apple silicon. A tag `desktop-v<version>` attaches them to a GitHub release; a manual run uploads them as workflow artifacts. Point `downloads` at those assets, or copy them into your image. The workflow does not build the Windows app.

To try the whole thing locally, [`examples/desktop_assistant`](https://github.com/deepsense-ai/ragbits/tree/main/examples/desktop_assistant) serves an agent on both channels with voice and the pet. [`examples/desktop_signin`](https://github.com/deepsense-ai/ragbits/tree/main/examples/desktop_signin) is the smallest project behind the launcher that the app can sign in to, with a username and password.

## Limits

- The app does not update itself. Run the installer again to update it.
- The macOS build is not notarized, so macOS asks the person to confirm the first start, and Windows SmartScreen may ask too. The zip's `README.txt` says how.
- On Linux the app is an X11 client. Under Wayland it runs through XWayland, and `DISPLAY` must be set.
- The check that refuses a plain `http://` server covers a pasted token only. Serve a deployment over HTTPS.

<div class="next">
  <a href="channel-mcp.html"><small>Previous</small>MCP channel</a>
  <a class="fwd" href="embed.html"><small>Next</small>Embed the chat →</a>
</div>
