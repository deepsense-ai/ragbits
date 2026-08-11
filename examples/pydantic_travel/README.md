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

## Run it

```bash
mise r examples:pydantic-travel
```

Starts the AG-UI server (`server.py`) and the chat frontend together, then opens
http://localhost:5173 to chat in the browser.

Needs `OPENAI_API_KEY` (or `PYDANTIC_AI_MODEL=anthropic:...` + `ANTHROPIC_API_KEY`). No database
service: history persists to an embedded database file created on first run. A repo-root `.env` is picked up
automatically if present — it also needs `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` (the app
declares the Google Calendar connection unconditionally, and `RagbitsApp.fastapi()` validates
every declared connection at boot).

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
cd frontend && npm run dev:chat             # ragbits chat UI on http://localhost:5173
```

It registers the agent with `@ragbits.init_agent`: the decorated function gets
`(user_input, agui_history, agent_history, user_context, settings)` and yields the native
Pydantic AI event stream; the `rb2-adapters-pydantic` package translates it to AG-UI events
and the serving layer streams + persists everything (event log, agent memory, usage) per turn.
