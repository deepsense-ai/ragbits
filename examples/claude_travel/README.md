# Travel agent (Claude Agent SDK)

The Claude Agent SDK counterpart of [`../pydantic_travel/`](../pydantic_travel/README.md) and
[`../openai_travel/`](../openai_travel/README.md) — a flight-search and trip-planning agent, so you
can compare all three SDKs on one scenario. Unlike the other two, there is no standalone
`agent.py` script here — Claude's session-resume orchestration lives inside the adapter (mirrored
to the server's embedded database), so this example only exists in its `ragbits`-served form.

- **Web search / planning** — Claude's own built-in tools handle research; the system prompt in
  `server.py` steers it toward the same "lay out steps, then recommend" shape as the other two
  examples.
- **Google Calendar** (optional, per-user) — connect it from the widget's connections panel to let
  the agent add/list/cancel calendar events for the trip. See
  [`../_shared/calendar_tools.py`](../_shared/calendar_tools.py) — the same tool class the Pydantic
  and OpenAI examples use, unchanged. This is the one built **from scratch** for this SDK: Claude's
  only Python-tool mechanism is an in-process MCP server (`create_sdk_mcp_server` + `@tool`), wired in
  per turn by `rb2-adapters-claude/.../connected_tools.py::build_connection_mcp`.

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

## `server.py`

The agent served through the `ragbits` AG-UI stack (run `uv sync` first):

```bash
uv run examples/claude_travel/server.py    # AG-UI server on http://127.0.0.1:8100
cd frontend && npm run dev:chat            # ragbits chat UI on http://localhost:5173
```

Claude's adapter is a *class* adapter (`ClaudeAgentAdapter`), served via
`app.fastapi(adapters={"claude_agent": adapter})` — not the `@app.agent` function-registration path
the Pydantic and OpenAI examples use. Its session-resume orchestration (mirrored to an
embedded-database `SessionStore`) lives inside the adapter itself, so a `@app.agent(framework="claude_agent")` function
would have nowhere to plug into that state; `build_adapter` for that framework is a deliberate
`NotImplementedError` (see @nb/adr/0007).

The adapter takes the connection catalog explicitly (`ClaudeAgentAdapter(..., connections=conns)`) —
the same mechanism the serving layer already uses to hand the adapter a durable session store
(`needs_session_store`). Each turn, `ClaudeAgentAdapter._stream` resolves the current user's Google
Calendar grant, wraps the tool methods as an in-process MCP server, and attaches it via
`ClaudeAgentOptions(mcp_servers=...)` — only for a user who has connected; everyone else gets a plain
Claude turn with no calendar tools at all.
