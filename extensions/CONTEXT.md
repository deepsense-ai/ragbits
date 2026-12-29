# Extensions

The mechanism an installed feature plugs in through: the six integration kinds, one extension and
its parts grouped by who consumes them, its state, the roster, the per-turn capability, slots,
surfaces and hooks — and, under their own headings, the words each shipped extension brings. Home
of `extensions/`; also speaks for `rb2.ext` (the SDK), `rb2.core.extension`, `capability`,
`hooks`, `registration` and `epilogue`. Adapters' words are Conversation's.

## Language

### The mechanism

**Extension**:
One installed feature under one id that is its only name everywhere; installed means on (unless
the application put it behind a feature flag an operator switched off, or built itself with
`create_app(discover_extensions=False)`, where only the extensions it declares are on), and it
reaches the core only through declared parts.
_Avoid_: plugin, module, feature (bare), add-on

**Extension id**:
The entry-point name that is also the `features[id]` key, the disable key, the storage namespace
and the UI plugin name; durable, because it names tables on disk.
_Avoid_: name, key, slug

**Console action**:
An administrative action contributed by an extension, named by a console permission in that
extension's branch of the permission hierarchy.
_Avoid_: capability (that is what reaches the model), console role

**Integration kind**:
What a piece of code plugging into ragbits is, by what it plugs into — an *adapter* (the turn, from
below), an *extension* (the core), a *channel* (the core, as a transport), a *theme* (the look of
the chat and the console), a *provider* (one extension) or an *app hook* (the application) — each
with one contract, one discovery and one home.
_Avoid_: plugin (bare), integration type, extension (for an adapter or a provider)

**Theme**:
An extension whose `theme` part is a look — a light and optionally a dark palette of semantic roles,
a face and a radius — declared under `rb2.themes`, available once installed and worn only once an
application adds it (`app.add_theme`) and names it; ragbits maps it to the chat's tokens (a generated
stylesheet) and to the admin console's (tokens only, never CSS).
_Avoid_: skin, brand (for the extension), style plugin

**Palette**:
One half of a theme: the semantic roles — `accent`, `page`, `surface`, `sunken`, `ink`, `ink_muted`,
`ink_faint`, `line`, `alert`, `success`, `warning`, `accent_contrast`, `user_bubble` — each optional;
a role left unset keeps the base look's value.
_Avoid_: colour scheme (that is the light/dark/system half a theme name selects), token set

**Provider**:
An integration that fills a slot one extension defines — an identity provider for `auth`'s sign-in,
a feedback sink, a vector backend — found by the host's `rb2.<id>.<kind>` entry-point group or
handed to the host's factory; never seen by core.
_Avoid_: plugin, sub-extension, backend (bare)

**App hook**:
The application's own code against `RagbitsApp` — `app.agent`, `use_router`, `mount`, `set_epilogue`,
`set_after_reply`, a host `ChatPlugin` — never discovered; promoted to an extension once a second
application would reuse it.
_Avoid_: app extension, local plugin

**Extension SDK**:
`rb2.ext` and its submodules (`http`, `record`, `tools`, `turn`, `identity`, `files`, `config`,
`channel`, `theme`) — the only part of ragbits an extension, channel or provider imports; `rb2.adapter` is
the adapters'.
_Avoid_: ragbits internals, core API (for what an extension may import)

**Part group**:
One of `Turn`, `Data`, `Server`, `Console`, `Policy` — the frozen values an `Extension` is built
from, each with one consumer, one ordering rule and one failure contract.
_Avoid_: flat parts, extension fields

**Erasure**:
How an extension's rows follow an erase — `conversation`, `tenant`, `dependents`, or
`Erasure.retained(reason)` when rows deliberately outlive a tenant erase.
_Avoid_: erase hooks (bare), cleanup

**Extension source**:
A configured feature object with an API of its own (a connection catalog, a skill set, the memory
feature) that produces its extension with `as_extension()` and is accepted wherever an extension
is; the extension's `source` points back at it.
_Avoid_: extension subclass, configured extension (for the object)

**Extension state**:
What an extension's lifespan yields — its service object — reached by routes as
`ExtensionState(id)`, elsewhere as `runtime.extension_state(id)`.
_Avoid_: app.state slot, service locator, global

**Server context**:
What a lifespan is handed: the extension id, the database, the runtime, the background tasks and
`state_of(id)` for an extension named in `lifespan_after`.
_Avoid_: the app (for what a lifespan receives)

**Conversation reads**:
The core-space hooks on the conversation list and replay (`Server.conversation_reads`), run for
every installed extension in id order; the list hook may add sidebar sections.
_Avoid_: augment hooks on TurnHooks (their old home)

**Extension space**:
The classification of an extension's parts by who consumes them — *agent space* (what it adds to
the turn and its record), *core space* (the channel-neutral API and the server's lifetime),
*channel space* (a surface, or a channel itself). A part belongs to exactly one.
_Avoid_: layer, scope, tier

**Agent-space roster**:
Which extensions one agent's turns see, and in what order, declared on the agent's
registration (`roster=rb2.Roster.only(...)`, or `extensions=` and `rest=`); it orders hooks
and the capability merge and never removes an extension from the server.
_Avoid_: allowlist, enabled extensions, disable

**Capability**:
What an extension hands the model for one turn — its tool specs and context blocks — resolved
fresh per turn for that turn's principal and merged in roster order.
_Avoid_: channel parts (`mount` / `start`), a connection, settings (not a capability), feature

**Tool spec**:
One SDK-neutral tool a capability offers — a qualified name, a description, JSON-Schema
parameters, its tool annotations and a bound handler — rendered into each SDK's native tool by its
adapter.
_Avoid_: function, tool (bare, for the spec), skill

**Tool annotations**:
What a tool's author claims about it for the surfaces that show it — a title, a group, whether it
only reads, is destructive, idempotent or reaches an open world (MCP's vocabulary), and the scope
it is gated on — each unclaimed unless said; claims a surface presents and confirms on, never
enforced.
_Avoid_: annotations (bare — that is Analytics' word for a turn's labels), metadata, hints, tool display

**Unspecified output**:
A tool declaration that declares no output schema (`output_type=rb2.UNSPECIFIED`, so
`output_schema` is `None`) — for a handler whose return annotation is an SDK envelope, such as
Pydantic AI's bare `ToolReturn`, rather than the value the model sees, and for a tool class's
methods, whose return was never part of their contract.
_Avoid_: null output (that is a declared `None` return), untyped tool

**Schema gate**:
The one check, in core, that a tool's final input schema is one every adapter can serve —
`rb2.validate_declarations`, run at boot on an application's declarations, by
`rb2.tool_console` at server start on every console tool catalog, and, through
`validation_errors`, on a producer's tool classes.
_Avoid_: annotation check (it reads the schema, not the annotations), compatibility check (bare)

**Console panel**:
A self-contained HTML document supplied by an extension through `Console.panel`. The launcher
renders it in a sandboxed frame on the Plugins page for operators with feature read access.

**Console tool catalog**:
The tools an application or an extension (`Extension.console_tools`) lets an operator list and call
from the console's Tools page, each bound by its owner for that operator; the application's catalog
lists first and owns a name it shares. `rb2.DeclaredToolCatalog` is the common one: fixed
declarations and one bind function. `DeclaredToolCatalog.from_handlers` builds one from plain
functions with no hidden parameters, run as is for any operator.
_Avoid_: tool registry, tool list, console tools (bare, for the catalog)

**Tool-result screen**:
The pass over a tool's return value, taken in core when the handler is bound, that replaces a
credential with a labelled placeholder before the result reaches the model. Both
handler forms are screened, so it is not an adapter's decision.
_Avoid_: filter, guard (that is the error boundary), redaction (that is the event log's)

**Context block**:
One structured piece of per-turn context a capability offers — a kind, a payload, a placement and
its own rendering to text.
_Avoid_: prompt fragment, system message, injection

**Agent assignment**:
The `Policy` slot that may pick which registered agent a new conversation is pinned to at first
contact — one contributor, advisory, never on a continuation, and the one policy slot that follows
its extension's feature flag.
_Avoid_: agent routing, agent override, re-pinning

**Slot**:
A key in `ctx.extras` that the core names and reads and any extension may fill — `settings`,
the epilogue's annotation slot. A slot is not an extension id even when the spelling coincides.
_Avoid_: extra (bare), hook, extension key

**Turn hooks**:
The agent-space parts an extension runs around a turn — `before_turn`, `in_commit` (inside the
turn transaction, re-scoped to the extension's namespace), `after_commit`, `on_erase`.
_Avoid_: middleware, callbacks, lifecycle events

**Epilogue producer**:
An app-level hook handed the committed turn that returns wire events to append after the reply —
the annotations card, a usage summary; best-effort, under the epilogue budget, never persisted.
_Avoid_: post-processor, follow-up plugin, extension part (it is registered on the app)

**Surface**:
What an extension contributes to *one* channel, keyed by that channel's id; the channel defines
its shape, and a surface for a channel that is not enabled is ignored.
_Avoid_: API surface, HTTP surface, UI (bare)

**Feature config**:
The runtime's map of `features[id]` payloads (`AgentRuntime.current_feature_config`) — static but
for a feature flag's on/off: it names where a feature's data lives, never the data. Served to the
launcher by core at `/api/console/feature-config` whatever channels the app has, and published
publicly by the web channel in `/api/config`, so nothing per-user goes in it.
An absent id or an explicit `{"enabled": false}` means unavailable. An empty object means
available without extra settings. The feature plan records build membership in `enabled` and
the payload and flag default together in `available_by_default`. At run time,
`AgentRuntime.feature_enabled(id)` applies the current flag value. Static unavailability suppresses
routes, turn hooks, capabilities, conversation reads, agent assignment and console panels.
`Turn.hooks_when_unavailable` explicitly retains a compatibility hook, such as forwarding v1
settings when the application declares no form. Roster exclusions and operator switches still apply.
_Avoid_: config (bare), extension config

**Feature flag**:
The runtime switch an application puts one extension behind (`behind_feature_flag(ext,
default=...)` in `configure`) and an operator turns on or off from the console; off, the extension's
routes, hooks and capability are gone and `features[id]` reads `{"enabled": false}`. Never
a security slot or a channel, and never a per-user or per-tenant answer.
_Avoid_: toggle, kill switch, feature config (that is the payload), declaration (that is boot-time)

**Extra**:
An adapter's optional, guarded dependency on a feature extension (`rb2-adapters-ragbits[chat]`
on feedback and settings); a missing extra never stops an app from serving.
_Avoid_: plugin dependency, requirement

**Configure**:
`app.configure([...])` — the application's one place to state its features: typed factory results
or extension sources, `disabled(id)`, `behind_feature_flag(...)`, `in_debug(...)`. `use()` and
`disable()` are the primitives under it.
_Avoid_: install (that is pip), enable (installed is available; configuring or a flag switches),
register and declare (removed configuration methods)

**Extensions package**:
A project's `extensions/` package, one file per configured extension, each binding `extension` to
one `configure` entry; `rb2.load_extensions(package)` loads every file into `app.configure`.
A file whose name starts with an underscore is a helper, not an entry.
_Avoid_: plugins directory, extension registry

**Inert**:
Installed but not configured: the entry point answers `rb2.ext.inert(id)` or its own off state —
no routes, no hooks, `features[id]` as `{"enabled": false}` — until the application configures it.
_Avoid_: disabled (that is the application's or the operator's switch), off (bare)

### connections

**Connection**:
A capability an app declares on the connections catalog — a third-party service the model may
call through a tool, credentialed per scope.
_Avoid_: integration, OAuth app, provider (bare)

**Grant**:
One scope's stored credential for one connection, opaque to everything but its resolver.
_Avoid_: token (bare), session, consent

**Resolver**:
The seam that turns a grant, or its absence, into a usable credential — refreshing and
persisting first if it must; a new credential shape is a new resolver, never an edit to the
router.
_Avoid_: provider, strategy, client

**Credential scope**:
Whose credential a connection holds, as its resolver declares it (`credential_scope`):
*account* — every account a grant of its own under a key of its own (a per-user OAuth grant) — or
*shared* — one credential for many accounts (a tenant-wide grant, a static project key). A resolver
that declares neither is held by no location.
_Avoid_: scope (bare — that is a gate's name), scope kind (OAuth2Resolver's own field), grant type

**Location binding**:
A shared location's deliberate use of a shared credential — a row of the location's own an operator wrote,
deleted by an unbind without touching the credential. A per-account credential needs
none: the location's own grant is its binding.
_Avoid_: shared grant, delegation, copy of a grant

**Authorization generation**:
A counter per grant (and per location, and per location binding) that every revocation — a Disconnect, an
unbind, a disabled location — bumps in the same transaction; a consent's state, a binding, a callback's
grant and a refresh each land only on the generation they read first.
_Avoid_: version (bare), epoch (the table's name), nonce

**Named shared credential**:
One of several shared credentials a connection declares for locations — a production key, a sandbox —
chosen by label per location and resolved for that location alone (`SharedCredential`). A person's
turn never uses one; it uses the connection's own resolver.
_Avoid_: credential profile, account (a location's own grant is per account), environment

**Passive presence**:
Whether a credential is configured, told without resolving it — a stored grant, or a static key's
variable (`PassivePresence`). What a console listing reads; a resolver that cannot say is
*unknown*, never called.
_Avoid_: health check, ping, available (bare)

**Grant revision**:
Which credential a grant row is: kept by a refresh, new on any other write — a consent replacing a
live grant, with or without a revocation first. A refresh lands only on the revision it
read, and a location's observation is read only while the revision it saw still holds.
_Avoid_: version (bare), generation (that is the revocation counter)

**Connection lifecycle** (a location's):
The one state a location's connection is listed in — missing permission, not configured, unavailable,
connected, pending, revoked, unbound — with the operator's last decision and what the location's own
turns last observed beside it, fenced to the credential they observed. *Connected* is a
credential present; the provider's health is unknown, and a tool call's outcome is not it.
_Avoid_: health (bare), status, available (that is presence)

**Scope key**:
Which identity a grant belongs to for a resolver — the user for a per-user connection, the tenant
for a per-workspace one.
_Avoid_: owner, account, `scope_key` (as a term for OAuth scopes)

**Credential-only**:
A connection whose credential is consumed by the application itself, not by tools the framework
builds — a static key the operator configured and the app's own client reads, or a Slack connection
declared without its tools (`tools=False`), whose user token nothing consumes. Says nothing about
whether a consent round trip exists.
_Avoid_: static connection (one case of it), unauthenticated, no-consent connection

**Merged consent**:
One consent round trip covering several connections that share a provider and a client (the
panel's *Connect all*), stored as one grant per connection so each is thereafter an ordinary
connection; a narrowed screen connects the members it covers and names the rest.
_Avoid_: bulk connect, all-scopes login, incremental authorization (the provider feature this
deliberately does not use)

**Placeholder tool**:
A tool of a connection this user may use but has not connected, offered to the model under the
real tool's name and schema: calling it runs nothing, puts a *connection prompt* in the turn and
tells the model the user must connect first.
_Avoid_: stub tool, fake tool, disabled tool

**Connection prompt**:
The `connections.required` event a placeholder tool emits, and the connect card the web channel
renders from it: *Connect X*, then *Continue* once it is connected (or, with `autoContinue`, the
reply continues by itself after a connect from the card). One per connection per turn; a placeholder
or an app's own tool emits it through `announce_connection_required`; `prompt_to_connect=False` on
the connection turns the placeholder's off.
_Avoid_: connect popup (the popup is the consent window), connection error

**Result page**:
The app's own page the consent popup is sent to, named by `connections(result_page=...)`: it shows
the connecting step and then the outcome, which it reads once under a one-time id.
Without
one, the connections router renders a plain page.
_Avoid_: callback page (the callback is the provider's redirect target), error page

**Restricted**:
Declared by `restricted=True` on a connection, or `metadata: {restricted: true}` in a skill's
`SKILL.md`: the thing is offered only to a caller holding the scope it derives from its own id
(`connections:{id}`, `skills:{name}`), and to nobody at all where no extension decides scopes.
The app
unions those scopes into the catalog it registers.
_Avoid_: private, gated on a role, required_role (the retired spelling), hidden

### feedback

**Rating**:
A user's thumbs-up or thumbs-down on one assistant message, with an optional reason and note,
private to the owner on replay.
_Avoid_: feedback (bare, the extension), score, review

**Feedback sink**:
An outlet notified after a rating is stored, best-effort; never the store.
_Avoid_: feedback store, handler, webhook

### shares

**User suggester**:
The application's answer to "who could I mean" while an owner types into the share dialog —
an async callable behind `GET /api/conversations/share-suggestions`, handed the caller's principal; the identity
seam's directory resolves exact addresses and never searches.
_Avoid_: directory search, autocomplete (that is the picker), user lookup

**Share notifier**:
An outlet told after a grant lands or an invite is parked, off the request path and
best-effort; never the store, never asked before the grant exists.
_Avoid_: notification service, webhook, share hook

**Leave**:
A recipient dropping the grant addressed to them; the owner is not asked and the org link stays.
_Avoid_: dismiss, hide, unshare (that is the owner's revoke)

### bugreports

**Bug report**:
A user-filed report or idea about the agent, kept as an operational record with its own
lifecycle: it survives the conversation's erasure, scrubbed of everything that links back.
_Avoid_: issue, ticket, feedback

### permissions

**Scope**:
A named permission an application's routes and tools gate on — an id and a description in the
catalog; ragbits ascribes it no meaning. Not the connections' *scope key*, and not an OAuth scope.
_Avoid_: permission (bare, for the id), privilege, capability (that is a turn's tools), right

**Scope catalog**:
Every scope a tenant may hold: the ones the application configured with `permissions(scopes=...)`, which
the console lists read-only, plus the custom ones an administrator added through the routes.
Administered from the launcher console's project page, never from the chat surface.
_Avoid_: registry, permission list, vocabulary (bare)

**Role mapping**:
What one role confers — a stored list of scopes that *replaces* the declared default for that
role; clearing it restores the default. Keys on `Principal.roles`, never `groups`.
_Avoid_: role hierarchy, inheritance, role permissions

**Grant / deny**:
One user's direct assignment: a scope they hold whatever their roles say, or one they never hold
whatever their roles say. A deny wins.
_Avoid_: override, exception, blacklist / whitelist

**Effective scopes**:
What a principal holds now — roles' scopes ∪ grants − denies, within the catalog — evaluated
against the store on every request and every turn, never cached.
_Avoid_: permissions (bare), entitlements, resolved roles
**Delivery**:
An application-configured outlet a stored report is handed to — a tracker issue, a chat
message, the reviewers' share — run in order after the row, best-effort, never retried.
_Avoid_: integration (bare), sink (that is feedback's), pipeline, queue

**Consented transcript**:
The text-only tail of an owned conversation a delivery sees only when the filer ticked
"include this conversation"; `None` otherwise, and nothing is read. When the filer also
selected messages it is exactly the turns holding them — never the tail, and empty when none
resolves.
_Avoid_: excerpt (that is a conversation, not a delivery's text), conversation dump, attachment

**Message selection**:
The `message_ids` a report names to share part of a conversation: user or assistant message ids
the server resolves to turns, the turn being the unit shared. It is consent to those turns only;
a delivery or console link that would reach the rest does not act on it.
_Avoid_: excerpt (that is the copy a selection is shared as), partial transcript, `message_id`
(the single message a report is *about*)

**Excerpt**:
The conversation a selected report is shared as: the selected turns copied, under an
**excerpt policy** (an allowlist of events and fields), into a new conversation the filer owns and
the reviewers are invited to, never the source. It is read-only for everyone, because its sdk is
reserved; it is listed in the filer's "Reports by you" section, outlives its source unless the
owner erases both, and erasing it takes the share back.
_Avoid_: snippet, partial share, copy (bare), the source

### files

**Generated file**:
A file the agent produced for one user — owned by the turn's principal, tied to its
conversation, versioned by parent — kept as a record in `files/*` with its bytes behind the
file-storage seam. Not an artifact, which is transcript-linked and unowned.
_Avoid_: artifact (for an owned file), document (bare), output, attachment

**Page preview**:
The PNG images of a generated file's pages, stored once at registration — handed over by the
tool or produced by the application's renderer — and served immutably.
_Avoid_: thumbnail, snapshot, render (the verb is the renderer's)

**Tombstone**:
A stored object's ref left behind when its record was removed inside a transaction, for the
cleanup pass to hand to the storage's async delete.
_Avoid_: orphan, pending delete, garbage

### onboarding

**Tour**:
The widget's guided walk over its controls, built when it starts from the ones on screen — found by
their labels and the workspace entries' test ids. Offered unprompted to a person whose *onboarding milestone*
is unset; finishing or dismissing it sets the milestone.
_Avoid_: onboarding (the extension, not the walk), walkthrough, joyride

**Onboarding milestone**:
That a person finished the tour — one row per `(tenant, user)`, kept by the server so it follows them
across devices; the first time is the one kept.
_Avoid_: user preferences, onboarding flag, completed (bare)

**Release note**:
One Markdown file per release in the directory the application declares; the newest is what *What's
new* shows, and its file stem is the id a browser remembers as seen, per application. It opens by
itself only for a browser that saw an older one; a note dated in the future waits for its day.
_Avoid_: changelog, announcement, what's-new entry

### settings

**Settings**:
A user's answers to the settings form, stored per `(tenant, user)` and handed to every turn
through the `settings` slot — the agent function's argument, never a context block.
_Avoid_: preferences (bare), capability, options

**Settings form**:
The JSON-Schema form an app supplies through `settings(form=...)`, as a pydantic model class or the
schema object it produces; until one is declared the extension is inert.
_Avoid_: schema (bare), config form

### skills

**Skill**:
A named procedure an agent can follow, written as a bundle — a `SKILL.md` in the Claude Code
format plus the files beside it — that a description chooses on and a body the reader follows only
after choosing.
_Avoid_: prompt template, saved prompt, command, playbook

**Skill bundle**:
The unit a skill is stored and moved as: one `SKILL.md` and every file beside it (`references/`,
`templates/`, `scripts/`), kept byte for byte through import and export.
_Avoid_: skill folder, package, archive (that is the zip it travels in)

**Shipped skill**:
A skill in the deployment's own directory, loaded and validated at boot, reviewed like code.
_Avoid_: built-in, system skill, global skill

**Personal skill**:
A skill one user imported, stored per `(tenant, user, name)`, private to its owner.
_Avoid_: user skill, custom skill

**Company skill**:
A skill mirrored from one of the company's repositories for the whole tenant: a **core** one is
everyone's, a **contrib** one is switched on per person.
_Avoid_: shared skill, global skill

**Marketplace**:
The panel's tab of contrib company skills, and the version of a skill that is mirrored there.
_Avoid_: store, registry, catalog

**Copy**:
A personal skill with the name of its owner's own company skill: the working copy of its next version.
_Avoid_: draft, clone, fork (that takes a new name)

**Fork**:
A new personal skill under another name, made from a company or shipped skill.
_Avoid_: copy (that keeps the name), duplicate

**Sync state**:
How a copy relates to the marketplace version: `in_sync`, `personal_ahead`, `marketplace_newer` or
`both_changed`.
_Avoid_: status (that is a submission's), diff

**Submission**:
A person's pull request that proposes a personal skill, or a new version of their company skill,
with its review state. Submitting again while it is open updates it.
_Avoid_: publication, request, proposal

**Revision**:
One immutable saved state of a personal skill — its files under one id in file storage and the
row that names it; a save makes a new one, a turn reads exactly one.
_Avoid_: version (that is the format's), draft, edit

**Invocation mode**:
Who may invoke a skill — `both`, `user`, `agent` or `neither` — folded from the format's
`user-invocable` and `disable-model-invocation`.
_Avoid_: visibility, permission, enabled

**Slash pick**:
The user's way into a user-invocable skill: `/name args` sent as the message, expanded by the
server into a turn block ahead of it.
_Avoid_: slash command, command palette, macro

**Unavailable behaviour**:
One thing a bundle asks for that this deployment does not do — a shell command, a hook, a script,
a model override — kept as data, listed once, reported in the listing, the panel and the tool result.
_Avoid_: unsupported feature, error, stripped

**Skill set**:
Every shipped skill one directory defines, loaded and validated when the server boots.
_Avoid_: catalog (that is connections'), registry, library

**Skill catalog**:
One turn's snapshot of the shipped set and the caller's personal skills, resolved by name —
personal first for a bare name, `personal/x` or `shipped/x` to be explicit.
_Avoid_: registry, index, skill list (bare)

**Skill menu**:
The name-and-description list of every model-invocable skill in the catalog, handed to the model
as one system context block — the bodies are not in it, and are read through `skills__read_skill`.
_Avoid_: skill list (bare), index, prompt (bare)

### memory

**Memory**:
One durable fact about a user, kept per `(tenant, user)` with its text encrypted, injected into
every one of their turns and outliving any conversation.
_Avoid_: agent memory (that is the journal), note (bare — a note is one type of memory), context

**Memory policy**:
The application-owned pipeline from a committed turn to a stored memory — extract, validate,
deduplicate, persist, select, render — each step overridable, the limits attributes.
_Avoid_: extractor (bare — one step of it), memory agent, writer

**Memory cipher**:
The seam a memory's text passes through on the way to and from the database; configuring one is
what turns the feature on, and enabling without one refuses to boot.
_Avoid_: encryption key (bare), codec (that is the whole-record seam)

**Memory switch**:
The user's own setting — on or off, with a consent mode kept beside it — and a per-conversation
opt-out beneath it; off stops injection and extraction together and deletes nothing.
_Avoid_: preference, toggle, disable (bare)

**Consent mode**:
What happens to a turn's candidates: `ask` stores them as memory proposals the user saves or
dismisses, `auto` saves them at once. The deployment sets the default and the allowed modes; the
user picks within them. Off is the memory switch, never a consent mode.
_Avoid_: opt-in, opt-out (user-facing words for the two modes, not names in code), approval mode

**Memory proposal**:
A candidate waiting for the person's answer before it is stored. In `ask` mode it is stored itself:
owner-keyed, its text encrypted, expiring after a week, dropped with the conversation that produced
it. On a channel the policy *proposes on* (Slack) it is live only: one `memory.proposed`
event carries the turn's candidates, and what the person accepts is validated again and stored.
_Avoid_: pending memory, suggestion, draft, candidate (one entry of a proposal is a candidate)

**Shareable memory**:
A memory its owner lets group turns use. Every memory starts private, used only in its owner's own
conversations.
_Avoid_: public memory, team memory, visible

**Group turn**:
A turn people besides the user see: on a channel the memory policy shares, or a guest's turn in a
conversation someone else owns. It renders only shareable memories, saves nothing, and carries a
`memory.group_turn` marker block so an application's prompt can say so.
_Avoid_: shared turn (bare), channel turn, public turn

**Withheld text**:
A text Ragbits's own checks keep out of memory: blank, a credential the core screen recognizes, a
text that names a password, PIN or key, or the core's redaction placeholder. The service
drops a withheld candidate, and the store refuses every write of it.
_Avoid_: secret (bare — blank text and placeholders are withheld too), blocked memory, filtered

**Memory screen**:
`MemoryPolicy.screen`, the application's redaction of one memory text before it is offered or
written: a turn's candidate, text typed in the panel, or a proposal being saved. It returns a
message naming the kinds of thing it found, quoting none of the text, or nothing to keep the text, and a text it cannot judge is kept
nowhere. It runs after Ragbits's withheld-text checks.
_Avoid_: typed-text screen, withheld markers, content filter

### search

**Conversation search**:
A literal, markdown-blind match over the visible prose of the caller's own listing — owned and
shared conversations alike — answered as one hit per conversation, nothing indexed.
_Avoid_: full-text index, history search, semantic search

### otel

**Turn span**:
The one `agui.turn` span the telemetry extension emits per turn, filled from the turn context —
model, tokens, latency, status — in GenAI semantic conventions; no PII, no user id.
_Avoid_: trace (the whole tree), request span

### workflows

**Workflow**:
An operator-run automation the application registers — id, title, configuration schema, optional
run-parameter schema, executor — and the console configures, runs and inspects through the
launcher. The feature owns the contract around it, never what it does or when it fires.
_Avoid_: bot, job (that is the adapter's), automation (bare), scheduled task

**Workflow executor**:
What performs one run: *inline* (awaited, answers with the finished run) or *background* (started
by handle and asked for status); only a background executor with `cancel` is cancellable.
_Avoid_: runner, worker, handler, scheduler

**Run handle**:
A background executor's own reference to a run it started; stored with the run, never served.
_Avoid_: job id, task id, run id (that is the feature's)

### vector store

**Vector index**:
A tenant's named collection of vector records, with one fixed dimensionality and similarity
metric, which an operator can browse and search.
_Avoid_: conversation search, memory (for the index)

**Vector record**:
One identified vector with optional source text and metadata, replaced as a whole when the same
ID is stored again within its index.
_Avoid_: memory, conversation, embedding job

### voice

**Voice**:
The extension that turns a recording into text (`/api/voice/transcriptions`) and text into audio
(`/api/voice/speech`) through a voice provider. Neither route starts a turn and nothing
is stored; a channel transcribes, then sends the text as any other message. Inert until a provider
is configured.
_Avoid_: speech mode, voice channel (it is no transport), audio extension

**Voice provider**:
A provider that fills one or both of voice's slots — a *transcriber* (speech to text) and a
*synthesizer* (text to speech) — handed to `voice(...)` or found under `rb2.voice.providers`.
`rb2-voice-mistral` (Voxtral) and `rb2-voice-elevenlabs` ship.
_Avoid_: model provider (the LLM vendor behind a turn), TTS engine, backend (bare)

**Transcriber**:
A voice provider's speech-to-text half: what a person said in a recording.
_Avoid_: STT, recognizer

**Synthesizer**:
A voice provider's text-to-speech half: a reply spoken in a voice.
_Avoid_: TTS, speaker (Conversation's word for who spoke a turn)

### pets

**Pet**:
A selectable animated companion whose frames implement the shared animation catalog.
_Avoid_: mascot (the character is a user's choice), avatar (the user's identity)

**Pet collection**:
A person's selected pet, visibility, earned achievements and administrator overrides,
scoped to their tenant. Independent of conversation content.
_Avoid_: inventory (that is the account inventory), role (pet access is cosmetic)

**Pet unlock**:
Access earned by a server-verified achievement or granted by an administrator.
A revocation overrides an achievement until access is restored.
_Avoid_: scope, permission (pet unlocks grant no application authority)

**Pet achievement**:
How a pet is earned in a successful turn: a turn count, a count of active days, or an
application's rule over the person's message words and the tools the turn called.

### breakdown

**Breakdown**:
A person's canvas for a larger piece of work broken into smaller ones — a title, a goal, a running
summary and its sections — shown docked beside the chat and anchored to the conversation it was
made in.
_Avoid_: plan, planner (the retired extension), workflow (that is the operator's automation),
project, board, canvas (bare — that is the panel)

**Home conversation**:
The conversation a breakdown was made in: where the person steers the whole and the summary is kept.
Erasing it erases the breakdown.
_Avoid_: planning chat, main conversation

**Section**:
One smaller piece of a breakdown (flights, stays, visas), with a brief, a status and its content,
filled by the home conversation and, when it needs more, by its deep dives.
_Avoid_: workstream, task, step, sub-plan, item, part

**Content**:
What a section holds: markdown in a free section, `data` in a structured one; `edited_by` says
whether the person or the assistant wrote it last.
_Avoid_: findings, notes, results (bare), output

**Template**:
An application's fixed kind of breakdown: the sections every breakdown of it has, in order, never
removed, and whether more may be added (`extensible`).
_Avoid_: blueprint, preset, kind, schema (that is a structured section's shape)

**Free breakdown**:
A breakdown whose sections the model decides from the conversation.
_Avoid_: ad-hoc plan, custom template

**Invocation**:
Who may start a breakdown of one mode (free, or one template): `agent` — the model, when the
conversation calls for it; `user` — the person, with `/breakdown`; `both`.
_Avoid_: trigger, mode (bare), auto

**Structured section**:
A template's section whose content is data validated against a pydantic schema, optionally drawn by
a **widget** — the name of an AG-UI custom renderer (`renderers.custom[widget]`).
_Avoid_: typed section, form, card (that is the transcript's change card)

**Deep dive**:
A child conversation of the home, bound to one section by its first message, `/deep-dive <id>`, in
that turn's commit; served from then on with the section's brief, shape, content and specialist, and
nested under the home in the sidebar.
_Avoid_: workstream conversation, sub-conversation, sub-agent (that is a nested run), fork
(that copies a conversation)

**Specialist**:
An expert the application declares for running a deep dive — an id, a title, when it applies and
the instructions its turns are given.
_Avoid_: persona, agent (that is a registered agent), sub-agent, role
