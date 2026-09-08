# Travel agent (OpenAI Agents SDK)

The OpenAI Agents SDK counterpart of [`../pydantic_travel/`](../pydantic_travel/README.md) — the
same flight-research agent, same two tools, so you can compare the two SDKs on one scenario:

- **`update_plan`** — a scratchpad tool the model calls to lay out its research steps up front
  and check them off as it goes. Printed to stdout every time it changes, and folded into the
  frontend's live plan card by the `plan_tool` plugin.
- **`web_search`** — plain DuckDuckGo search (via `ddgs`, no API key required) that the agent
  uses to look up live flight routes, prices, and booking sites.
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


## Run it

```bash
mise r examples:openai-travel
```

Starts the AG-UI server (`server.py`) and the chat frontend together, then opens
http://localhost:5173 to chat in the browser.

Needs `OPENAI_API_KEY`. No database service: history persists to an embedded database file
created on first run. A
repo-root `.env` is picked up automatically if present — it also needs `GOOGLE_CLIENT_ID` /
`GOOGLE_CLIENT_SECRET` (the app declares the Google Calendar connection unconditionally, and
`RagbitsApp.fastapi()` validates every declared connection at boot).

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

## `agent.py`

The standalone agent, runnable on its own — not wired into the `ragbits` workspace or its
embedded-database-backed history store. Carries its own [PEP 723](https://peps.python.org/pep-0723/)
inline dependency block, so `uv run` executes it directly with no prior `uv sync`:

```bash
uv run examples/openai_travel/agent.py "Warsaw to Lisbon, 2 adults, next Friday for 4 days"
```

Runs as an interactive chatbot: your first message can be passed as CLI args, then it keeps
prompting for follow-ups in the same conversation until you type "exit" or "quit" (or hit
Ctrl-D). Model defaults to `gpt-4o-mini`; override with `OPENAI_AGENTS_MODEL`.

## `server.py`

The same agent served through the `ragbits` AG-UI stack — this one *does* use the workspace
(run `uv sync` first — no database service needed; the server creates its embedded database file on first run):

```bash
uv run examples/openai_travel/server.py     # AG-UI server on http://127.0.0.1:8100
cd channels/web && npm run dev:chat             # ragbits chat UI on http://localhost:5173
```

Like the Pydantic example, this registers the agent via `@app.agent(name=..., framework="openai_agents")`
(served by `OpenAIFunctionAdapter`) rather than the class-adapter "bring your own `agents.Agent`"
shape — the function path is what lets the agent function build a fresh `agents.Agent` per turn
(`build_travel_agent(extra_tools=...)`) with that turn's resolved Google Calendar tools attached, which
a build-once-at-startup class adapter can't do (it can't close over a per-turn credential). The
`rb2-adapters-openai` package translates the SDK's native event stream to AG-UI events and the
serving layer streams + persists everything (event log, agent memory, usage) per turn.
