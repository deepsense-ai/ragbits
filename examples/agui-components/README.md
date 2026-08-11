# AG-UI components demo

A demo of the **[AG-UI protocol](https://github.com/ag-ui-protocol/ag-ui)** driving an
**AG-UI-native React UI**. `server/` is a standalone FastAPI mock agent (keyword-picked
scenarios, no persistence, no ragbits Python imports) that drives the `event-browser` frontend
app: every AG-UI event type with its wire payload + rendered card, and replayable scenario logs.

## Run it

```bash
mise r examples:agui-components
```

Starts the FastAPI demo server on http://127.0.0.1:8100 and the event-browser frontend on
http://localhost:5174 together.

## `server/`

A FastAPI app that speaks the AG-UI protocol (`ag-ui-protocol`) and emits plain `ag_ui` events
plus the namespaced `ragbits.*` `CUSTOM` events the frontend's AG-UI adapter expects. Scenarios
are selected from `forwardedProps.scenario`, or inferred from a keyword in the last user message
(`image`, `think`, `plan`, `confirm`, `escalate`, `demo`); the default is `text`.

```bash
cd examples/agui-components/server
uv run uvicorn server:app --reload --port 8100
```

Endpoints:

- `POST /agui` — AG-UI `RunAgentInput` in, an SSE stream of `ag_ui` events out.
- `GET /api/config` — minimal UI config so the chat UI initialises (auth/upload/history off).
- `POST /api/feedback`, `DELETE /api/feedback`, `POST /api/bug-reports` — accepted and
  dropped. This backend has no database; the routes exist so the widget's feedback UI resolves
  instead of rolling back mid-demo. `rb2.serve` is what actually persists them.
- `GET /health` — liveness probe.

See [`docs/ag-ui.md`](../../docs/ag-ui.md) for the full scenario table and architecture.

## Frontend

The event browser (`frontend/apps/event-browser`) is fully static and needs no backend on its
own — it replays recorded fixtures. Pairing it with `server/` here lets you also drive it live
and compare against the same events rendered in the chat app:

```bash
cd frontend
npm run dev:browser   # → http://localhost:5174 (event catalog + scenario replay)
npm run dev:chat      # → http://localhost:5173 (chat UI, needs server/ running)
```
