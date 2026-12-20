---
title: Channels
eyebrow: Guide
lede: A channel is how a person reaches your agent: the web chat, a widget in your own product, Slack, a desktop app, or an MCP client. The same agent and the same conversation record serve them all.
---

## Installed means available, added means served

A channel package makes the channel available. Nothing is served until your main file adds it, and that includes the web chat:

```python
import os

from rb2.slack import slack
from rb2.web import WebChannel

app.add_channel(WebChannel().set_frontend(os.getenv("RAGBITS_FRONTEND_DIST")).set_title("Travel"))
app.add_channel(slack(signing_secret=..., bot_token=..., team_id=...))  # Slack, credentials passed in code

app.channel("web").set_conversation_starters(["Find me a flight to Tokyo"])  # read one back
```

Four channels ship. This page introduces the web chat and Slack; each of the others has a page of its own:

| Channel | Package | What it is |
| --- | --- | --- |
| Web chat | `rb2` (`rb2.web`) | The chat UI in the browser, full page or [embedded in your product](embed.html). |
| [Slack](channel-slack.html) | `rb2-slack` | The agent as a Slack bot, in DMs and channels. |
| [Desktop app](channel-desktop.html) | `rb2-desktop` | Connects the native `ragbits-desktop` client to your server. |
| [MCP](channel-mcp.html) | `rb2-mcp` | Your application's tools and resources, served to MCP clients. |

One channel per id: adding a second under an id already added is refused. An app with no channel still serves `POST /agui` and the HTTP API, and a welcome page at `/` that says how to add one.

## The web chat

The web channel serves the shared chat app and publishes its configuration on `GET /api/config`. One built UI serves every project, so branding is configuration:

| Setter | Effect |
| --- | --- |
| `set_frontend(dist)` | Serve a built chat UI from the same origin. The launcher passes `RAGBITS_FRONTEND_DIST`; `None` is headless. |
| `set_title(title)` | The chat header's name. Unset, the name the launcher serves the agent under. |
| `set_logo(url)` | The mark beside the title. Relative URLs resolve against the agent's root: serve the file with `app.mount_static("/brand", "brand")` and pass `"brand/logo.svg"`. |
| `set_welcome(title=, message=)` | The empty-state header before the first message. |
| `set_conversation_starters([...])` | Clickable prompt chips. |
| `set_themes([...], default=)` | The switcher's cycle and a fresh browser's theme, from `deepsense`, `deepsense-dark`, `deepsense-system`, `default`, or a [theme](themes.html) you install or write. |

Pass a list of nonempty strings for starters and themes, even for one item: a bare string is refused, never split into characters. The first theme becomes the default unless you name another entry with `default=`. To remove all starters, pass `[]`. An empty logo URL is refused; pass `None` to show no mark. Each call to `set_welcome` replaces both fields.

`WebChannel(ui=UIConfig(...))` applies the same rules when the `UIConfig` is constructed: `conversation_starters`, `themes`, `default_theme` and `logo_url` fail the same way as their setters, and `default_theme` left unset is the first theme. A field assigned directly afterwards is checked again when the server builds `/api/config`. An invalid value raises `TypeError` for the wrong type and `ValueError` otherwise, naming the parameter.

Set attachments and the *Admin console* link on the app. `app.set_uploads(allowed_mime_types=["image/png"])` enables uploads with a list of allowed types. `app.set_uploads(False)` disables uploads and keeps the limits. `app.set_console_url(None)` hides the console link.

The server lists enabled web surfaces in `ui.plugins`. The stock chat loads matching [wheel modules](chat-plugins.html#runtime) from the same origin before replaying events. It can also use plugins compiled into the chat. A launcher panel is a separate [console contribution](extension-reference.html#console).

## Embed the chat in your product {#embed-the-chat-in-your-product}

`@ragbits/chat` is the complete chat experience as React components. The full-page app is the same component your product can host.

```tsx title="App.tsx"
import { ChatPopup, ChatWidget } from "@ragbits/chat";

// In a panel or card, sized by its container:
<ChatWidget url="https://helpdesk.acme.dev/agui" variant="embedded" />

// Or as a messenger-style launcher in a corner:
<ChatPopup url="https://helpdesk.acme.dev/agui" position="bottom-right" />
```

| Prop | Meaning |
| --- | --- |
| `url` | The AG-UI run endpoint. Required. |
| `apiUrl` | Origin of the history and config API. Defaults to `url` minus `/agui`. |
| `variant` | `full` fills the viewport with a sidebar; `embedded` fills the box you give it. |
| `theme`, `themeSwitcher` | Force a theme, or offer the switcher. |
| `plugins` | Host plugins, active unless gated by `feature`. Pass a stable array. |
| `preparePlugins` | Optional async hook for [loading plugins before replay](embed.html#extension-plugins). Embedded widgets use local registrations by default. |
| `shareToken` | A conversation share token to open on mount. |

Each widget scrolls and themes its own subtree, so several can share a page without leaking state into it. [Embed the chat](embed.html) has the installation steps, every prop and the cross-origin rules.

<div class="note warn"><span class="glyph">!</span><p>Browser sign-in belongs to the launcher. Point the widget at the launcher's address, so its requests carry the launcher's session, and never at an application instance directly. The old host-minted embed token no longer authenticates requests.</p></div>

## Slack {#slack}

`rb2-slack` puts the agent in Slack: people DM the bot or `@mention` it, and every Slack thread is a conversation of the project, visible in the console. A person's own DM threads also appear in their web history. [Slack](channel-slack.html) is the full guide: every argument, the scopes the app asks for, the tools the agent gets and troubleshooting.

```python
import os

from rb2.slack import slack

app.add_channel(
    slack(
        signing_secret=os.environ["SLACK_SIGNING_SECRET"],
        bot_token=os.environ["SLACK_BOT_TOKEN"],
        team_id=os.environ["SLACK_TEAM_ID"],
        app_name="Travel",
        suggested_prompts=[("Plan a trip", "Plan a weekend in Lisbon")],
    )
)
```

The library reads none of these from the environment itself; the main file passes them. Pass all three credentials, or none while you set the Slack app up: without them the channel serves nothing and the console offers to create the Slack app.

### Set up the Slack app

1. Add the channel with no credentials: `app.add_channel(slack(app_name="Travel"))`.
2. Open **Channels → Slack** in the launcher console and choose *Create the Slack app*. Slack opens with this deployment's manifest filled in.
3. Install the app, then pass its signing secret, bot token and workspace id to `slack(...)`. Declare the Slack connection's client id and secret so people can link their accounts.
4. Restart and retry the Request URL under *Event Subscriptions*. The console page lists which credentials are set and what is still wrong.

<div class="note warn"><span class="glyph">!</span><p>Slack requires HTTPS for the Request URL, so a local run needs a tunnel. Keep token rotation and Socket Mode off: rotation makes the bot token expire after 12 hours, and Socket Mode silently stops Slack posting to the Request URL.</p></div>

### Who a turn runs as

<div class="cards">
  <div class="card"><span class="id">1:1 DM</span><p>The person's own. They link Slack once from the connections panel; turns use their connections, memory and permissions, and the agent can read Slack as them.</p></div>
  <div class="card"><span class="id">Channel or group DM</span><p>A <em>location</em>. An administrator enables it in the console, and it runs as a service account with its own roles and connections. Everyone there is answered.</p><span class="cfg">auto_enable_channels=True enables a channel on its first mention; auto_enable_group_dms=True does the same for a group DM</span></div>
</div>

The bot always answers in the thread. A turn waiting for confirmation offers Confirm and Cancel only to the person who asked, and Slack's Stop button stops the reply for them.

## Write a channel {#write-a-channel}

A new transport (email, Teams, a phone line) is an extension with a `channel` part. It builds against `rb2.ext.channel`, which imports nothing from the HTTP layer.

```python title="rb2/email/__init__.py"
from rb2.ext import Extension
from rb2.ext.channel import AgentRuntime, Channel

EXTENSION_ID = "email"


def email(*, imap_url: str | None = None) -> Extension:
    async def start(runtime: AgentRuntime) -> None:
        # A long-lived task for the server's lifetime: poll the mailbox, run a turn per message
        # through `runtime`, send the reply. Cancelled at shutdown.
        ...

    def mount(runtime: AgentRuntime, app) -> None:
        # Routes the transport needs, such as an inbound webhook.
        ...

    return Extension(EXTENSION_ID, channel=Channel(mount=mount, start=start))
```

```toml title="pyproject.toml"
[project.entry-points."rb2.channels"]
email = "rb2.email:email"
```

- The `AgentRuntime` is the channel's entire surface: run a turn and stream its events (`run_turn` returns a `TurnHandle`, also from `rb2.ext.channel`); read, list, rename and erase conversations; resolve who a message is for with `principal_for_identity`; reach other features' state with `extension_state(id)`.
- A channel never touches `app.state` and never vouches for a principal itself.
- Channels mount last, after the core routes, every extension's routers and the app's routers, so a catch-all cannot shadow them. A route the server already serves is refused at boot.
- A channel declared under `rb2.extensions` instead of `rb2.channels` is a boot error.

<div class="next">
  <a href="analytics-datasets.html"><small>Previous</small>Analytics datasets</a>
  <a class="fwd" href="channel-slack.html"><small>Next</small>Slack →</a>
</div>
