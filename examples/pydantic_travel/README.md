# Travel agent (Pydantic AI)

A Pydantic AI agent that researches flights, with two tools:

- **`update_plan`** — a scratchpad tool the model calls to lay out its research steps up front
  and check them off as it goes. Printed to stdout every time it changes.
- **`web_search`** — plain DuckDuckGo search (via `ddgs`, no API key required) that the agent
  uses to look up live flight routes, prices, and booking sites.
- **Google Calendar** (optional, per-user) — connect it from the widget's connections panel to
  let the agent add/list/cancel calendar events for the trip. See
  [`../_shared/calendar_tools.py`](../_shared/calendar_tools.py) — the same tool class the
  OpenAI and Claude examples use, unchanged.
- **Gmail** (optional, per-user) — a second, independent Connect button on the same Google
  account: search the mailbox for booking confirmations, read one, and save a trip email as a
  **draft** (never sent — connection tools have no approval gate). See
  [`../_shared/gmail_tools.py`](../_shared/gmail_tools.py).
- **Google Drive** (optional, per-user) — save an itinerary or packing list as a Google Doc, list
  what was saved before, read one back, revise it, or hand it over as a download. Scoped to
  `drive.file`, so the agent reaches files created by or explicitly shared/opened with the OAuth
  app—not the whole Drive, and not just this conversation's files. See
  [Google's scope guide](https://developers.google.com/workspace/drive/api/guides/api-specific-auth)
  and [`../_shared/drive_tools.py`](../_shared/drive_tools.py).

  Getting a document back out is deliberately two tools, because "what does it say?" and "give me
  that document" are different requests. `read_trip_document` pulls the text into the model's
  context, for when it has to reason over it; `deliver_trip_document` exports the file and hands it
  straight to the user as a download card via
  [`rb2.emit_artifact`](../../docs/features/files-and-multimodal/blob-storage.md), returning the
  model nothing but a one-line confirmation. A tool result joins `agent_history` and is replayed on
  every later turn, so reading a document the user only wanted to *have* is a cost paid for the rest
  of the conversation.

The three Google connections share one OAuth2 client and one callback route, but stay three
connections rather than one: a grant is stored per `(user, connection_id)`, so opting into the
calendar without handing over the mailbox is a state a user can actually be in — and widening an
existing connection's scopes would read as Disconnected for everyone already on it. They are not
even in the same risk class: Drive's scope is non-sensitive, Gmail's two are restricted.

## Skills

Four house procedures the agent follows, written as files rather than paragraphs bolted onto
`agent.py`'s `SYSTEM_PROMPT` ([Skills](../../docs/features/extensions/skills.md)). They live in
[`../_shared/skills/`](../_shared/skills/) and are shared verbatim with
[`../claude_travel/`](../claude_travel/README.md), the same way the connected tool classes are: a
house procedure belongs to the travel desk, not to the SDK serving it.

- `trip_briefing/SKILL.md` — the five-section format every trip summary goes out in.
- `booking_change/SKILL.md` — what to confirm before promising anything about a booked trip.
- `baggage_and_fare_rules/SKILL.md` — how to answer an allowance or fare-condition question without
  inventing an airline's numbers.
- `visa_and_entry_docs/SKILL.md` — passport validity, visas and transit, and the rule never to state
  an entry requirement as settled fact.

Only the four descriptions reach the prompt; the bodies stay on disk until the model calls
`skills__read_skill`. Because this example takes the **agent-function** path rather than a class
adapter, `server.py` splices the menu in itself — that is the `instructions=build_context("system")`
argument on `run_stream_events`, and without it the read tool is offered while the menu is not.
Pydantic AI appends run-level instructions to the agent's own, which is what keeps `agent.py` a
standalone SDK script that knows nothing about ragbits.

Ask for *"the trip briefing for my Lisbon booking"*, *"how much is a second bag on my Lisbon
flight?"* or *"do I need a visa for Japan on a Polish passport?"* and watch the transcript: the
`skills__read_skill` call comes first, then an answer in that skill's shape.

## Run it

```bash
mise r examples:pydantic-travel
```

Starts the AG-UI server (`server.py`) and the chat frontend together, then opens
http://localhost:5173 to chat in the browser.

Needs `OPENAI_API_KEY` (or `PYDANTIC_AI_MODEL=anthropic:...` + `ANTHROPIC_API_KEY`). No database
service: history persists to an embedded database file created on first run. A repo-root `.env` is picked up
automatically if present. `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` are optional: without them
the app declares no Google connection at all and simply runs with no calendar, mail or document
tools (it prints a note saying so at startup). With them set, the Google Cloud project behind the
client also needs the **Google Calendar API**, **Gmail API** and **Google Drive API** enabled, and
each connection's scopes added to its OAuth consent screen. Only the Gmail scopes are *restricted*
— outside the project's own test users those need Google's app verification; `calendar.events` and
`drive.file` do not.

## Signing in

This example is also the repo's sign-in test bed: it states **four ways in** as a list, which is the
whole of adding a provider ([`../_shared/sign_in.py`](../_shared/sign_in.py), shared verbatim with
the OpenAI and Claude examples so all three offer the same ways in and build the same callback
URLs, and
[Browser authentication](../../docs/features/authentication-and-isolation/browser-authentication.md)).

| Provider | Comes from | On when |
|---|---|---|
| Google | `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | those are set |
| Company SSO (`corp`) | the dev issuer on `:9000`, started by `mise run server` | always — no account needed anywhere |
| Cognito (or any OIDC issuer) | `OIDC_ISSUER` / `OIDC_CLIENT_ID` / `OIDC_CLIENT_SECRET` | those are set |
| Username and password | accounts created in the console's Access tab | always |

Each is skipped rather than half-configured: a button that leads to an error page is worse than no
button. Deleting a line removes that way in from the routes, `/api/auth/providers`, the sign-in
screen and the console's create-user form at once, because all four read the one registry
([ADR 0049](../../docs/adr/0049-sign-in-providers-are-a-registry-and-identities-are-provider-scoped.md)).

To exercise SSO with no cloud account, use **Company SSO** — the dev issuer lets you type any
subject and email, which is what makes the directory rules easy to poke at. To exercise a real one,
point `OIDC_*` at your own issuer; nothing in the code changes. Note that under the launcher the
callback URL carries the agent's path prefix
(`http://localhost:8000/travel/api/auth/callback/<name>`), and that a `.env` change needs the
**launcher** restarted, not just the agent.

## `agent.py`

The standalone agent, runnable on its own — not wired into the `ragbits` workspace or its
embedded-database-backed history store. Carries its own [PEP 723](https://peps.python.org/pep-0723/)
inline dependency block, so `uv run` executes it directly with no prior `uv sync`:

```bash
uv run examples/pydantic_travel/agent.py "Warsaw to Lisbon, 2 adults, next Friday for 4 days"
```

Runs as an interactive chatbot: your first message can be passed as CLI args, then it keeps
prompting for follow-ups in the same conversation until you type "exit" or "quit" (or hit
Ctrl-D). Model defaults to `openai:gpt-4o-mini`; override with `PYDANTIC_AI_MODEL`.

## `server.py`

The same agent served through the `ragbits` AG-UI stack — this one *does* use the workspace
(run `uv sync` first — no database service needed; the server creates its embedded database file on first run):

```bash
uv run examples/pydantic_travel/server.py   # AG-UI server on http://127.0.0.1:8100
cd channels/web && npm run dev:chat             # ragbits chat UI on http://localhost:5173
```

It registers the agent with `@app.agent` on its own `rb2.create_app()` instance: the decorated function gets
`(user_input, agui_history, agent_history, user_context, settings)` and yields the native
Pydantic AI event stream; the `rb2-adapters-pydantic` package translates it to AG-UI events
and the serving layer streams + persists everything (event log, agent memory, usage) per turn.

## Annotations

This example ships `annotations.json`: two [annotation dimensions](../../docs/features/annotations/configuring-dimensions-from-the-console.md)
— `intent` (what the traveller is asking for, several labels allowed, judged on the latest message)
and `trip_purpose` (one label, judged on the conversation so far). After every turn commits, a small
model picks from each closed set and the labels are stored on the conversation: content-free, so they
outlive the transcript, and readable in the console's Analytics as `ann_intent` / `ann_trip_purpose`.

The file is a **starting point, not the source of truth**. The launcher adopts it once, the first
time this project is registered, and never reads it again — from then on the dimensions live in the
console at *travel → Annotation dimensions*, where they can be edited, tested against a sample
message, added to and deleted without touching this directory or restarting anything. Changes reach
the running server within about half a minute.

They use the same model and key as the agent (`PYDANTIC_AI_MODEL`, `OPENAI_API_KEY`). Without a key
the console reports them as *not classifying* rather than leaving you to find out from a log.
