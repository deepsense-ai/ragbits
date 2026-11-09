# Context Map

ragbits's ubiquitous language is split across six bounded contexts. Each context owns its words in
a `CONTEXT.md` at its home directory, next to the code it names; this map says which context owns
which words, which other directories each speaks for, and how the contexts touch. The
[constitution](docs.old/concepts/constitution.md) is the frame every context is written under.

*ragbits* is a working name; the tree is written so a rename is a search-and-replace.

## Contexts

- [Conversation](./core/CONTEXT.md): the turn record and everything derived from it — runs, wire
  events, the two histories, agent memory, blobs, adapters, retention, erasure
- [Serving & Ops](./launcher/CONTEXT.md): the launcher, execution providers, deployment, runtime
  scheduling, and the served instance's operational face
- [Identity](./identity/CONTEXT.md): who a request is for and what it may reach — principals,
  identity providers, tenants, owners, shares — and the launcher-side administrator, subject and
  revocation
- [Extensions](./extensions/CONTEXT.md): the mechanism an installed feature plugs in through —
  extension, spaces, roster, capability, slots, surfaces, hooks — plus each shipped extension's
  own vocabulary
- [Channels](./channels/CONTEXT.md): what a user talks to an agent *through* — the channel seam,
  the web channel, host app, web surface, widget, popup, and the Slack channel
- [Analytics](./analytics/CONTEXT.md): the launcher-only read model and the labelling vocabulary
  it exists to count — annotations, dimensions, labels, facts, pulse, spend

## Coverage

A context's home is where its file sits. Each also speaks for code that lives elsewhere; an
agent editing one of these paths reads the context named here.

| Context | Home | Also covers |
| --- | --- | --- |
| Conversation | `core/` | `channels/web/packages/agui`, `channels/web/packages/agui-react` (the fold, timeline items, scenarios); `adapters/rb2-adapters-*` |
| Serving & Ops | `launcher/` | `core/rb2/src/rb2/serve/launcher.py`; `infra/`, `docker/`, `contract/` |
| Identity | `identity/` | `core/rb2/src/rb2/core/{identity,principal}.py`, `core/rb2/src/rb2/serve/{identity,shares}.py`; `launcher/ragbits/src/{admin_auth,identity,revocation}.rs` |
| Extensions | `extensions/` | `core/rb2/src/rb2/core/{extension,capability,hooks,registration,epilogue}.py` |
| Channels | `channels/` | `core/rb2/src/rb2/core/channel.py`, `core/rb2/src/rb2/web/` |
| Analytics | `analytics/` | `core/rb2-db/analytics` (the shared calculation); `launcher/ragbits/src/analytics_layout.rs`; `launcher/console/src/analytics` |

Identity and Analytics are *contexts*, not packages: `rb2-auth` and `rb2-analytics`
are distributions under `extensions/` and contexts by vocabulary. Adapters live under
`extensions/` because they install the same way (entry points), but their words are Conversation's.

## Relationships

- **Channels → Conversation**: a channel opens runs and delivers wire events; it imports only the
  runtime.
- **Extensions → Conversation**: the roster, the per-turn capability, epilogue producers and turn
  hooks reach the turn; an extension's tables live under its own namespace.
- **Extensions ↔ Channels**: a surface is an extension part keyed by a channel id; the channel
  defines the surface's shape.
- **Identity → Conversation**: the principal, tenant, owner and shares gate every store read and
  write; the tenant comes only from the principal.
- **Identity → Serving & Ops**: the administrator gates the launcher API; the user directory is
  read through the launcher by the console.
- **Analytics → Conversation**: writes annotations inside the turn transaction (through
  `rb2-analytics`); reads turns, usage and messages in-process from the embedded history.
- **Analytics ← Serving & Ops**: the console asks the launcher, which asks the project's host
  (ADR 0127); launcher-supervised access to it comes from Identity.

## One word, two contexts

- **Agent** changes meaning across the Conversation / Serving & Ops line, on purpose. In
  Conversation an agent is the registration name an adapter answers to (`init_agent`, the roster
  unit, what a conversation is pinned to). In Serving & Ops an agent is the unit the launcher
  registers, runs and routes — one URL prefix, one host-owned record. One launcher agent may
  register several Conversation agents.
- **Role** has two owners: Identity's role is a project-local label an administrator assigns to a
  user; Analytics' role is a label's relationship to its dimension on a fact row. Each context's
  `_Avoid_` names the other. Identity's *console role* is a third and is never bare — it is a set
  of console permissions the launcher compares at its own route gates.
- **Permission** is never bare, and both halves are Identity's: a *share permission* is `read` or
  `write` on one conversation, an agent-plane word; a *console permission* names a launcher route
  gate (`admin:logs:read`, `admin:console:users:manage`) and is what a console role is built out of.
- **Provider** is never bare. Four things are called one and none of them is the same thing: an
  *execution provider* runs a project's instances (Serving & Ops); a *sign-in provider* issues a
  session to a person (Identity); an *identity provider* recognises a credential already presented
  (Identity, and not the same as the sign-in provider whose session it recognises); a *model
  provider* is the LLM vendor behind an SDK for one call (Conversation). The launcher's
  administrator seam is the fifth thing that would be called one and is not: it is the
  `AdminAuthPlugin`, and the word for what it asserts is *subject*.
- **Location** is Identity's: an account that is not a person — a shared space in a channel's medium,
  such as a Slack channel, executing as itself (ADR 0197). It is not an extension *space* (core,
  agent, channel — Extensions' word), and Channels calls the Slack side of it a *shared location*.
- **Session** is never bare across the Channels / Identity / Conversation lines: an *application
  session* is a sign-in's (Identity), an SDK session is an agent's own resume handle (Conversation),
  and an *agent session* is a Slack thread's state in Slack's agent experience (Channels, ADR 0200).
- **Gravestone** is Conversation's and is never bare: the `deleted` status an erase leaves on the
  conversation row so the erasure is visible rather than a silent absence.
