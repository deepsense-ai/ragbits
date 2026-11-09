# Travel agent (Pi)

The [Pi coding agent](https://pi.dev) counterpart of [`../pydantic_travel/`](../pydantic_travel/README.md),
[`../openai_travel/`](../openai_travel/README.md) and [`../claude_travel/`](../claude_travel/README.md)
— the same trip-planning agent, the same connections and skills, served by
[`rb2-adapters-pi`](../../adapters/rb2-adapters-pi/README.md). Pi has no Python SDK: the adapter
drives the `pi` CLI headlessly over `pi --mode rpc`, one process per turn, and keeps Pi's session in
the server's memory journal, so a conversation resumes after the server restarts.

- **Your own subscription.** Pi runs on whatever login it has — an API key in the environment, or a
  Claude or ChatGPT subscription stored by `pi` itself. No key is configured in this process.
- **Skills** — the four house procedures in [`../_shared/skills/`](../_shared/skills/). Only their
  descriptions reach the prompt; the agent calls `skills__read_skill` for a body. Watch the
  transcript: the call shows under exactly that name, because Pi reports a custom tool under the
  name it was registered with.
- **Google Calendar, Gmail, Drive** (optional, per user) — the connected tool classes shared
  verbatim with the other travel examples, declared only when `GOOGLE_CLIENT_ID` /
  `GOOGLE_CLIENT_SECRET` are set. A connected user's turns get the tools; nobody else's do.

How the tools reach Pi: Pi has no MCP and no Python tool API, so the adapter loads its own small
Pi extension (`rb2.adapters.pi/extension/ragbits_tools.ts`) into every Pi it starts. The extension
registers the turn's tools from a manifest; when the model calls one, the extension asks the ragbits
process over Pi's extension UI sub-protocol, and the tool runs here, with the user's identity and
credentials ([ADR 0249](../../docs.old/adr/0249-the-pi-adapter-drives-one-rpc-process-per-turn.md)).

## Run it

```bash
npm i -g @earendil-works/pi-coding-agent   # once
pi                                         # once, then /login — Claude, ChatGPT, …
pi auth check --provider anthropic         # "ready"?

PI_PROVIDER=anthropic mise r examples:pi-travel
```

Starts the AG-UI server (`server.py`) and the chat frontend together; chat at
http://localhost:5173. Or run the two halves yourself:

```bash
PI_PROVIDER=openai-codex PI_MODEL=gpt-5.6-luna uv run examples/pi_travel/server.py   # :8100
cd channels/web && npm run dev:chat                                                  # :5173
```

| Variable | Default | Meaning |
|---|---|---|
| `PI_PROVIDER` | Pi's default (`~/.pi/agent/settings.json`) | `anthropic` (Claude subscription or key), `openai-codex` (ChatGPT subscription), `openai`, `google`, … |
| `PI_MODEL` | Pi's default for the provider | a model id or pattern — `pi --list-models` lists them |
| `PI_THINKING` | `low` | `off`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max` |

No database service is needed — history persists to an embedded database file created on first
run. Signing in works as in the other travel examples ([`../_shared/sign_in.py`](../_shared/sign_in.py));
set `RAGBITS_AUTH_DISABLED=1` to try it as one local user.

Pi's built-in coding tools (`read`, `bash`, `edit`, `write`, …) are off here: a travel agent needs no
shell on the server. `PiAgentAdapter(tools=["read", "grep"], cwd=...)` turns chosen ones on.
