# Extensions

The mechanism an installed feature plugs in through: one extension, its declared parts in three
spaces, the roster, the per-turn capability, slots, surfaces and hooks — and, under their own
headings, the words each shipped extension brings. Home of `extensions/`; also speaks for
`rb2.core.extension`, `capability`, `hooks`, `registration` and `epilogue`. Adapters live here
by packaging; their words are Conversation's.

## Language

### The mechanism

**Extension**:
One installed feature under one id that is its only name everywhere; installed means on, and it
reaches the core only through declared parts.
_Avoid_: plugin, module, feature (bare), add-on

**Extension id**:
The entry-point name that is also the `features[id]` key, the disable key, the storage namespace
and the UI plugin name; durable, because it names tables on disk.
_Avoid_: name, key, slug

**Extension space**:
The classification of an extension's parts by who consumes them — *agent space* (what it adds to
the turn and its record), *core space* (the channel-neutral API and the server's lifetime),
*channel space* (a surface, or a channel itself). A part belongs to exactly one.
_Avoid_: layer, scope, tier

**Agent-space roster**:
Which extensions one agent's turns see, and in what order, declared on the agent's
registration; it orders hooks and the capability merge and never removes an extension from the
server.
_Avoid_: allowlist, enabled extensions, disable

**Capability**:
What an extension hands the model for one turn — its tool specs and context blocks — resolved
fresh per turn for that turn's principal and merged in roster order.
_Avoid_: channel parts (`mount` / `start`), a connection, settings (not a capability), feature

**Tool spec**:
One SDK-neutral tool a capability offers — a qualified name, a description, JSON-Schema
parameters and a bound handler — rendered into each SDK's native tool by its adapter.
_Avoid_: function, tool (bare, for the spec), skill

**Tool-result screen**:
The pass over a tool's return value, taken in core when the handler is bound, that replaces a
credential with a labelled placeholder before the result reaches the model (ADR 0057). Both
handler forms are screened, so it is not an adapter's decision.
_Avoid_: filter, guard (that is the error boundary), redaction (that is the event log's)

**Context block**:
One structured piece of per-turn context a capability offers — a kind, a payload, a placement and
its own rendering to text.
_Avoid_: prompt fragment, system message, injection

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
The `/api/config` map of `features[id]` payloads — public, unauthenticated and therefore static:
it names where a feature's data lives, never the data.
_Avoid_: feature flags, config (bare), extension config

**Extra**:
An adapter's optional, guarded dependency on a feature extension (`rb2-adapters-ragbits[chat]`
on feedback and settings); a missing extra never stops an app from serving.
_Avoid_: plugin dependency, requirement

**Register / use**:
`register(app, …)` configures an installed-is-on extension with optional parameters; `app.use(obj)`
replaces one wholesale — a fork, a test double. Two paths, one meaning each.
_Avoid_: install (that is pip), enable (installed is on)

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

**Scope key**:
Which identity a grant belongs to for a resolver — the user for a per-user connection, the tenant
for a per-workspace one.
_Avoid_: owner, account, `scope_key` (as a term for OAuth scopes)

**Credential-only**:
A connection with no consent round trip — a static key the operator configured — offered to the
model without a connect flow.
_Avoid_: static connection, unauthenticated

### feedback

**Rating**:
A user's thumbs-up or thumbs-down on one assistant message, with an optional reason and note,
private to the owner on replay.
_Avoid_: feedback (bare, the extension), score, review

**Feedback sink**:
An outlet notified after a rating is stored, best-effort; never the store.
_Avoid_: feedback store, handler, webhook

### bugreports

**Bug report**:
A user-filed report or idea about the agent, kept as an operational record with its own
lifecycle: it survives the conversation's erasure, scrubbed of everything that links back.
_Avoid_: issue, ticket, feedback

### settings

**Settings**:
A user's answers to the settings form, stored per `(tenant, user)` and handed to every turn
through the `settings` slot — the agent function's argument, never a context block.
_Avoid_: preferences (bare), capability, options

**Settings form**:
The JSON-Schema form an app declares through `register`; until one is declared the extension is
inert.
_Avoid_: schema (bare), config form

### skills

**Skill**:
A named procedure an agent can follow, written as a `SKILL.md` in the deployment's skills
directory: a description the model chooses on, and a body it reads only after choosing.
_Avoid_: prompt template, saved prompt, command, playbook

**Skill set**:
Every skill one directory defines, loaded and validated when the server boots; the unit the
extension holds and builds each turn's capability from.
_Avoid_: catalog (that is connections'), registry, library

**Skill menu**:
The name-and-description list of every loaded skill, handed to the model as one system context
block — the bodies are not in it, and are read one at a time through `skills__read_skill`.
_Avoid_: skill list (bare), index, prompt (bare)

### otel

**Turn span**:
The one `agui.turn` span the telemetry extension emits per turn, filled from the turn context —
model, tokens, latency, status — in GenAI semantic conventions; no PII, no user id.
_Avoid_: trace (the whole tree), request span
