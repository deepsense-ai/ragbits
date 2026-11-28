---
title: Desktop app
eyebrow: Guide
lede: Put your agent one hotkey away on a person's desktop: add the desktop channel, hand out the app set up for your server, and know what it shows itself and what it leaves to the web chat.
---

## What it is

The desktop channel has two halves. The **server half** is the Python package `ragbits-desktop`, added to your app like any channel. The **app** is a native program for Linux, macOS and Windows that runs on the person's machine.

The app starts hidden and waits for a global hotkey. On the hotkey a small *pad* comes up in the bottom-right corner of the screen: a figure and a card. **Tap** the hotkey to type a message. **Hold** it to talk, where the server offers [voice](ext-voice.html): the recording is sent when you let go. The reply streams into the card and can be read aloud.

The figure is the person's pet where the [pets](ext-pets.html) extension is installed and they have not hidden it. Otherwise it is a symbol: an image you give the app, or a plain badge.

It suits a quick question to an agent people already use in the web chat. Turns from the app are ordinary turns of the same agent, recorded with the channel id `desktop`.

## Add the channel

```bash
uv add ragbits-desktop
```

```python title="server.py"
import os

import rb2
from rb2.web import WebChannel
from rb2.auth import auth
from rb2.desktop import desktop

app = rb2.create_app()
app.configure([auth(authorization_server=True)])  # lets the app sign people in
app.add_channel(  # the sidebar shows the web chat
    WebChannel().set_frontend(os.environ.get("RAGBITS_FRONTEND_DIST")).set_title("Acme Helpdesk")
)
app.add_channel(
    desktop(
        title="Acme Helpdesk",
        hotkey="Ctrl+Shift+Space",
        agent="helpdesk",
        downloads={
            "linux": "/opt/ragbits-desktop/ragbits-desktop-linux",  # a path on the server
            "macos": "https://downloads.example.com/ragbits-desktop-macos",  # or an http(s) URL
            "windows": "/opt/ragbits-desktop/ragbits-desktop-windows.exe",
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

## How a person gets the app

With `downloads` set, the server hands the app out set up for itself. `GET /api/desktop/download/<platform>` answers `ragbits-desktop-<platform>.zip` holding three files:

- the app binary;
- `ragbits-desktop.toml`, settings that name this server: its address, the suggested hotkey, and an empty token;
- `README.txt`, how to start it on that platform.

The zip holds no credential, which is why the route is public. People find it in two places: the web chat's account row shows *Get the desktop app* to a reader on an offered platform, and the console's **Channels → Desktop** page links every download. The same console page offers a starter `config.toml` for an app obtained some other way.

A path is checked when the server starts. A URL is fetched on the first download, without credentials, so a private repository's release assets belong in the image as paths. Each zip is built once per process; restart the server after changing a binary.

<div class="note warn"><span class="glyph">!</span><p>The server does not verify the binary it hands out: there is no checksum or signature check, and no size limit on a fetched URL. Point <code>downloads</code> only at binaries you built or trust.</p></div>

## First start and sign-in

The app reads `ragbits-desktop.toml` beside itself until its own settings exist, so the first start opens the *setup screen* on your server. The person:

1. Chooses *Sign in…*. The project's own sign-in and consent page opens inside the app. *Use my browser* does the same in the default browser, for an identity provider that refuses embedded pages.
2. Presses the hotkey they want, and chooses whether to use voice.
3. Chooses *Save and start*. The app writes `config.toml` and waits hidden for the hotkey.

Sign-in needs `auth(authorization_server=True)`: the app registers itself as an OAuth client of the project and receives a token for the project's `/api` routes, which covers the desktop, pets and voice routes and nothing outside `/api`. The [MCP channel](channel-mcp.html#how-a-client-authenticates) page describes the same authorization server. Where a deployment serves none, the setup screen takes a pasted bearer token instead, for a deployment whose identity setup issues one. The app refuses to send a pasted token to a plain `http://` server that is not localhost.

A sign-in is kept in `credentials.json` in the app's config directory, readable only by the person on Linux and macOS. It is not stored in the operating system's keychain. *Sign out* on the setup screen deletes it. `ragbits-desktop --setup` opens the setup screen again at any time.

## What works there, compared with the web chat

The card draws text and names the tools as they run. Anything richer opens the *sidebar*: the web chat's view of the same conversation, up the right edge of the screen.

| In a reply | In the desktop app |
| --- | --- |
| Text | Streams into the card; read aloud with voice on. |
| A tool call | The tool's name, as a status cue. |
| Images, artifacts, references, document sources | Open the sidebar. |
| A sub-agent's run, an activity such as a plan | Open the sidebar. |
| A turn waiting for a confirmation or an answer | Opens the sidebar, where the person answers it. |
| An extension's own turn event, such as a connection to connect | Opens the sidebar. |

- The sidebar needs the web channel: it shows that channel's `/conversation/<id>` page.
- The sidebar is the web chat, with its own browser session. Signing in inside the app signs the sidebar in too. *Use my browser* and a pasted token do not.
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
cargo run --release --no-default-features    # text only; rich replies and sign-in open the browser
```

Voice and the sidebar are the build features `voice` and `sidebar`, both on by default. On Linux, voice needs ALSA's headers (`libasound2-dev`) and the sidebar needs WebKitGTK's (`libwebkit2gtk-4.1-dev`, `libgtk-3-dev`).

The repository's *Desktop app* workflow builds three binaries: `ragbits-desktop-linux-x86_64`, `ragbits-desktop-linux-aarch64` and `ragbits-desktop-macos`, which runs on both Intel and Apple silicon. A tag `desktop-v<version>` attaches them to a GitHub release; a manual run uploads them as workflow artifacts. Point `downloads` at those assets, or copy them into your image. The workflow does not build the Windows app.

To try the whole thing locally, [`examples/desktop_assistant`](https://github.com/deepsense-ai/ragbits/tree/main/examples/desktop_assistant) serves an agent on both channels with voice and the pet. [`examples/desktop_signin`](https://github.com/deepsense-ai/ragbits/tree/main/examples/desktop_signin) is the smallest project behind the launcher that the app can sign in to, with a username and password.

## Limits

- The download is a zipped binary, not an installer, and the app does not update itself.
- The macOS build is not notarized, so macOS asks the person to confirm the first start, and Windows SmartScreen may ask too. The zip's `README.txt` says how.
- On Linux the app is an X11 client. Under Wayland it runs through XWayland, and `DISPLAY` must be set.
- Without the web channel, or in a build without the `sidebar` feature, there is no sidebar. The second opens rich replies in the default browser.
- The check that refuses a plain `http://` server covers a pasted token only. Serve a deployment over HTTPS.

<div class="next">
  <a href="channel-mcp.html"><small>Previous</small>MCP channel</a>
  <a class="fwd" href="embed.html"><small>Next</small>Embed the chat →</a>
</div>
