---
name: ragbits-channels
description: Put a ragbits v2 (package rb2) agent in front of people — add and brand the web chat with WebChannel, embed the ChatWidget or ChatPopup from @ragbits/chat in another web app, answer in Slack with rb2.slack.slack(...), and write a new channel (an Extension with a Channel part under the rb2.channels entry point). Use when touching app.add_channel, WebChannel setters, the chat UI's title, logo, theme, welcome or starters, Slack setup, or a new transport such as email or Teams.
---

# Channels

A **channel** is the transport a person talks to an agent through: `web` (the browser chat) or
`slack`. Installed means *available*; nothing serves until the main file **adds** it. An app with no
channel still serves `POST /agui` and the HTTP API, and a welcome page at `/`.

```python
app.add_channel(WebChannel())  # the web channel, configured in code
app.add_channel(slack(signing_secret=..., bot_token=..., team_id=...))
app.add_channel("slack")  # an installed channel's id: built by its entry point with defaults
app.channel("web").set_title("Travel")  # read an added channel back and configure it in place
```

One channel per id. Adding a second under an id already added is refused; use `app.channel(id)`.
Channels mount last, after core routes, every extension's routers and your own, so a channel's
catch-all never shadows them.

## The web channel

```python
import os
from pathlib import Path

import rb2
from rb2.web import WebChannel

HERE = Path(__file__).resolve().parent
app = rb2.create_app()
app.mount_static("/brand", HERE / "brand")  # serve the logo yourself

app.add_channel(
    WebChannel()
    .set_frontend(os.environ.get("RAGBITS_FRONTEND_DIST"))  # the launcher's built chat UI; None = headless
    .set_title("Acme Helpdesk")
    .set_logo("brand/logo.svg")  # relative to the agent's root: works behind the launcher prefix
    .set_themes(["deepsense-dark", "deepsense", "deepsense-system"], default="deepsense-dark")
    .set_welcome(title="How can we help?", message="Ask about your account, orders or products.")
    .set_conversation_starters(["How do I reset my password?", "Where is my order?"])
)
```

- Every setter returns the channel, so they chain. A setter called later is what the server serves.
- Shipped themes: `deepsense`, `deepsense-dark`, `deepsense-system`, `default` (plus `ragbits`, `ragbits-dark`
  for v1-style apps).
- All of it is published on `GET /api/config`, so one built UI serves every project. Do not fork the
  chat app to brand it.
- Uploads and the console link live on the app, not the channel:
  `app.set_uploads(True, max_bytes=..., allowed_mime_types=[...])`, `app.set_console_url(url | None)`.
- `ui.plugins` names enabled web surfaces. The stock chat loads modules listed in `ui.modules`
  from its own origin before replay. A bundled copy can cover a source-only surface. To add
  a wheel module, restart the project and reload the chat. There is no `set_plugins`.

## Embed the chat in another web app

`@ragbits/chat` exports `ChatWidget` and `ChatPopup` (React).

```tsx
import { ChatPopup, ChatWidget } from "@ragbits/chat";

<ChatWidget url="https://chat.example.com/support/agui" variant="embedded" theme="deepsense" />
<ChatPopup url={AGUI_URL} position="bottom-right" label="Ask support" />
```

| Prop | Meaning |
| --- | --- |
| `url` | the AG-UI run endpoint (`…/agui`). Required. |
| `apiUrl` | origin of the config/history API; defaults to `url` minus `/agui` |
| `variant` | `full` (default, fills the viewport, sidebar) or `embedded` (fills its box) |
| `theme`, `themeSwitcher` | force a theme; offer the theme toggle |
| `title`, `subtitle`, `showHeader` | header branding |
| `plugins` | host `ChatPlugin`s, active unless gated by `feature`. Pass a stable array. |
| `preparePlugins` | optional async hook called with the config and API base URL before resolving plugins and replaying events |
| `shareToken` | open a shared conversation (embedded variant) |
| `onClose`, `className`, `localTranscripts` | dismissible hosts; extra classes; keep streamed turns in IndexedDB |
| `position`, `defaultOpen`, `label` | `ChatPopup` only; everything else is forwarded to the widget |

Browser sign-in is owned by the launcher. Point `url`/`apiUrl` at the **launcher origin** so the
widget's requests carry the launcher session.

An embedded widget does not download wheel modules by default. Import the extension's
UI package locally and call `registerChatPlugin(plugin)` from `@ragbits/chat` before mounting.
The server activates that implementation through `ui.plugins`. Prefer this for cross-origin APIs.

A host plugin (`ChatPlugin`: `name`, `events`, `renderers`, `Ui`) adds app-specific UI. When the
same plugin should ship with a feature to every app, make it an extension's web surface instead
(see `ragbits-extension-authoring`).

## Slack

`rb2-slack` makes every Slack thread a conversation of the project. A **1:1 DM** runs as the person
(after they link Slack once from the connections panel). A **channel or group DM is a location**:
an administrator enables it in the console and it runs as a service account, answering everyone in it.

```python
import os

from rb2.connections import connections
from rb2.permissions import permissions
from rb2.slack import declare_connection, slack

app.add_channel(
    slack(
        signing_secret=os.environ["SLACK_SIGNING_SECRET"],
        bot_token=os.environ["SLACK_BOT_TOKEN"],
        team_id=os.environ["SLACK_TEAM_ID"],
        tenant="example.com",  # needed for locations; without it the bot answers DMs only
        service_account_role="slack-location",
        agent="travel",  # pin Slack conversations to one agent (default: the server's default)
    )
)

conns = connections()
declare_connection(conns, client_id=os.environ["SLACK_CLIENT_ID"], client_secret=os.environ["SLACK_CLIENT_SECRET"])
app.configure([conns, permissions(scopes=[*conns.scopes()], role_names=["slack-location"])])
```

- The library reads **no** Slack settings from the environment; the main file passes them. Pass all
  three of `signing_secret`, `bot_token`, `team_id`, or none. With none (or `add_channel("slack")`)
  the channel waits for its Slack app: it serves nothing and the console's **Channels → Slack** page
  offers *Create the Slack app* with this deployment's manifest. Some but not all is a boot error.
- Webhooks: `<BASE_URL>/slack/events` and `/slack/interactions`; the account link returns to
  `<BASE_URL>/api/connections/callback`. Slack needs HTTPS, so local runs need a tunnel
  (`public_url=`, `callback_on_public_url=True`).
- Keep token rotation **off** and Socket Mode **off** in the Slack app.
- Other useful keywords: `auto_enable_channels`, `default_service_account`, `operator_channel`,
  `notify_operators`, `suggested_prompts`, `stop_policy`, `long_answer_chars`, `listeners`.
- A linked person's agent gets read-only `slack__*` tools (search, read threads, list channels),
  gated on the `connections:slack` scope.
- To answer differently in Slack, register a channel handler:
  `app.agent(name="travel", channel="slack", handler=travel_in_slack)`.

## Write a new channel

A channel is an `Extension` with a `channel` part, discovered under `rb2.channels`:

```python
from rb2.ext import Extension
from rb2.ext.channel import AgentRuntime, Channel

CHANNEL_ID = "email"


def email(*, inbox_url: str | None = None) -> Extension:
    def mount(runtime: AgentRuntime, api) -> None:  # api: the FastAPI application
        @api.post("/email/inbound")
        async def inbound(payload: dict) -> dict:
            outcome = await runtime.principal_for_identity("email", payload["from"])
            ...  # build a RunAgentInput, then: handle = await runtime.run_turn(principal, run_input, channel=CHANNEL_ID)
            return {"ok": True}

    async def start(
        runtime: AgentRuntime,
    ) -> None: ...  # optional long-lived task (a poller, a socket); cancelled at shutdown

    return Extension(CHANNEL_ID, channel=Channel(mount=mount, start=start))
```

```toml
[project.entry-points."rb2.channels"]
email = "ragbits_email:email"
```

- `AgentRuntime` is the channel's whole surface: `run_turn` (returns a `TurnHandle` to iterate for
  events or `cancel()`), `list_conversations`, `read_conversation`, `rename_conversation`,
  `erase_conversation`, `principal_for_identity`, `extension_state(id)`.
- A channel never reads `app.state` and never vouches for a principal itself; resolve people through
  the runtime's identity chain.
- Build against `rb2.ext` and `rb2.ext.channel` only (no HTTP-layer imports).
- Optional `Channel` fields: `describe` (what the console shows), `administer` (console actions),
  `location_reads`, `app_dir` (a host SPA `ragbits-ui build` composes into).
- It may carry other parts (tables with their `Erasure`, a `configure` that validates settings).
- Declaring a channel under `rb2.extensions` is a boot error. Run
  `rb2.ext.testing.conformance(email, entry_point="email")` in a test.
- A channel defines the type of what other extensions put under its id in `surfaces`; a surface for
  a channel this deployment does not add is ignored.

## Checklist

- [ ] Every channel the app serves is added explicitly with `app.add_channel(...)`.
- [ ] The web channel gets `set_frontend(os.environ.get("RAGBITS_FRONTEND_DIST"))` when it serves the UI.
- [ ] Logos are served with `app.mount_static` and named relative to the agent root.
- [ ] Embedded widgets talk to the launcher origin.
- [ ] Slack credentials come from the main file, all three or none; tunnel for local HTTPS.
