# Agent artifacts (Pydantic AI)

Files flowing **both ways** between the user and the agent:

- **Upload → agent** — attach a document or image in the chat composer; it rides the trailing user
  message as native AG-UI multimodal content (AG-UI's multimodal is input-only), and Pydantic AI
  hands it straight to the model. The bytes are dehydrated to a tenant blob before landing in the
  event log.
- **Agent → download** — the `write_report` tool calls `ragbits.emit_artifact(...)` to hand back a
  generated markdown file. The serving layer stores the bytes in the content-addressed blob store
  and streams a `ragbits.artifact` event, which the frontend renders as a download card backed by
  the `GET /blobs/{id}` endpoint.

See [ADR 0011](../../docs/adr/0011-artifacts-and-blobs.md) for the design (uploads ride native multimodal; produced files ride
`ragbits.artifact` over a blob endpoint).

## Run it

```bash
mise r examples:agent-artifacts
```

Starts the AG-UI server (`server.py`) and the chat frontend together, then opens
http://localhost:5173. Try "Draft a one-page project brief…", or attach a text file and ask for a
summary — then download the report card the agent returns.

Needs `OPENAI_API_KEY` (or `PYDANTIC_AI_MODEL=anthropic:...` + `ANTHROPIC_API_KEY`). No database
service: history and blobs persist to an embedded database file created on first run. A repo-root `.env` is picked up
automatically if present.

## `agent.py`

The standalone agent, runnable on its own — carries its own
[PEP 723](https://peps.python.org/pep-0723/) inline dependency block, so `uv run` executes it
directly with no prior `uv sync`:

```bash
uv run examples/agent_artifacts/agent.py "Draft a one-page project brief for a mobile app"
```

Runs as an interactive chatbot; produced reports print inline (there is no upload in the CLI —
attaching files needs the web UI). `ragbits.emit_artifact` resolves to a local stub when run
standalone, so the same tool code works served or not. Model defaults to `openai:gpt-4o-mini`;
override with `PYDANTIC_AI_MODEL`.

## `server.py`

The same agent served through the `ragbits` AG-UI stack — this one *does* use the workspace (run
`uv sync` first — no database service needed; the server creates its embedded database file on first run):

```bash
uv run examples/agent_artifacts/server.py   # AG-UI server on http://127.0.0.1:8100
cd channels/web && npm run dev:chat             # ragbits chat UI on http://localhost:5173
```

It wraps the `Agent` in a `PydanticAgentAdapter` (the bring-your-own-agent flow) and calls
`app.set_uploads(True)` so the composer shows the file picker. The `rb2-adapters-pydantic`
package translates the native event stream to AG-UI events, and the serving layer streams and
persists everything (event log, agent memory, usage, artifact blobs) per turn.
