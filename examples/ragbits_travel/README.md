# Travel agent (ragbits v1)

The **ragbits v1** counterpart of [`../openai_travel/`](../openai_travel/README.md) — the same
flight-research agent, the same tools, the same prompt, so you can compare v1 against the other
SDKs on one scenario:

- **`update_plan`** — a scratchpad tool the model calls to lay out its research steps up front and
  check them off as it goes.
- **`web_search`** — plain DuckDuckGo search (via `ddgs`, no API key required) that the agent uses
  to look up live flight routes, prices, and booking sites.
- **`book_flight`** — guarded by v1's `create_confirmation_hook`. Ask the agent to book one of the
  flights it recommended and the chat UI shows an approve/deny card: v1's pause becomes an AG-UI
  run interrupt, and your answer comes back as a resume that lets the tool actually run.
- **Google Calendar** (optional, per-user) — connect it from the widget's connections panel to let
  the agent add/list/cancel calendar events for the trip. See
  [`../_shared/calendar_tools.py`](../_shared/calendar_tools.py) — the same tool class the Pydantic,
  OpenAI and Claude examples use, unchanged.

What this example is really demonstrating: **`agent.py` is untouched v1 code.** It imports
`ragbits.agents`, builds a v1 `Agent`, and knows nothing about ragbits. `server.py` is the entire
difference between running it on v1 and running it on v2.

For the other half of v1 compatibility — a whole v1 `ChatInterface` application mounted with *no*
rewrite at all — see [`../ragbits_knowledge_desk/`](../ragbits_knowledge_desk/README.md).

## Run it

```bash
mise r examples:ragbits-travel
```

Starts the AG-UI server (`server.py`) and the chat frontend together, then opens
http://localhost:5173 to chat in the browser.

Needs `OPENAI_API_KEY` (LiteLLM routes `gpt-4o-mini` by default). No database service: history
persists to an embedded database file created on first run. A repo-root `.env` is picked up
automatically if present — it also needs `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` (the app
declares the Google Calendar connection unconditionally, and `RagbitsApp.fastapi()` validates every
declared connection at boot).

## `agent.py`

The standalone v1 agent, runnable on its own. Carries its own
[PEP 723](https://peps.python.org/pep-0723/) inline dependency block, so `uv run` executes it
directly with no prior `uv sync`:

```bash
uv run examples/ragbits_travel/agent.py "Warsaw to Lisbon, 2 adults, next Friday for 4 days"
```

Runs as an interactive chatbot: your first message can be passed as CLI args, then it keeps
prompting for follow-ups in the same conversation until you type "exit" or "quit" (or hit Ctrl-D).
Model defaults to `gpt-4o-mini`; override with `RAGBITS_MODEL`.

## `server.py`

The same agent served through the `ragbits` AG-UI stack — this one *does* use the workspace (run
`uv sync` first; no database service needed):

```bash
uv run examples/ragbits_travel/server.py     # AG-UI server on http://127.0.0.1:8100
cd channels/web && npm run dev:chat              # ragbits chat UI on http://localhost:5173
```

Like the Pydantic and OpenAI examples, this registers the agent via
`@app.agent(name=..., framework="ragbits")` (served by `RagbitsFunctionAdapter`) rather than the
class-adapter "bring your own `Agent`" shape — the function path is what lets the agent function
build a fresh v1 `Agent` per turn with that turn's resolved Google Calendar tools attached.

Three v1-specific rules the adapter cannot enforce, all visible in `server.py`:

- **Build the agent inside the function.** A v1 `Agent` writes its finished history back onto
  itself and mutates a `Prompt`-instance prompt in place, so one shared instance serving concurrent
  conversations leaks one user's history into another's.
- **Terminate by yielding the `AgentResultStreaming` handle.** v1 has no result-bearing terminal
  event, so the handle is the only place the turn's memory and usage exist. Forget it and the
  conversation silently forgets the turn (the adapter logs loudly when it happens).
- **Pass `run_context()` to `run_streaming`.** v1 reads tool approvals off the run context, so
  without it `book_flight` would ask for confirmation on every single turn.

`prepare_agent(agent, agent_history)` does the rest — it injects the turn's stored history and sets
`keep_history`, which is what v1 needs to thread history into a `Prompt`-class prompt.

## Also worth trying

- **Attach an image** and ask about it. v1's `run_streaming` only takes a string, so the adapter
  puts the file in the agent's history as its own user message — see the package README.
- **Let the conversation run long.** When it outgrows the model's window the adapter compacts the
  old history into a summary and retries the turn once, instead of dead-ending
  ([ADR 0015](../../docs/adr/0015-agent-memory-is-an-append-only-journal-with-checkpoints.md)).
