# AG-UI demo agent (server)

A standalone FastAPI app that speaks the [AG-UI protocol](https://github.com/ag-ui-protocol/ag-ui)
(`ag-ui-protocol`) and drives the ragbits chat UI in AG-UI mode. It has **no ragbits Python
imports** — it emits plain `ag_ui` events plus the namespaced `ragbits.*` `CUSTOM` events that the
UI's AG-UI adapter (`@ragbits/api-client`'s `mapToChatResponse`) expects.

## Run

```bash
cd server
uv run uvicorn server:app --reload --port 8100
```

Endpoints:

- `POST /agui` — AG-UI `RunAgentInput` in, an SSE stream of `ag_ui` events out.
- `GET /api/config` — minimal UI config so the chat UI initialises (auth/upload/history off).
- `POST /api/feedback` — accepts feedback submissions.
- `GET /health` — liveness probe.

## Scenarios

Selected from `forwardedProps.scenario`, or inferred from a keyword in the last user message
(`image`, `think`, `plan`, `confirm`, `escalate`, `demo`); the default is `text`. See
[`docs/ag-ui.md`](../docs/ag-ui.md) for the full table of events each scenario exercises.
