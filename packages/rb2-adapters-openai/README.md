# rb2-adapters-openai

OpenAI Agents SDK adapter for the `ragbits` AG-UI serving layer. Imports as
`rb2.adapters.openai` (namespace package — the core `rb2` distribution stays SDK-free).

- **`OpenAIAgentAdapter`** — runs `Runner.run_streamed()` and streams token-level AG-UI events.
  Conversation memory is an opaque input-item-list blob (`memory`/`new_memory`), replayed into each
  run — the provider-agnostic continuation the history runner already uses — so this SDK needs no
  native session store.
- **`OpenAIAguiMapper`** — the hand-written OpenAI-SDK-message → AG-UI event state machine
  (the SDK has no native AG-UI support).

`init_agent`-style function registration is not implemented for this SDK yet — serve
`OpenAIAgentAdapter` directly via `create_app(adapters=...)`.

