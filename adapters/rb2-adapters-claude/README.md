# rb2-adapters-claude

Claude Agent SDK adapter for the `ragbits` AG-UI serving layer. Imports as
`rb2.adapters.claude` (namespace package — the core `rb2` distribution stays SDK-free).

- **`ClaudeAgentAdapter`** — runs `query()` with durable sessions (transcripts mirrored to the
  server's embedded database via the serve layer's session store) and streams token-level AG-UI
  events.
- **`ClaudeAguiMapper`** — the hand-written Claude-SDK-message → AG-UI event state machine
  (the SDK has no native AG-UI support).

`app.agent`-style function registration is not implemented for this SDK yet — serve
`ClaudeAgentAdapter` directly via `app.add_adapter(adapter)` and `app.run()`.
