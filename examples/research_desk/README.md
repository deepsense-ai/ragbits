# Research desk

One orchestrator delegating to **sub-agents** written in two SDKs ([ADR 0244](../../docs.old/adr/0244-a-sub-agent-is-a-declared-agent-whose-run-streams-nested-in-the-turn.md)).

| Agent | SDK | Takes | Returns |
| --- | --- | --- | --- |
| `researcher` | Pydantic AI, with a web search tool | `Brief {question, angle}` | `Findings {headline, key_points, sources, confidence}` |
| `reviewer` | OpenAI Agents SDK | a task string (the draft and its findings) | `Verdict {verdict, problems, suggestion}` |
| `desk` | Pydantic AI | the user's message | the answer, streamed |

Each sub-agent is registered with `app.subagent(sdk_agent, name=..., description=...)` and handed
to the desk as a tool with `rb2.adapters.pydantic.subagent_tool(...)`. The sub-agent's SDK does
not have to match the orchestrator's.

What to look at:

- **The chat.** While the desk delegates, a tray above the composer lists the turn's sub-agents and
  their status. Each one opens to its own text, tool calls, input and structured output, live while
  it runs. The timeline shows a card per sub-agent where it started.
- **The console.** Behind the launcher, the **Sub-agents** page lists both with their input and
  output schemas. An operator with `admin:subagents:run` can run one on its own and read its trace.
- **The cost.** Every sub-agent model call bills the turn with `purpose="subagent"` and the
  sub-agent's name as `agent_id`.

## Run

```bash
export OPENAI_API_KEY=...
mise run dev research_desk        # behind the launcher, with the console
uv run examples/research_desk/server.py   # bare, at http://127.0.0.1:8100
```
