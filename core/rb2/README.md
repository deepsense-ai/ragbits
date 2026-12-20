# rb2 · Ragbits v2

Serve an agent from your Python application over AG-UI. Ragbits streams replies, records
conversations and restores the agent's native memory on the next turn. Each agent can
use its own SDK and set of extensions.

Install the core and the adapter for your SDK with Python 3.10 or later.

```sh
uv add rb2 rb2-adapters-pydantic
```

The Python import is `rb2`. The `ragbits` distribution on PyPI is v1. The
[`ragbits` launcher](https://ragbits.dev/cli.html) runs projects and serves the operator console.

## Try a turn without an API key

Save this as `server.py`. Pydantic AI's test model generates synthetic replies.

```python
import rb2
from pydantic_ai import Agent
from rb2.adapters.pydantic import AgentHistory, build_input

agent = Agent("test")
app = rb2.create_app().add_channel(rb2.WebChannel())


@app.agent(name="helpdesk")
async def handle_turn(
    user_input: str, agui_history, agent_history: AgentHistory, user_context: rb2.UserContext, settings
):
    prompt = build_input(user_input, user_context)
    async with agent.run_stream_events(prompt, message_history=agent_history) as events:
        async for event in events:
            yield event


if __name__ == "__main__":
    app.run()
```

For a local test on the loopback interface, start the API with a shared development identity.
Remove `RAGBITS_AUTH_DISABLED` before exposing the service to other users.

```sh
RAGBITS_AUTH_DISABLED=1 uv run server.py
```

From another terminal, send a turn and read the stored conversation.

```sh
curl -N http://127.0.0.1:8100/agui -H 'Content-Type: application/json' -d '{
  "threadId": "demo", "runId": "turn-1",
  "messages": [{"id": "m1", "role": "user", "content": "Hello"}],
  "tools": [], "context": [], "state": {}, "forwardedProps": {"agent": "helpdesk"}
}'
curl 'http://127.0.0.1:8100/api/conversations/replay?conversation_id=demo'
```

The example serves the API headlessly. For the chat UI and console, follow
[Your first agent](https://ragbits.dev/tutorial-first-agent.html).

## Register agents

| SDK | Install with `rb2` | Registration |
| --- | --- | --- |
| Pydantic AI | `rb2-adapters-pydantic` | `@app.agent(name="helpdesk")` |
| OpenAI Agents | `rb2-adapters-openai` | `@app.agent(framework="openai_agents")` |
| LangGraph | `rb2-adapters-langgraph` | `@app.agent(framework="langgraph")` |
| Ragbits v1 | `rb2-adapters-ragbits` | `@app.agent(framework="ragbits")` |
| Claude Agent SDK | `rb2-adapters-claude` | `app.add_adapter(ClaudeAgentAdapter(...))` |
| Pi | `rb2-adapters-pi` | `app.add_adapter(PiAgentAdapter(...))` |

For a v1 `ChatInterface`, install `rb2-adapters-ragbits[chat]` and use
[`serve_chat_interface`](https://ragbits.dev/migration.html).

Register functions and adapter instances on the same app. A conversation stays with the
agent that answered its first turn. Keep the registered name stable across deployments.
For a class adapter, `sdk=` sets that name. Each channel override shares its default
agent's roster and memory format.

The five function arguments are the new text, the UI's AG-UI history, the SDK's own
history, the caller's context and per-turn settings. Each function adapter exports an
`AgentHistory` type. The [agent guide](https://ragbits.dev/agents.html) covers streaming,
the final result handle and tool integration for each SDK.

## Attachments, extensions and storage

Uploads are off by default. Call `app.set_uploads(allowed_mime_types=["image/png"])`
before building the server to accept PNGs. The server checks uploads before running the
agent. Pydantic AI and OpenAI Agents provide `build_input(user_input, user_context)`
to pass the text and files to the SDK together.

Install [extensions](https://ragbits.dev/extensions.html) for features such as feedback,
sign-in and search. Each installed extension contributes its own routes and defaults.
Use `app.configure(...)` to configure them, or `app.disable(id)` to turn one off.
The Python distributions in the v2 family require compatible v2 dependencies, starting
with `2.0.0rc1` and excluding v3.

By default, the server creates an embedded database through `rb2-db`. The
[conversation record](https://ragbits.dev/conversation-record.html) keeps what the user
saw separate from SDK memory. The runtime persists the turn's events, memory outcome
and usage together. Claude uses a mirrored session store. Journalled adapters restore
the stored SDK state independently of the UI's replay.

See [deployment configuration](https://ragbits.dev/operate-configure.html) for database
options, [backups](https://ragbits.dev/operate-backup.html) for recovery, and
[retention](https://ragbits.dev/retention.html) for purge and erasure policies.
