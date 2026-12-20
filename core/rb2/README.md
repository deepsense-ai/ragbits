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

agent = Agent("test")
app = rb2.create_app().add_channel(rb2.WebChannel())
app.add_agent(agent, name="helpdesk")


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
| Pydantic AI | `rb2-adapters-pydantic` | `app.add_agent(agent, name="helpdesk")` |
| OpenAI Agents | `rb2-adapters-openai` | `app.add_agent(agent, name="helpdesk", framework="openai_agents")` |
| LangGraph | `rb2-adapters-langgraph` | `app.add_agent(graph, name="helpdesk", framework="langgraph")` |
| Ragbits v1 | `rb2-adapters-ragbits` | `app.add_agent(factory=build_agent, name="helpdesk", framework="ragbits")` |
| Claude Agent SDK | `rb2-adapters-claude` | `app.add_adapter(ClaudeAgentAdapter(...))` |
| Pi | `rb2-adapters-pi` | `app.add_adapter(PiAgentAdapter(...))` |

For a v1 `ChatInterface`, install `rb2-adapters-ragbits[chat]` and use
[`serve_chat_interface`](https://ragbits.dev/migration.html).

Pass a reusable SDK object or a synchronous `factory=` that creates an agent once per turn.
The factory takes no arguments or declares `user_context` and `settings` by keyword.
Ragbits v1 requires a fresh agent with a string prompt. For LangGraph, compile a graph with a
`messages` channel and leave checkpointing off. Ragbits stores the graph state.

A conversation stays with the agent that answered its first turn. Keep the registered name
stable across deployments. For a class adapter, `sdk=` sets that name. Each channel override
shares its default agent's roster and memory format.

To control the SDK call, register a function with `@app.agent`. Declare the inputs you use
by name. Add `settings` for user preferences or `agui_history` for the messages the client
sent. Each function adapter exports an `AgentHistory` type for the SDK's own memory.
The [agent guide](https://ragbits.dev/agents.html) covers streaming,
the final result handle and tool integration for each SDK.

## Attachments, extensions and storage

Uploads are off by default. Call `app.set_uploads(allowed_mime_types=["image/png"])`
before building the server to accept PNGs. The server checks uploads before running the
agent. For Pydantic AI and OpenAI Agents, `add_agent` passes the text and files together.
Use `build_input(user_input, user_context)` to do the same in a custom function.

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
