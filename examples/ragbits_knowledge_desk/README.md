# Knowledge desk (a ragbits v1 application, unmodified)

The proof that **v1 applications run on v2**. `chat.py` is a v1 `ChatInterface` — the class you
would point `ragbits api run chat:KnowledgeDesk` at — and it does not import rb2 anywhere.
`server.py` adds the web channel and mounts it in one line:

```python
app = rb2.create_app().add_channel(WebChannel())
serve_chat_interface(app, KnowledgeDesk, name="knowledge_desk")
```

The distribution carries two levels — `ragbits` (a v1 `Agent` driven by a ragbits-shaped server
function) and `ragbits_chat` (a whole v1 application, mounted). This example is the second: it
rewrites nothing at all.

## What it exercises

The desk answers documentation questions from a small in-file corpus, using the v1 surface an app
of this shape actually uses — each mapping onto something the ragbits frontend already renders:

| v1 call | what you see |
| --- | --- |
| `create_live_update` | a progress card that flips from "Searching the docs" to the hit count |
| `create_reference` | the cited pages, as source cards under the answer |
| `create_text_response` | the answer, streamed token by token |
| `create_usage_response` | the per-model token/cost strip |
| `create_state_update` | the topics you have already covered, remembered across turns |
| `create_followup_messages` | suggested next questions, drawn from the topics you have *not* covered |
| `ui_customization` | the welcome title, message and starter questions |

The state round-trip is the one worth watching: in v1 `ChatContext.state` lives on the client and
is echoed back with every request. Here the server owns the conversation, so the `ragbits_chat`
serve extension keeps the state in its own table and commits it inside the turn's transaction —
ask about two different topics and the follow-up suggestions shrink accordingly, across a page
reload.

## Run it

```bash
mise r examples:ragbits-knowledge-desk
```

Starts the AG-UI server (`server.py`) and the chat frontend together, then opens
http://localhost:5173.

Needs `OPENAI_API_KEY` (LiteLLM routes `gpt-4o-mini` by default; override with `RAGBITS_MODEL`).
No database service: storage is an embedded file created on first run.

Set `RAGBITS_SECRET_KEY` for anything long-lived — v1 signs its state updates with it, and an
ephemeral key is regenerated on every restart.

Or run the pieces separately:

```bash
uv run examples/ragbits_knowledge_desk/server.py   # AG-UI server on http://127.0.0.1:8100
cd channels/web && npm run dev:chat                    # chat UI on http://localhost:5173
```

## What else carries over

- **`save_feedback`** — notified whenever a rating lands. rb2-feedback stays the store of record;
  the v1 app keeps receiving what it did on v1. `KnowledgeDesk` declares no `feedback_config`, so it
  gets ragbits's defaults (both thumbs on) — an interface that *does* set one has it mirrored exactly,
  disabled thumbs included.
- **`history_persistence`** — run as an **export** rather than a second source of truth: mounting
  takes the strategy off the interface (so v1's own pre-commit call cannot fire) and the
  `ragbits_chat` extension runs `save_interaction` *after* the turn commits.
- **`upload_handler`** — ragbits carries uploads inline on the run rather than on a separate endpoint,
  so the handler is called per attachment before `chat()` runs.
- **`ChatContext.user_settings` / `timezone`** — forwarded from the client the way v1's own client
  sends them. An invalid timezone costs the turn its timezone, not the turn.
- **Tool confirmation** — a `ConfirmationRequestResponse` becomes an AG-UI run interrupt; the
  approve/deny answer comes back as `ChatContext.tool_confirmations` on the next turn.

## What does not carry over

- **`MessageIdResponse` / `ConversationIdResponse`** — ragbits mints and owns both ids.
- **`generate_conversation_summary`** — ragbits titles conversations itself, and two title sources
  would disagree.

See [`../../extensions/rb2-adapters-ragbits/README.md`](../../extensions/rb2-adapters-ragbits/README.md).
