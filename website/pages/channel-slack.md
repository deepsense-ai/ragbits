---
title: Slack
eyebrow: Guide
lede: Put an agent in Slack with <code>rb2-slack</code>: create the Slack app, decide who a turn runs as, link accounts, and know what the bot says when it cannot answer.
---

## What people get

One Slack app per project. People DM the bot or `@mention` it in a channel, and the reply streams into the thread. Every Slack thread is one conversation of the project, recorded like any other with the channel id `slack`. A DM thread belongs to the person, so it is in their web history too. The bot always answers in the thread, refusals included.

In a channel the bot receives every message but acts only on a message that names it, and on replies inside a thread it already answered in. It ignores the rest.

## Add the channel

```bash
uv add rb2-slack rb2-permissions
```

Add the channel in the main file and declare the Slack connection beside it. The library reads none of these values from the environment itself; the main file passes them.

```python title="server.py"
import os

import rb2.permissions
from rb2.connections import connections
from rb2.slack import declare_connection, slack

app.add_channel(
    slack(
        signing_secret=os.environ["SLACK_SIGNING_SECRET"],  # Basic Information → Signing Secret
        bot_token=os.environ["SLACK_BOT_TOKEN"],  # OAuth & Permissions → Bot User OAuth Token
        team_id=os.environ["SLACK_TEAM_ID"],  # the one workspace this project trusts
        app_name="Acme Helpdesk",
        agent="helpdesk",
        tenant="acme.example",  # the tenant shared channels are bound to
        service_account_role="slack-location",  # the role a new service account starts with
    )
)

conns = connections()
declare_connection(  # the "Slack" entry in the connections panel, and the agent's slack__* tools
    conns,
    client_id=os.environ["SLACK_CLIENT_ID"],  # Basic Information → App Credentials
    client_secret=os.environ["SLACK_CLIENT_SECRET"],
)
app.configure(
    [
        conns,
        rb2.permissions.permissions(scopes=[*conns.scopes()], role_names=["slack-location"]),
    ]
)
```

Pass all three channel credentials, or none while the Slack app does not exist yet. With none the channel serves nothing and the console shows how to create the app. With some but not all, `slack(...)` raises a `ValueError` naming what is missing, and `declare_connection` refuses a missing client the same way.

### The `slack(...)` arguments

| Argument | Default | What it does |
| --- | --- | --- |
| `signing_secret`, `bot_token`, `team_id` | `None` | What verifies that a request is Slack's, what answers it, and the one workspace the channel trusts. `bot_token` is the `xoxb-…` string, or a `RotatingBotToken` for an app with token rotation on. |
| `agent` | `None` | Pins Slack conversations to one registered agent. Unset, the server's default agent. |
| `app_name` | `"Ragbits agent"` | The Slack app's name in the generated manifest, and the name the bot uses for the project in what it says. |
| `public_url` | `None` | An HTTPS base for Slack's two webhooks when it differs from `BASE_URL`, such as a tunnel. Must be absolute HTTPS with no query or fragment. |
| `callback_on_public_url` | `False` | Moves the account-link callback to `public_url` too. For a tunnel in development, where `BASE_URL` is plain HTTP. |
| `tenant` | `None` | The tenant this workspace's shared locations belong to, in the same tenant vocabulary your sign-in uses. Without it no channel can be enabled and the bot answers 1:1 DMs only. |
| `service_account_role` | `None` | The project role a newly created service account starts with. `None` starts it with no role. |
| `default_service_account` | `"slack"` | The service account a location joins when nobody names one: a name, or a function taking a `NewLocation` (sync or async) and returning one. |
| `auto_enable_channels` | `False` | Lets the first message addressed to the bot in a public or private channel enable it. Needs `tenant` and `service_account_role`. |
| `auto_enable_group_dms` | `False` | The same for a group DM the bot was added to. Needs the same two. |
| `private_follow_ups` | `False` | When a location's answer needed the asker's own access, offers the asker alone to run the question as themselves, see the answer privately in the thread, and share it or keep it. |
| `operator_channel`, `notify_operators` | `None` | Where *Ask an operator* is delivered beside the console: a Slack channel id the bot may post in, and an async function of your own. Whoever asked gets a DM once the location is on. |
| `suggested_prompts`, `suggested_prompts_title` | `()`, `None` | Up to four prompts, each a `SuggestedPrompt` or a `(title, message)` pair, shown at the top of the Messages tab. |
| `stop_policy` | `requester_only` | Who may stop a running reply with Slack's Stop button. `participants_in_shared_spaces` lets anyone of the workspace stop it in a channel or group DM. |
| `task_display_mode` | `"timeline"` | How a reply shows the agent's steps: a card per step between the text, or `"plan"` for one plan block. |
| `long_answer_chars` | `12000` | Past this length an answer is a lead plus the whole answer as a `.md` file in the thread. 1,000 to 12,000. |
| `offer_delete` | `True` | Follows an answer in a shared channel with a button, for the asker alone, that deletes it. |
| `pending_ttl_s` | `900.0` | How long Confirm, Cancel and the memory buttons stay valid, in seconds. |
| `messaging_experience` | `"agent"` | The Slack experience the manifest declares. `"assistant"` keeps an existing app on Slack's legacy `assistant_view`; Slack does not let an app move back from `agent_view`. |
| `language_of`, `translations` | `None` | A function from a message's text to a language code, and per language the channel's English texts mapped to what to say instead. Without them the channel speaks English. `rb2.slack.i18n.messages()` lists every text. |
| `listeners` | `()` | Your own bots on the same Slack app. Each `SlackListener` hears every event, may claim one from the agent, and handles its own buttons. |
| `max_body_bytes` | 4 MiB | The most a webhook reads before Slack's signature is checked. Never above `RAGBITS_MAX_REQUEST_BYTES`. |
| `max_concurrent_work` | `64` | How many turns, clicks and listener calls run at once. More wait; none is dropped. |

`client_factory` and `handler` are seams for tests.

## Set up the Slack app

### From the console

1. Add the channel with no credentials: `app.add_channel(slack(app_name="Acme Helpdesk"))`.
2. Open **Channels → Slack** in the launcher console and choose *Create the Slack app*. Slack's *Create New App* opens with this deployment's manifest filled in. The same page offers the manifest as `slack-app-manifest.json`.
3. Install the app to the workspace. Pass its signing secret, bot token and workspace id to `slack(...)`, and its client id and secret to `declare_connection`.
4. Restart, then retry the Request URL under *Event Subscriptions*. The console page lists which credentials are set, the three URLs Slack must know, and what is still wrong.

### By hand

Print the manifest and paste it into *Create New App → From a manifest*. The URLs in it come from `BASE_URL`, the address the launcher serves the project at, so run this with the deployment's `BASE_URL` set, or pass `public_url=`.

```python
import json

from rb2.slack import DEFAULT_USER_SCOPES, app_manifest

print(json.dumps(app_manifest(name="Acme Helpdesk", user_scopes=DEFAULT_USER_SCOPES), indent=2))
```

### What the manifest asks for

| In the manifest | Why |
| --- | --- |
| Events Request URL `<BASE_URL>/slack/events` | The webhook messages and session events arrive on. |
| Interactivity Request URL `<BASE_URL>/slack/interactions` | Button clicks and form submissions. |
| Redirect URL `<BASE_URL>/api/connections/callback` | Where Slack returns a person who connected their account. |
| Bot scopes `chat:write`, `assistant:write` | Post replies; set the status line. |
| Bot scopes `app_mentions:read`, `im:history`, `channels:history`, `groups:history`, `mpim:history` | Hear mentions and DMs, and replies inside the bot's threads in public channels, private channels and group DMs: the person the bot last answered there continues without a second mention, unless the reply names someone else. |
| Bot scopes `files:read`, `files:write` | Read files attached to a message; attach a long answer or a file the turn produced. |
| Bot scopes `channels:read`, `groups:read`, `mpim:read`, `im:read` | Tell what kind of conversation a message came from: a location's name and type, and the check automatic enabling makes. |
| Bot scope `im:write` | Open the DM that tells someone who asked an operator that the channel is on. |
| User scopes `users:read`, `users:read.email` | Who consented and their e-mail address, which the account link is matched by. Always asked for. |
| User scopes `search:read`, `channels:read`, `channels:history`, `groups:read`, `groups:history`, `im:read`, `im:history`, `mpim:read`, `mpim:history`, `files:read` | The agent's Slack tools, read-only, as the person (`rb2.slack.DEFAULT_USER_SCOPES`). |
| Bot events `app_mention`, `message.im`, `message.channels`, `message.groups`, `message.mpim` | Mentions, DMs, and thread replies in public channels, private channels and group DMs. |
| Bot events `agent_session_stopped`, `agent_session_title_changed` | Slack's Stop button, and a person renaming a session. |
| Bot events `app_home_opened`, `app_context_changed` | The Messages tab being opened (suggested prompts), the Home tab, and what the person has open in Slack. Only with `agent_view`. |
| Home tab and Messages tab on | The Home tab says where the bot works for the person opening it; the Messages tab is the DM. |
| `agent_view` | Declares the app an agent in Slack's agent messaging experience. |
| Socket Mode off | The channel is the Events API webhook. With Socket Mode on, Slack stops posting to the Request URL. |
| Token rotation off | On only when the channel is given a `RotatingBotToken`. A static bot token expires twelve hours after rotation is turned on, and Slack does not let rotation be turned off again. |

If you change `user_scopes` in `declare_connection`, the Slack app must list the same set. The console's manifest always does.

### HTTPS and a tunnel

Slack calls and redirects to HTTPS URLs only, so a local run needs a tunnel. Pass the tunnel's base as `slack(public_url="https://your-tunnel.example", callback_on_public_url=True)`: the manifest then uses that address for the two webhooks and the callback, while browser links keep `BASE_URL`. In a deployment leave `callback_on_public_url` off; only `/slack/events` and `/slack/interactions` need to be reachable from the internet.

## Who a turn runs as

<div class="cards">
  <div class="card"><span class="id">1:1 DM</span><p>The person's own. Their Slack user is resolved through the account link, and the turn uses their roles, connections and memory. An unlinked person is told how to connect.</p></div>
  <div class="card"><span class="id">Channel or group DM</span><p>A <em>location</em>. It runs as a service account, a project account that is not a person, with its own roles, scopes, connections and memory. Everyone there is answered, linked or not, and the person who wrote is recorded as the turn's speaker.</p></div>
</div>

Nobody's personal connections or memory are used in a location. A group DM is a location too: mention the bot there as you would in a channel.

### Enable a location

A mention in a channel nobody enabled is refused in the thread and listed under **Channels → Slack → Locations** as requested. With `admin:channels:manage` an operator can:

- **Enable** a requested location, or one by its channel id (`C…`, `G…`). It joins `default_service_account` unless the operator names another. A 1:1 DM is never a location.
- **Set access**: the service account's roles and the scopes granted and denied to it directly. Changing roles or naming a service account also needs `admin:auth:users:manage`; changing scopes needs `admin:permissions:manage`.
- **Bind a connection** so the location's turns can use it. The Slack connection itself is never bound: its token is one person's view of Slack.
- **Disable** a location. Its next message, and the next click on a button posted before, is refused.

Locations on one service account share its roles, connections, memory and conversations. To keep channels apart, give each its own account: `default_service_account=lambda location: f"slack-{location.channel_id.lower()}"`.

With `auto_enable_channels=True` the first message addressed to the bot in a public or private channel enables it on `default_service_account` with `service_account_role`, and is answered. It never applies to a Slack Connect channel, or to a location an operator already enabled or disabled. Group DMs need `auto_enable_group_dms=True`. Switching either off changes no location it made.

## Account linking

`declare_connection` adds a **Slack** entry to the connections panel of the web chat. *Connect* opens Slack's consent screen, pinned to the configured workspace. One consent records two things: which Slack user the person is, which is what the channel resolves a DM by, and a user token for the agent's Slack tools.

- The link is accepted only when Slack confirms an e-mail address that is already one of the signed-in account's own. Otherwise the popup says why.
- The connection is restricted by default: it gates on the scope `connections:slack`, and the channel checks the same scope on every DM. Grant it in the console, directly or through a role. With no permissions extension installed nobody holds it, so nobody can link and no DM is answered. `declare_connection(..., restricted=False)` opens linking to anyone signed in.
- *Disconnect* forgets the link and the token. The next DM asks the person to connect again.
- `declare_connection(..., user_scopes=[...])` replaces the read-only default; `tools=False` keeps the link and drops the tools.

To let people connect Slack from the web chat without serving the channel, declare the connection and list `account_link(SlackWorkspace(team_id=...))` in `app.configure([...])` in place of `add_channel(slack(...))`. No signing secret or bot token is needed.

## The Slack tools

A person who connected Slack gives the agent these tools, in every one of their conversations, web or DM. See [connections](ext-connections.html) for how the tools reach each SDK. All eight are built for each turn from the person's own user token, so they see exactly the channels, private channels and DMs that person can see. A person who has not connected has none of them, and neither does a location.

| Tool | What it does |
| --- | --- |
| `slack__search_messages` | Searches every conversation the person can see, newest first, at most 50 matches. Slack's `in:`, `from:`, `before:` and `after:` modifiers work. |
| `slack__list_channels` | Lists the person's channels, DMs and group DMs, with the names the other tools take. |
| `slack__channel_members` | Lists who is in a channel or group DM. |
| `slack__channel_messages` | Reads one conversation between two dates: at most 31 days and 200 messages. |
| `slack__thread_replies` | Reads one thread by its `ts`. |
| `slack__read_message_link` | Reads the message a pasted Slack link points to, with its whole thread. |
| `slack__find_users` | Finds people by name, handle or e-mail address. |
| `slack__read_file` | Reads a shared text or code file, up to 2 MB and 40,000 characters. Not PDFs, images or Office documents. |

The tools are read-only: nothing posts, reacts or uploads as the person. A Slack refusal reaches the model as a sentence. A missing scope names the scope, and a rate limit gives Slack's wait.

## Attachments

Whether files attached in Slack are read is the application's upload policy, the same one the web composer follows.

- **Uploads off**, the default: the bot answers the text and says it does not read attachments. A message with only a file is asked for text.
- **Uploads on**, with `app.set_uploads(True)`: each file is downloaded with the bot token and handed to the turn the way a web upload is. The limits are the ones `set_uploads` names; the defaults are 10 files, 10 MB each and 25 MB together.

A file that cannot be taken is skipped, not refused: the answer ends with a note naming it and why. The reasons are that Slack does not let the bot download it, its type is not accepted, it is too large, it takes the message past the combined size or the count, or the download failed.

## Optional behaviour

- **Suggested prompts.** `suggested_prompts=[("Track an order", "Where is my order A-10432?")]` offers up to four prompts when a person opens the Messages tab.
- **Confirmations.** A turn that stops for a tool confirmation offers *Confirm* and *Cancel* to the person who asked, alone. In a shared thread everyone sees what is asked. A question with a list of choices gets a pick-list, and several questions at once get *Answer in a form*. A question Slack cannot collect can only be declined. Give the interrupt a card in `metadata["details"]` with at least a `title` to say what is being confirmed.
- **Stop.** Slack's Stop button cancels the turn. By default only the person who asked may press it.
- **Files the turn produced.** At most five a reply, 10 MB each, of document, image and text types: PDF, PNG, JPEG, GIF, WebP, plain text, CSV, Markdown, JSON and Word, Excel and PowerPoint files. Never HTML or SVG. Anything else stays with the conversation in the project, and the thread says so.
- **A Slack-specific handler.** A Slack turn is stamped with the channel id `slack`. Register `app.agent(name="helpdesk", channel="slack", handler=helpdesk_in_slack)` to answer Slack differently with the same conversations and memory, or read `user_context.channel_id`.

## What the bot says when…

| Situation | In the thread |
| --- | --- |
| DM from someone whose Slack account is not linked | Connect your Slack account, with a *Connect Slack* button that opens the web chat's connections panel. |
| DM from an account an administrator deactivated | Access is deactivated; an administrator can restore it. |
| DM from someone without `connections:slack` | Connected, but no Slack access yet; ask an administrator to add it. |
| Mention in a channel or group DM nobody enabled | Not turned on here yet; it is now listed as a request, with *Ask an operator*. |
| Mention in a location an operator disabled | Turned off here right now; earlier threads are kept. |
| Mention in a location whose service account is gone | The location no longer has its own access; an administrator can enable it again. |
| Automatic enabling on, but the app lacks a read scope | Cannot tell what kind of conversation this is; names the missing scope. |
| A location's first answer in a thread | Ends with a line saying whose access was used. |
| A thread a person started before the channel was a location | Continues as a new conversation of the channel; earlier messages are not carried over. |
| Someone else is mid-reply in the thread | Try again in a moment. The turn is not counted against the hourly cap. |
| The server is restarting | Send the message again in a moment. |
| Too many messages this hour (`RAGBITS_TURNS_PER_HOUR`) | Try again later. |
| Someone else clicks a button offered to the asker | Only the asker can do that, said to the clicker alone. |
| Someone else presses Stop | Only the person who asked can stop this reply. |
| A DM thread that now resolves to another account | Refused: only the person who started it can continue it. |
| A reply inside a channel thread the bot was never named in | Nothing. It was not addressed. |

## Troubleshooting

- **The Request URL is verified but nothing arrives.** Socket Mode is on. Turn it off, then check that events are enabled and the bot events are saved.
- **The bot answers nothing.** Search the agent's log for `Slack:`. Every delivered event leaves one line: `handling`, `duplicate`, or `ignored` with the workspace, channel type and subtype. No line means Slack did not deliver: check the Request URL, Socket Mode, whether the bot is in the channel, and the scopes the token was installed with.
- **The server will not start, naming `signing_secret`, `bot_token` or `team_id`.** The main file passed an empty value for one of the three.
- **Everyone in a channel is told the bot is not turned on.** Enable the location in the console. If the page says no tenant is bound, pass `tenant=`.
- **Everyone is told they have no Slack access in DMs.** Nobody holds `connections:slack`. Grant it, and check that `conns.scopes()` reaches `permissions(...)`.
- **Connect says Slack is not set up.** The link has no workspace yet: the channel has no credentials, or neither the channel nor `account_link` was added.
- **Connect says Slack granted fewer permissions.** The Slack app lists fewer user scopes than the connection asks for. Add them under *OAuth &amp; Permissions → User Token Scopes*.
- **The panel shows Slack as disconnected for someone who linked before.** The declared user scopes widened, or Slack revoked their token. Connecting again fixes it; their DMs are still answered meanwhile.

## Limits

- One Slack app serves one project, and the channel trusts one workspace. Messages from other workspaces in a Slack Connect channel are ignored.
- Socket Mode and slash commands are not supported, and nothing is administered from inside Slack: locations are managed in the console.
- *Disconnect* does not revoke the user token at Slack. It stops being used at once.

<div class="next">
  <a href="channels.html"><small>Previous</small>Channels</a>
  <a class="fwd" href="channel-mcp.html"><small>Next</small>MCP channel →</a>
</div>
