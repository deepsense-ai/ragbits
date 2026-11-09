# rb2-adapters-pi

[Pi coding agent](https://pi.dev) adapter for the `ragbits` AG-UI serving layer. Imports as
`rb2.adapters.pi`. Pi has no Python SDK, so the adapter drives the `pi` CLI headlessly through
`pi --mode rpc` (JSON over stdin/stdout); the distribution's only runtime requirement beyond
`ragbits` is `pi` on `PATH` (`npm i -g @earendil-works/pi-coding-agent`).

- **`PiAgentAdapter`** — runs one `pi --mode rpc` process per turn and streams token-level AG-UI
  events: text deltas, reasoning, tool calls with streamed arguments, tool results, usage per model
  call. Serve it with `app.fastapi(adapters={"pi": PiAgentAdapter(...)})`.
- **`PiAguiMapper`** — the hand-written Pi-RPC-event → AG-UI event state machine.
- **`ToolBridge`** + `extension/ragbits_tools.ts` — the turn's capability tools as Pi custom tools.
  The shipped Pi extension registers them inside Pi; each call comes back to the ragbits process over
  Pi's extension UI sub-protocol and runs there, with the turn's identity and credentials.

```python
import rb2
from rb2.adapters.pi import PiAgentAdapter

app = rb2.create_app()
adapter = PiAgentAdapter(
    provider="anthropic",  # or "openai-codex" for a ChatGPT subscription, "openai", "google", …
    model="claude-sonnet-4-5",
    thinking="low",
    system_prompt="You are a concise assistant.",
)
fastapi_app = app.fastapi(adapters={"pi": adapter})
```

## Logins and models

Pi resolves credentials itself — an API key from the environment (`ANTHROPIC_API_KEY`,
`OPENAI_API_KEY`, …) or a subscription login stored under `~/.pi/agent/auth.json` (`/login` in
interactive `pi`). `pi auth check --provider anthropic` reports whether a provider is ready, and
`pi --list-models` lists what it can run. With a subscription login the turn runs on the user's
plan, and the cost the usage card shows is what the same tokens would cost on the API.

## Memory

The adapter is `JOURNALLED`: the conversation's memory journal holds the lines of a Pi session file.
Each turn materialises them as a working-copy session file, runs Pi on it with `--session`, and
journals the lines Pi appended. A conversation therefore resumes after a restart or on another
machine, and erasure and retention cover it like any other journal. Set `session_dir=` to keep the
working copies (one per conversation) where `pi --session <file>` can open them.

## Isolation

The served Pi does not load the host's own Pi setup: no discovered extensions, skills, prompt
templates, themes, project-local resources or `AGENTS.md`/`CLAUDE.md` (`context_files=True` turns
the last back on). Built-in tools are off unless listed in `tools=` (`["read", "grep", "find",
"ls"]`, or `None` for Pi's default set) — enabling `bash`/`write`/`edit` gives the model those powers
on the server, in `cwd`.

## Cancellation, crashes, concurrency

A stopped turn sends Pi's `abort`, closes the process and keeps the user's message but not the
reply (ADR 0013). A crash fails its own turn with the tail of Pi's stderr; the next turn starts a
fresh process from the journal. Concurrent conversations are concurrent processes.

`init_agent`-style function registration is not supported — serve `PiAgentAdapter` directly. See
[ADR 0249](../../docs.old/adr/0249-the-pi-adapter-drives-one-rpc-process-per-turn.md) for the design and
`examples/pi_agent/` for a runnable server.
