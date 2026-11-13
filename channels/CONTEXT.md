# Channels

What a user talks to an agent *through*: the channel seam, the web channel that ships, the things
it composes — host app, web surfaces, widget, popup, starters — the Slack channel and the MCP
channel. Home of `channels/web`, `channels/rb2-slack` and `channels/rb2-mcp`; also speaks for
`rb2.core.channel` and `rb2.web`.
The fold and the timeline items the widget renders are Conversation's words; the *account link* a
Slack user makes is Identity's.

## Language

**Channel**:
The extension part a user reaches the application through — a transport that admits a user, feeds
the runtime one user message per turn and renders the resulting events however its medium can; or,
like the MCP channel, serves the application's tools to a client that calls them itself. One
extension is at most one channel, named by the extension's id; it uses the runtime and, for
HTTP transports, the public HTTP SDK. It never invents principal authority. None is on by default: an application adds its channels —
`add_channel(...)`, one per id — and reads one back with `channel(id)` (ADR 0168). An app with no
channel is allowed and serves the welcome screen.
_Avoid_: endpoint, transport (bare), adapter (how an agent runs), frontend

**Installed channel**:
A channel whose distribution declares it under the `rb2.channels` entry-point group — available,
not served: `add_channel("<id>")` adds it as its factory builds it from the environment
(ADR 0259). `web` ships with ragbits and is declared the same way. A channel is never declared under
`rb2.extensions`, whose rule is that installed is on.
_Avoid_: enabled channel (only an added channel serves), registered channel

**Channel handler**:
An agent function that serves only the turns one channel admits — `app.agent(name=..., channel=id,
handler=...)`, added to an agent already registered, whose first registration serves every other
channel (ADR 0171). It shares the agent's framework, roster and conversations. Every agent function
reads the channel off `user_context.channel_id`.
_Avoid_: channel agent, per-channel agent, route

**AG-UI endpoint**:
`POST /agui` — the common interface every client and channel consumes to start a turn, served by
`rb2.serve` on every server whether or not any channel was added (ADR 0168). Not a channel's
route; a turn started there is still stamped with the channel id `web`.
_Avoid_: the web channel's endpoint, chat API, `/agui` channel

**Welcome screen**:
What `/` serves on a server with no channel at all: the admin console's link when the launcher
handed one down, the docs, and *Add a channel* — the snippet to paste and a coding-agent command
that adds one. Replaced by the first channel added; configures nothing.
_Avoid_: landing page, placeholder, default UI

**Channel parts**:
What a channel may contribute — `mount` (routes on the HTTP app) and `start` (a long-lived task
for the server's lifetime, cancelled on shutdown); either or both. Beside them a channel may
`describe` itself for the console (ADR 0181).
_Avoid_: capability, hooks, lifecycle

**Channel description**:
What a channel tells the console's Channels page about itself — facts, endpoints, generated files,
links and problems (`ChannelDescription`, ADR 0181). Never a credential: a secret is shown as set
or not set.
_Avoid_: status, health check, channel config

**Web channel**:
The channel that ships in the wheel: the host app it serves and the `/api/config` that app boots
on. Off until an application adds it (`add_channel(WebChannel()...)`, ADR 0168); its `WebChannel`
holds its dist and its UI payload, and nothing in the environment configures it. It publishes the
application's upload policy but does not own it, and it does not own the AG-UI endpoint.
_Avoid_: the frontend, chat backend, HTTP channel, UI config (as the app's)

**MCP channel**:
The channel that serves the application's tools and resources as an MCP server over streamable HTTP
(`add_channel(mcp(tools=..., resources=...))`, ADR 0265): stateless, one endpoint (`/mcp`), no turn.
Every request is resolved by the identity seam — a person's OAuth access token or a service account
key — and a tool or resource naming a `scope` is hidden from a caller who does not hold it. The
console mints and revokes its keys.
_Avoid_: MCP server (bare — that is what the client sees), tool server, MCP adapter (an adapter is how
an agent runs), MCP connection (a connection is an outbound credential)

**MCP tool**:
One of the application's tools as the MCP channel serves it — a function or a `declare_tool`
declaration, run through the declaration for the caller, a parameter typed `Principal` filled with
them. Its annotations are its MCP annotations.
_Avoid_: remote tool, exposed tool, Slack tools (those are the agent's own, read from Slack)

**Protected-resource metadata**:
What the MCP channel serves at `/.well-known/oauth-protected-resource/<path>` (RFC 9728): its URL as a
*resource*, and the project as its authorization server when one is served. Named in the `401`
challenge a request without a credential gets.
_Avoid_: discovery document (bare), OAuth config

**Slack channel**:
The channel that carries a project's agent into one Slack workspace: a bot people DM or `@mention`,
answering in the thread — refusals included — and vouching for nobody: who a message is for is the
identity seam's answer — the linked person in a 1:1 DM, the enabled location anywhere else (ADR 0197). Off until the main file adds it —
`add_channel(slack(signing_secret=..., bot_token=..., team_id=...))` — and configured only by what
the main file passes (ADR 0175). Its turns are stamped `slack`, so a channel handler can serve them.
Replies stream as Markdown or post as Block Kit; clicks on its buttons arrive at its interactivity
route; attached files ride the turn where the application takes uploads (ADR 0178). One Slack app is
one project, and other bots of the same project share it as listeners.
_Avoid_: Slack bot (the bot user is what people see, the channel is the part), Slack integration,
Slack connector (the Slack *connection* — the account link and a user token — is the connection; the
channel is not)

**Slack tools**:
The agent's tools over Slack — `slack__search_messages`, `slack__channel_messages`,
`slack__read_message_link` and the rest — built per turn from the user token the person's Slack
connection holds, so they reach exactly what that person can see in Slack and are absent for anyone
who has not connected it (ADR 0177) — and for every location, which can never hold the Slack connection
(ADR 0198). Read-only; independent of the channel — they serve a turn from
the web as much as one from Slack.
_Avoid_: Slack bot tools (they never use the bot token), channel history (the channel reads nothing
for the agent), Slack MCP

**Slack thread**:
One conversation, owned by whoever its turns run as — the person in a 1:1 DM, the location in a channel
or group DM (ADR 0197) — started by a DM's first message or an `@mention` and continued by replies
inside it. A thread a person started in a channel before it was a location starts over as a fresh
conversation of the location, the old one staying theirs (ADR 0199). A person outside the thread is not
addressed. Never the channel: a channel has many speakers and never ends.
_Avoid_: session (that is the agent session), room, channel conversation

**Shared location** (Slack):
A Slack channel, private channel or group DM the agent answers in as the location it is — Identity's
*location* — once an administrator enabled it in the console (ADR 0197, ADR 0198). A group DM is one,
however small, and is asked by name like a channel. Where someone asked and nothing was enabled is a
*location request*, listed for the console and swept after thirty days.
_Avoid_: enabled channel (a Slack channel is only one kind), shared channel (Slack Connect's word),
room

**Operator ask**:
*Ask an operator* on a never-enabled location's refusal: one person's durable request for the location,
recorded once, delivered to the console and to what the application configured
(`operator_channel`, `notify_operators`), and answered with one DM once the location is on (ADR 0213).
Never a DM to workspace members at large, never a Slack admin's role.
_Avoid_: access request (a person's own), escalation, ping

**Private follow-up**:
A location's asker taking their own question to their DM, where it runs as them — a new conversation they
own, with nothing of the location's — and deciding whether an exact text of the answer is shared back
(`private_follow_ups`, ADR 0214). The share is a bot message, never a turn of the location.
_Avoid_: private mode, DM handoff, personal turn (bare), escalation

**Private share**:
The exact text a person approved, posted from their private follow-up into the location's thread as a
bot message with who shared it, parsing off, recorded in `slack/private_shares` (ADR 0214). Not
automatically part of the location's conversation or memory.
_Avoid_: summary (the text is the answer itself), cross-post, forward

**Home tab** (Slack):
The app's Home view for one person, published fresh on every open: whether they are linked, and the
enabled locations Slack says they are in, each with the connections it reaches by name (ADR 0213).
_Avoid_: dashboard, App Home (Slack's name for the whole surface, Messages tab included)

**Location administration**:
What an operator changes about a channel's locations from the console — enable, disable, the location's
roles, direct grants and direct denies (each edited only when named, a deny kept), binding a
connection (the location's own grant by a consent the operator completes, or a *location binding* of a
shared credential) and unbinding it — through `Channel.administer`, under `admin:channels:manage`
and, for roles and scopes, the project's users or scopes permission too, stamped with the operator
(ADR 0198, ADR 0202, ADR 0204). Never from inside Slack.
_Avoid_: channel settings, Slack admin, slash commands

**Location reads**:
What the console reads about one place apart from its description — its conversation index and its
memory — and the one write beside them, forgetting a memory entry; each behind its own console
permission and token scope, each for the location's service account as the channel's records name it, so all of that account's locations together
(`Channel.location_reads`, ADR 0209). Never a transcript: that is the conversation viewer's.
_Avoid_: location inspection, channel data, location export

**Holds** (a location's):
What a location's service account reaches in effect — its roles' scopes plus its direct grants, minus its direct
denies — shown for reading beside the three parts an editor changes (ADR 0204); never rebuilt into
those parts.
_Avoid_: permissions (bare), access (bare), scopes (bare, for the parts)

**Automatic location**:
A public or private Slack channel that became a location on the first message addressed to the bot
there, because the application turned the policy on (`slack(auto_enable_channels=True)`, ADR 0207):
created once, on the default service account, its row saying *enabled by the automatic policy* and who
wrote the message. Never a group DM, never a location that already has a row; from then on it is a
location like any other.
_Avoid_: auto-joined channel (the bot joins nothing), self-enabled location, default location

**Service account role**:
The project role a new service account starts with (`slack(service_account_role=...)`): a name from the
project's own role vocabulary, mapped to scopes like any role — the examples map `slack-location` to none
— and never a builtin with privileges of its own (ADR 0197).
_Avoid_: channel role, default permissions, bot role

**Agent session**:
A Slack thread's session in Slack's agent experience — `processing` while the agent works (Slack's
loading state and its Stop button), `active`, `suspended` while a confirmation waits, `closed` —
driven by the turn running in the thread, with the legacy assistant status line as its fallback
(ADR 0200).
_Avoid_: Slack thread (that is the conversation), conversation session, SDK session

**Active turn**:
One piece of work running in a Slack thread — a message's turn or a confirmation's resume — holding
the thread, the *requester* (the Slack person whose message or click started it) and, apart from
them, the principal it executes as; what a native Stop is matched to and cancels (ADR 0200).
_Avoid_: running turn (bare), job, task (a task card is the renderer's)

**Native Stop**:
Slack's Stop on a working session (`agent_session_stopped`): allowed for the requester by default,
it cancels the active turn's `TurnHandle` — the SDK run torn down, the delivered prefix recorded as a
cancelled turn — and the reply ends as stopped (ADR 0200). Where several instances share the store, a
Stop reaching one that runs nothing of the thread is *relayed* to the one that does (ADR 0203). A
stream Slack closes on its own is not a Stop: the turn runs on (ADR 0205).
_Avoid_: cancel button, abort, interrupt (that is a tool confirmation)

**Delivered file**:
A file a turn produced, read as the turn's principal through the runtime's own authorization and
attached in the thread — at most five, ten megabytes each, documents, images and text only; one left
out is named with its reason (ADR 0205). Never a link to the server's download.
_Avoid_: artifact link, upload (bare — an upload is what a person sends), attachment

**Pick-list** / **Decline**:
How the Slack channel asks a question an interrupt carries: a one-choice `response_schema` gets a
pick-list read back against the schema kept with its token; several questions, or fields Slack can
collect, get the *answer form*; anything else, Decline only, which resumes the interrupts as
cancelled (ADR 0205, ADR 0215). A pending button like Confirm / Cancel.
_Avoid_: choice button

**Answer form**:
The modal in which the asker answers the questions a turn stopped on together — opened from *Answer
in a form*, holding only the pending token, validated against the kept schemas in the submission's
acknowledgement, spent once its resume is admitted and released for resubmission when it never
starts (ADR 0215).
_Avoid_: dialog (Slack's legacy dialogs), survey, modal (bare)

**Follow-up question**:
A next question the agent suggested (`ragbits.followup_messages`), offered to the asker as a button;
picked, it is said in a shared thread and handled as the asker's own message (ADR 0205).
_Avoid_: suggested prompt (that is the Messages tab's), quick reply

**Messaging experience**:
Which Slack experience the generated manifest declares — `agent` (`agent_view`, the default) or the
legacy `assistant` (`assistant_view`); moving an app from the second to the first cannot be undone
(ADR 0200).
_Avoid_: app mode, assistant mode (bare)

**Viewed context**:
What the person had open in Slack when they wrote (`app_context`), this workspace's entities only,
carried to the agent as `forwardedProps.slack.viewing` — data, never input to who the turn runs as
(ADR 0200).
_Avoid_: context (bare), selection, current channel

**Audience** (Slack reply):
Who can read a Slack reply, as the handler tells the renderer: *personal* — a person's own 1:1 DM,
where the reply may name their connections and the project — or *shared*, a location, where it names
nobody's personal resources (ADR 0201). Decides what the reply says, never what the turn reaches.
_Avoid_: visibility, privacy mode, channel type

**Location context line**:
The one line under a location's first answer in a Slack thread saying whose access it used — *Using
#travel's access.* — owed until an answer reached the thread
(ADR 0208). The channel writes it, never the model.
_Avoid_: disclaimer, banner, identity notice

**Recovery copy**:
The channel's own sentence for a refusal — never enabled, disabled, removed, missing a Slack scope;
unlinked, ungranted, deactivated — saying what happened, what still works and that *a ragbits operator*
can fix it (ADR 0208). Never a Slack admin, never a person's connections, never the model's words.
_Avoid_: error message, Slack admin (a Slack channel manager cannot turn the bot on)

**Task card**:
A tool call's, a subagent's or a sub-agent run's progress as Slack's own `task_update` in the reply's
chunk stream — its label and status only, details only for a personal audience, arguments and results
never (ADR 0201). A sub-agent run takes over the card of the call that delegated to it, and in a
person's own DM ends with one line of its output or its error (ADR 0247).
_Avoid_: tool message, status line (the fallback without chunks), plan

**Long answer**:
A Slack reply past the channel's `long_answer_chars`: a lead in the thread — cut at a line, fences
closed, with a note — and the whole answer uploaded beside it as a `.md` file; truncated with a note
only where the upload is refused (ADR 0178). Not an artifact: the file is the answer's own text.
_Avoid_: overflow document, attachment (an attachment is what a person sends), snippet

**Slack listener**:
An application's own bot on the Slack channel's app — handed every event of the workspace once,
able to *claim* an event so the assistant does not answer it, and owning the clicks on its own
buttons (`slack(..., listeners=[...])`, ADR 0178). Not a channel and not an agent: it runs no turn
unless it starts one.
_Avoid_: bot (bare — the bot user is the app's), workflow (what a listener may run), handler (a
channel handler serves turns)

**Pending button**:
A button the Slack channel posts that stands for state — Confirm / Cancel, Remember / No thanks —
whose value is an opaque token for a row in `slack/pending`: offered to the asker alone, claimed
once, expiring, and acted on only as the principal the turn ran as, resolved again — a location
disabled or a link revoked since resumes nothing (ADR 0178, ADR 0197). The delete button is not one: its value is signed and needs no state.
_Avoid_: action token, callback id, pending action

**Bot token provider**:
Where every Slack call takes the bot token from, at the moment of the call: the `xoxb-…` string, or a
`TokenProvider` — `RotatingBotToken` for an app with token rotation, which refreshes and stores the
token compare-and-swap on its refresh token (ADR 0178).
_Avoid_: token store, Slack credential (bare), OAuth token (the account link's is a user's)

**Headless**:
An added web channel that names no dist — `/api/config` served, no SPA, for a client that brings
its own UI. Not a separate channel, and not a server with no channel (that one serves the welcome
screen). `RAGBITS_FRONTEND_DIST` does not change it: only the dist the main file names does.
_Avoid_: API-only mode, backend mode

**Dist**:
The host app's built output a web channel serves same-origin behind every API route — named on
the channel and nowhere else (`WebChannel.set_frontend`); `None` is headless. A launcher or an agent
image hands one down as `RAGBITS_FRONTEND_DIST`, which the main file passes on.
_Avoid_: frontend dir, bundle, build (bare)

**UI payload**:
What the web channel serves as `/api/config.ui` for the host app to render around the conversation
— title, logo, welcome text, conversation starters, themes (`UIConfig`), plus the upload policy and the
console link it publishes for the application and the derived web-surface ids. The web channel's,
not the application's (ADR 0168), except those two: the console is the launcher's, beside every
channel (ADR 0196).
_Avoid_: UI config (as the app's), app settings, frontend config

**Theme name**:
What the web channel's switcher lists and a browser remembers: a base plus an optional scheme
suffix — `deepsense`, `deepsense-dark`, `deepsense-system` (follows the OS). A base is a look the host app's
bundle carries (`deepsense`, `ragbits`, `default`) or a theme extension the application added
(`app.add_theme`), whose generated stylesheet `/api/themes/{id}.css` the widget links in and keys
on `data-ragbits-theme` ([ADR 0272](../docs/adr/0272-themes-are-extensions-worn-by-the-chat-and-the-console.md)).
_Avoid_: skin, palette (that is one half of a theme)

**Host app**:
The SPA the enabled web channel declares and serves — built once at image build with every
installed web surface compiled in. The stock chat app is one; a deployment may declare another.
_Avoid_: host page (the page that embeds a widget), shell, frontend app

**Host page**:
A third-party web page that embeds the built widget or popup and may hand it an embed token.
_Avoid_: host app, parent page, iframe

**Web surface**:
What an extension contributes to the web channel: a browser-side plugin that may *fold* chosen
events into its own timeline items and may *render* — a custom event's element, an override of a
built-in block, feature UI beside the conversation. Enabled per deployment by the server, or
unconditionally by the host page.
_Avoid_: plugin (`plugins.ts` is the file name), event plugin, frontend plugin, UI extension

**Extension shell**:
What `@ragbits/chat` hands a web surface beyond the plugin context, so every feature's UI is
written the same way: the authed fetch, the feature-availability rule, workspace entries and the
surfaces (ADR 0105). A primitive every feature needs lives here, not in one feature's package.
_Avoid_: UI kit, component library, helpers (bare)

**Shell surface**:
What a web surface opens over the conversation through the shell — a *panel* (a feature's primary
view, wide), a *drawer* (a form, narrow, over a panel) or a *modal* (centred) — one of each kind
at a time across every plugin, arbitrated by the widget's surface registry.
_Avoid_: overlay (bare), dialog (the ARIA role), side sheet, popover

**Workspace entry**:
A feature's row in the workspace list — the sidebar rail's foot while the rail is mounted, the
header's overflow menu otherwise — the way into a panel, or a link out to a mounted site or the
admin console. For what acts on the person or the deployment, never on one conversation (ADR
0131); the widget's own entries follow the plugins' in both homes.
_Avoid_: sidebar item, menu item, nav link

**Conversation action**:
A labelled button in the header's action row for what is done to the open conversation from the
outside — share, report, its generated files (ADR 0142). Hidden or disabled where the
conversation is read-only or someone else's.
_Avoid_: header button, header action (the code name), toolbar item

**Turn control**:
A control in the composer bar that shapes the next run — attach, send / stop, the slash menu; in
time effort, a planning mode, the model (ADR 0142). Its value travels with the send.
_Avoid_: composer button, run option, setting (what applies to every conversation)

**Sub-agent tray**:
The strip directly above the composer listing the latest turn's sub-agent runs with their status,
live while they run and kept after the turn until the next one replaces it; a chip opens the
*sub-agent panel*, which follows one run — its text, tool calls, input and structured output — and
steps into a nested one (ADR 0244). Built into the widget, not a plugin's `composerAbove` notice.
_Avoid_: agent bar, task tray, subagent card (that is the fold's status board)

**Library build**:
The `dist/` a web-channel package or a web surface ships for a host outside `ragbits-ui build`: ESM
plus declarations behind the package's `exports`, produced by one script from the package's own
`exports` field. The host app and the deploy-time composition keep compiling sources.
_Avoid_: bundle (the host app's built output), npm package (the name, not the output), prebuilt UI

**Widget**:
The embeddable chat UI, mounted *full* (page-owning) or *embedded* (box-filling); each mounted
widget owns its own conversation, state, theme and scrolling.
_Avoid_: chat component, ChatWidget (the code name), embed

**Local transcript**:
A turn this browser streamed, kept in its IndexedDB under the signed-in user and keyed by run id,
shown in place of the server's saved copy of that turn when the conversation is opened here again
(ADR 0159). Opt-in per widget; never sent to the server.
_Avoid_: offline cache, client history, local history

**Popup**:
A messenger-style corner launcher that opens an embedded widget in a floating card whose
conversation survives closing and reopening.
_Avoid_: bubble, chat launcher, modal

**Conversation starter**:
A server-configured prompt chip offered before the first message — part of the web channel's UI
payload, beside welcome text, themes and enabled web surfaces.
_Avoid_: suggestion, quick reply, prompt template

**Desktop channel**:
The channel that puts a project's agent one hotkey away on a person's desktop (ADR 0263): the
*desktop app* on their machine and the server half it talks to — `/api/desktop/config` and
`/api/desktop/agui`, whose turns are stamped `desktop`. Off until the main file adds it —
`add_channel(desktop(...))` — and vouching for nobody: the app presents a bearer token the identity
seam recognises. It reads whether `pets` and `voice` are on and imports neither.
_Avoid_: desktop client (that is the app), tray app, launcher (Serving & Ops' word)

**Desktop app**:
The Rust binary (`channels/rb2-desktop/app`) a person downloads and points at a server: it starts
hidden, binds the hotkey and, on it, shows the *pad* — the desktop figure and a card with a box to
type into — in the bottom-right corner of the screen. Its own settings (`config.toml`,
`RAGBITS_DESKTOP_*`, flags), written by the *setup screen*, win over the server's suggestions
(ADR 0273).
_Avoid_: desktop channel (the channel is both halves), agent, widget (the web channel's)

**App download** (desktop):
The desktop app for one platform as the server hands it out — `/api/desktop/download/<platform>`, a
zip of the binary the deployment named in `desktop(downloads={...})` and a `ragbits-desktop.toml` that
names the server — linked from the web chat's account row and the console's Channels page. The app
reads that file until the setup screen has saved `config.toml` (ADR 0275). Never a credential.
_Avoid_: bundle, installer (there is none), package (a Python wheel)

**Pad** (desktop):
The desktop figure above the card the reply streams into, in the screen's bottom-right corner; shown
while the hotkey is held or after a tap, hidden by a tap, Esc or ✕.
_Avoid_: popup (the web channel's), overlay, window

**Setup screen** (desktop):
The desktop app's configuration screen — the server, signing in, the hotkey, the pet, voice — opened
on the first start, from the pad's ⚙ or with `--setup`. Signing in is the app as a public OAuth client
of the project's authorization server, with a token for `<server>/api` kept in `credentials.json`
(ADR 0273); a pasted token where the server has none.
_Avoid_: preferences, onboarding, login screen

**Sidebar** (desktop):
The system webview that grows up the screen's right edge above the pad and shows the conversation as
the web channel renders it, opened when a reply holds something the card cannot show — an image, an
artifact, a source, a plan, a confirmation, an extension's turn event (ADR 0273). Needs the web channel.
_Avoid_: panel, side panel, preview (not the web channel's conversation sidebar, which lists conversations)

**Desktop figure**:
What the desktop app shows in the corner: the person's *pet* where the server runs the `pets`
extension and they have not hidden it — the one they chose there, drawn from its own pixel frames —
and otherwise a *symbol*, the project's logo or a plain badge. The channel offers no pets of its
own.
_Avoid_: desktop pet (it is a symbol without `pets`), mascot, avatar

**Hotkey** (desktop):
The system-wide key combination — modifiers and one key joined by `+`, `Ctrl+Shift+Space` by default
— that calls up the pad: held, it records and sends what was said where voice is on; tapped, it shows
the pad to type, or hides it. The channel suggests one; the person's setting wins (ADR 0273).
_Avoid_: shortcut (inside one window), keybinding

