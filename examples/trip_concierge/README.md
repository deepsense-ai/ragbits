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
| `rb2.create_app()` + `@app.agent` function path | `agent.py` — `trip_concierge` |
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
(ADR 0016), launcher Developer sign-in,
OpenTelemetry/Langfuse tracing when `rb2-otel` is installed and `OTEL_ENABLED=1`
(ADR 0012), reactive context-window compaction, and client-disconnect cancellation of the
running turn (ADR 0013).

## Run it

```bash
mise r examples:trip-concierge
```

Builds the chat frontend and starts the launcher. Open the printed chat URL (normally
http://127.0.0.1:8000) and choose **Developer**. On a fresh launcher, enter your email and select the
`admin` role to create the first owner. Subsequent Developer users can sign in
with their own addresses and no console role. Calendar is available only
when both `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` are configured. A model API key
is needed to generate a reply.

### Under the launcher

```bash
mise r analytics:dashboard
```

Seeds conversations and serves this example behind the launcher. Open it on
http://127.0.0.1:8000 and follow **Analytics** to inspect the project's agents, turns, tokens,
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
chips, themes and the built chat UI) and the Slack channel with its account link — and serves them behind the launcher.

Slack is on when `SLACK_SIGNING_SECRET`, `SLACK_BOT_TOKEN` and `SLACK_TEAM_ID` are set, with
`SLACK_CLIENT_ID` / `SLACK_CLIENT_SECRET` for the account link; a partial set fails the boot. Without
them the channel waits, and the launcher console's **Channels → Slack** page generates the Slack
app. Nobody is answered until an administrator grants `connections:slack` in the console — see
Answer in Slack.
