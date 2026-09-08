# Travel agent (Claude Agent SDK)

The Claude Agent SDK counterpart of [`../pydantic_travel/`](../pydantic_travel/README.md) and
[`../openai_travel/`](../openai_travel/README.md) — a flight-search and trip-planning agent, so you
can compare all three SDKs on one scenario. Unlike the other two, there is no standalone
`agent.py` script here — Claude's session-resume orchestration lives inside the adapter (mirrored
to the server's embedded database), so this example only exists in its `ragbits`-served form.

- **Web search / planning** — Claude's own built-in tools handle research; the system prompt in
  `server.py` steers it toward the same "lay out steps, then recommend" shape as the other two
  examples.
- **Google Calendar** (optional, per-user) — add/list/cancel calendar events for the trip.
  See [`../_shared/calendar_tools.py`](../_shared/calendar_tools.py).
- **Gmail** (optional, per-user) — a second, independent Connect button on the same Google account:
  search the mailbox for booking confirmations, read one, and save a trip email as a **draft**
  (never sent). See [`../_shared/gmail_tools.py`](../_shared/gmail_tools.py).
- **Google Drive** (optional, per-user) — save an itinerary or packing list as a document, list what
  was saved before, read one back, revise it, or hand it over as a download. Scoped to `drive.file`,
  so the agent reaches only files this app created. See
  [`../_shared/drive_tools.py`](../_shared/drive_tools.py).

  All three tool classes are shared verbatim with the Pydantic and Claude travel examples, and all
  three connections declare a `required_role`, so an administrator grants `google-calendar`,
  `google-gmail` or `google-drive` in the console's Access tab before the Connect button appears
  ([ADR 0074](../../docs/adr/0074-a-connection-may-be-gated-on-an-administrator-assigned-role.md)). They share one OAuth2 client
  and one callback route (`/api/connections/callback`), so adding one needs no second redirect URI.

  The Claude wiring is the part built **from scratch** for this SDK: its only Python-tool mechanism
  is an in-process MCP server (`create_sdk_mcp_server` + `@tool`), assembled per turn by
  `rb2-adapters-claude/.../connected_tools.py::build_connection_mcp` from whatever the user has
  connected — the tool classes themselves know nothing about it.


## Skills

Four house procedures, written as files rather than paragraphs bolted onto `SYSTEM_PROMPT`
([Skills](../../docs/features/extensions/skills.md)). They live in
[`../_shared/skills/`](../_shared/skills/), beside the connected tool classes and shared with
[`../pydantic_travel/`](../pydantic_travel/README.md) for the same reason: a house procedure is a
property of the travel desk, not of the SDK serving it.

- `trip_briefing/SKILL.md` — the five-section format every trip summary goes out in.
- `booking_change/SKILL.md` — what to confirm before promising anything about a booked trip, and
  when to escalate instead.
- `baggage_and_fare_rules/SKILL.md` — how to answer an allowance, fee or fare-condition question
  without inventing an airline's numbers.
- `visa_and_entry_docs/SKILL.md` — passport validity, visas, transit, and the rule never to state an
  entry requirement as settled fact.

Only the four descriptions reach the prompt. Ask for *"the trip briefing for my Lisbon booking"* or
*"I need to move my booked flight to the 21st"* and watch the transcript: the agent calls
`mcp__capabilities__skills__read_skill` for the body first — that is core's `skills__read_skill`,
republished under the in-process MCP server this adapter attaches capability tools through — then
answers in that skill's shape. Adding a fifth skill is a new directory and no code.

One wrinkle worth knowing when you watch the transcript here: this example drives the `claude` CLI,
which brings its own built-in `Skill` tool and defers MCP tool schemas, so a turn typically shows a
wasted built-in `Skill` call, a `ToolSearch`, and then the real read. The recovery is automatic and
the skill body does arrive; an SDK deployment with the built-ins disallowed goes straight to the
tool.

## Run it

```bash
mise r examples:claude-travel
```

Starts the AG-UI server (`server.py`) and the chat frontend together, then opens
http://localhost:5173 to chat in the browser.

Needs the `claude` CLI **installed and authenticated** on this machine — the Claude Agent SDK drives
it directly, there is no `ANTHROPIC_API_KEY` env var to set here (run `claude` once interactively
first if you haven't authenticated it yet). No database service is needed —
history persists to an embedded database file created on first run. A repo-root `.env` is picked up automatically if present — it also needs
`GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` (the app declares the Google Calendar connection
unconditionally, and `RagbitsApp.fastapi()` validates every declared connection at boot).

The model defaults to `claude-haiku-4-5`; override with `CLAUDE_AGENT_MODEL`.

## Signing in

The same four ways in the Pydantic example offers, from the one list all three share
([`../_shared/sign_in.py`](../_shared/sign_in.py)) — so the callback URLs registered at each issuer
are identical across the travel examples.

| Provider | Comes from | On when |
|---|---|---|
| Google | `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | those are set |
| Company SSO (`corp`) | the dev issuer on `:9000`, started by `mise run server` | always — no account needed anywhere |
| Cognito (or any OIDC issuer) | `OIDC_ISSUER` / `OIDC_CLIENT_ID` / `OIDC_CLIENT_SECRET` | those are set |
| Username and password | accounts created in the console's Access tab | always |

Each is skipped rather than half-configured: a button that leads to an error page is worse than no
button. Redirect URIs are built from `BASE_URL`, so they follow wherever the app is served —
`{BASE_URL}/api/auth/callback/{provider}` for sign-in, and the one shared
`{BASE_URL}/api/connections/callback` for every tool connection. Under the launcher that prefix is
the agent's own (`http://localhost:8000/<name>/…`), and a `.env` change needs the **launcher**
restarted, not just the agent. See
[Browser authentication](../../docs/features/authentication-and-isolation/browser-authentication.md)
and [ADR 0049](../../docs/adr/0049-sign-in-providers-are-a-registry-and-identities-are-provider-scoped.md).

## `server.py`

The agent served through the `ragbits` AG-UI stack (run `uv sync` first):

```bash
uv run examples/claude_travel/server.py    # AG-UI server on http://127.0.0.1:8100
cd channels/web && npm run dev:chat            # ragbits chat UI on http://localhost:5173
```

Claude's adapter is a *class* adapter (`ClaudeAgentAdapter`), served via
`app.fastapi(adapters={"claude_agent": adapter})` — not the `@app.agent` function-registration path
the Pydantic and OpenAI examples use. Its session-resume orchestration (mirrored to an
embedded-database `SessionStore`) lives inside the adapter itself, so a `@app.agent(framework="claude_agent")` function
would have nowhere to plug into that state; `build_adapter` for that framework is a deliberate
`NotImplementedError` (see [ADR 0007](../../docs/adr/0007-the-adapter-seam.md)).

Nothing is handed to the adapter: the connections extension is the turn's capability provider
(ADR 0038), so each turn the runtime resolves the current user's Google Calendar grant into
`TurnContext.capabilities`, and `ClaudeAgentAdapter._stream` wraps those tool specs as an in-process
MCP server attached via `ClaudeAgentOptions(mcp_servers=...)` — only for a user who has connected;
everyone else gets a plain Claude turn with no calendar tools at all.
