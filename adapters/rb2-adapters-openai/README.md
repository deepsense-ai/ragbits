# rb2-adapters-openai

OpenAI Agents SDK adapter for the `ragbits` AG-UI serving layer. Imports as
`rb2.adapters.openai` (namespace package — the core `rb2` distribution stays SDK-free).

Serve an existing `agents.Agent` with
`app.add_agent(agent, name="answer", framework="openai_agents")`. When the agent needs
the caller's tools, construct it inside the turn. Ragbits supplies input, attachments and
stored history in both cases.

```python
import rb2
from agents import Agent
from rb2.adapters.openai import build_tools


def build_agent():
    return Agent(name="Helpdesk", model="gpt-4o-mini", tools=build_tools())


app = rb2.create_app().add_agent(factory=build_agent, name="answer", framework="openai_agents")
```

## Adapter classes

- **`OpenAIAgentAdapter`** — runs `Runner.run_streamed()` and streams token-level AG-UI events.
  Conversation memory is an opaque input-item list: materialized into `ctx.memory` and replayed into
  each run — the provider-agnostic continuation the history runner already uses — and handed back as
  an `AppCut`/`AdapterCut` `MemoryOutcome`, stored as the turn's delta in the memory-journal table.
  So this SDK needs no native session store and stays on the default `JOURNALLED` memory policy.
- **`OpenAIAguiMapper`** — the hand-written OpenAI-SDK-message → AG-UI event state machine
  (the SDK has no native AG-UI support).

`app.add_agent` uses `OpenAIFunctionAdapter`. To control the call yourself, register a function
with `@app.agent(framework="openai_agents")` instead.

```python
from agents import Runner
from rb2.adapters.openai import build_input, stream_run


@app.agent(framework="openai_agents")
def answer(user_input, agent_history, user_context):
    items = build_input(user_input, user_context, agent_history=agent_history)
    return stream_run(Runner.run_streamed(agent, items))
```

`build_input` copies the prior items and appends the new user content, including images and
documents. Omit `agent_history` to get only the new content. `stream_run` forwards every event,
then the completed result for memory and usage. If you process events in your own async
generator, finish with `yield result`.
