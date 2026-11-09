# Trip concierge (Pydantic AI) — the master example

One Pydantic AI agent that plans whole trips, wired to exercise **every feature the framework
offers** in a single conversation. If you want to see what `ragbits` can do, run this one.

A typical session:

1. *"Plan 10 days in Japan in October for two"* — the before-phase `intent` classifier labels the
   message `plan_trip`, so three researchers (flights / stays / activities) fan out in parallel.
   A **live subagent card** shows each one working; their usage all counts toward the turn.
2. The concierge streams its proposal, laying out its steps with the `update_plan` tool — the
   `plan_tool` frontend plugin folds those calls into a **live plan card**.
3. You attach your notes (**file upload**), refine dates and budget, and connect **Google
   Calendar** from the widget's connections panel to let it put dates on your calendar.
4. When the plan firms up, the after-phase `stage` classifier flips to `deciding` and the
   **epilogue** nudges you once: ask for the itinerary as a file and `save_itinerary` delivers a
   downloadable **markdown artifact**.

## Feature map

Every framework feature, and where it lives in this example:

| Feature | Where |
| --- | --- |
| `ragbits.create_app()` + `@app.agent` function path | `agent.py` — `trip_concierge` |
| Native Pydantic AI streaming (`run_stream_events`) | `agent.py` — concierge run |
| Tools: `@tool` (deps), `@tool_plain`, shared plain function | `agent.py` — `update_plan`, `save_itinerary`, `web_search` |
| Multi-run turn, usage accumulation (ADR 0008) | `agent.py` — `AgentRunResultEvent` per researcher |
| Live subagent-progress card (ADR 0009) | `agent.py` — `ragbits.SubagentProgress` |
| Artifacts out: downloadable files (ADR 0011) | `agent.py` — `save_itinerary` → `emit_artifact` |
| Artifacts in: file uploads (ADR 0011) | `agent.py` — `set_uploads(True)` + `_uploaded_files` → `BinaryContent` |
| Connections + per-user OAuth tools (ADR 0006) | `agent.py` — `conns.add` + `conns.tools` + `build_tools()`; class in [`../_shared/calendar_tools.py`](../_shared/calendar_tools.py) |
| Write-time annotations, `before` phase (ADR 0010) | `agent.py` — `intent`; read from `before_labels()` to pick the turn's shape |
| Write-time annotations, `after` phase (ADR 0010) | `agent.py` — `topic` (ranked), `stage` (single label) |
| Turn epilogue + custom producer (ADR 0018) | `agent.py` — `annotations_card` + `booking_nudge`, `classify_inline=True` |
| Inline `text_message` events | `agent.py` — `booking_nudge` |
| UI config from `GET /api/config` | `server.py` — the web channel's `set_welcome` / `set_conversation_starters` / `set_themes`; `agent.py` — the app's `set_uploads` |
| Structured outputs | `agent.py` — `ResearchFindings`, classifier `Literal` labels |
| Slack channel + account link (ADR 0175, ADR 0177) | `server.py` — `add_channel(slack(...))` + `declare_connection`, gated on `connections:slack` |

And the features you get **without writing a line** just by serving: embedded-database-backed dual history
with conversation list/replay/rename/delete (ADR 0002), message feedback + bug reports
(ADR 0016), Google SSO when `GOOGLE_CLIENT_ID`/`GOOGLE_CLIENT_SECRET`/`BASE_URL` are set,
OpenTelemetry/Langfuse tracing when `rb2-otel` is installed and `OTEL_ENABLED=1`
(ADR 0012), reactive context-window compaction, and client-disconnect cancellation of the
running turn (ADR 0013).

## Run it

```bash
mise r examples:trip-concierge
```

Builds the chat frontend and starts **one consolidated server** — `server.py` serves the API and
the built UI same-origin (the web channel's `set_frontend`). Open http://127.0.0.1:8100 to chat in the browser.
One origin means the Google sign-in session cookie is first-party for every fetch; splitting UI and
API across hosts (e.g. `localhost:5173` vs `127.0.0.1:8100`) breaks cookie-based sign-in.

Needs `OPENAI_API_KEY` (or `PYDANTIC_AI_MODEL=anthropic:...` + `ANTHROPIC_API_KEY`). No database
service: history persists to an embedded database file created on first run. A repo-root `.env` is picked up
automatically if present.

`GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` are **optional**. With them you get Google SSO and the
Google Calendar connection. Without them the server still starts: it prints a warning, skips
declaring the calendar connection (declaring it would fail boot-time validation), and prints an
**invitation link** — `http://127.0.0.1:8100/?invite=<token>`, a signed bearer token the chat UI
sends on every request, so anyone with the link can use the app without signing in. The link is
valid for 7 days; unless `EMBED_SIGNING_SECRET` is set, the signing secret is generated per run,
so a restart invalidates previously printed links.

### Under the launcher

```bash
mise r ragbits:demo
```

Registers this example and `pydantic_travel` as separate projects. Open the launcher on
http://127.0.0.1:8000 and follow **Analytics** to inspect each project's agents, turns, tokens,
cost, latency and annotations from its embedded database.

## `agent.py`

The agent and everything the framework does with it: the plain Pydantic AI agents (concierge,
researchers, classifiers) first, then the ragbits application built on them — `create_app()`, sign-in,
the calendar connection, the `@app.agent` function, uploads, annotations, the epilogue and the
console tools. Its module docstring is the guided tour — each numbered section names the feature,
the ADR that shaped it, and the code that wires it up.

Run on its own (workspace venv), it is a terminal chatbot with no server: the first message triggers
the research fan-out (printed instead of a card), follow-ups continue the conversation until you
type "exit" or "quit" (or hit Ctrl-D). Outside a served turn `save_itinerary` has nowhere to deliver
a file. Model defaults to `openai:gpt-4o-mini`; override with `PYDANTIC_AI_MODEL`.

```bash
uv run examples/trip_concierge/agent.py "10 days in Japan in October, two of us, mid budget"
```

## `server.py`

Imports the application from `agent.py`, adds its channels — the web channel (welcome, starter
chips, themes and the built chat UI) and the Slack channel with its account link — prints the
invitation link when Google is not configured, and serves it
(run `uv sync` first — no database service needed; the server creates its embedded database file on first run):

```bash
cd channels/web && npm run build --workspace=apps/chat   # once, or after UI changes
uv run examples/trip_concierge/server.py             # API + chat UI on http://127.0.0.1:8100
```

For UI development with hot reload, `cd channels/web && npm run dev:chat` still works — the Vite dev
server proxies `/agui`, `/api`, and `/blobs` to the backend — but Google sign-in redirects land on
the backend origin, so use the consolidated server when exercising auth.

Slack is on when `SLACK_SIGNING_SECRET`, `SLACK_BOT_TOKEN` and `SLACK_TEAM_ID` are set, with
`SLACK_CLIENT_ID` / `SLACK_CLIENT_SECRET` for the account link; a partial set fails the boot. Without
them the channel waits, and the launcher console's **Channels → Slack** page generates the Slack
app. Nobody is answered until an administrator grants `connections:slack` in the console — see
[Answer in Slack](../../docs.old/how-to/channels/answer_in_slack.md).
