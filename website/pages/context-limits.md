---
title: Context limits
eyebrow: Guide
lede: What happens when a conversation outgrows the model's context window, what each SDK's adapter does about it, and what you can configure.
---

## Why a conversation stops fitting

The agent's memory is sent to the model again on every turn, so the request grows with the conversation. Past the model's context window the provider rejects it, and every later turn would be rejected too. **Compaction** rewrites the older part of the agent's memory into something shorter so the conversation can go on.

Two mechanisms exist:

<div class="cards">
  <div class="card"><span class="id">the rescue</span><p>Reactive, and built into the adapters. Nothing is touched until the provider rejects a run as too long. Then the adapter compacts the stored memory once.</p></div>
  <div class="card"><span class="id">budgeted compaction</span><p>Proactive, for Pydantic AI, and opt-in. The history is compacted when it reaches a token budget you set, before the provider would refuse it.</p></div>
</div>

## The rescue: one per turn

When the provider rejects a run as over the context window, the adapter compacts the conversation's stored memory. What happens next depends on whether the run can be repeated safely:

1. **Nothing has reached the person yet, and the adapter owns the run.** The run is repeated once on the compacted memory. The person sees one normal turn.
2. **Part of the reply already streamed.** Repeating would show it twice. The compacted memory is saved, and the turn fails with `context_limit`.
3. **The run is your agent function's.** Its side effects have already happened, so it is never repeated. The compacted memory is saved, and the turn fails with `context_limit`.

In cases 2 and 3 the compacted memory is committed with the failed turn, so the person's next message runs against the shorter history. There is one rescue per turn: if the repeated run is rejected again, that error goes through as it is.

Detection is narrow on purpose. Only the provider's own "too long" rejection starts a rescue, because rewriting someone's stored history after an unrelated failure would lose information and fix nothing. The Pydantic AI adapter requires an HTTP `400` and the provider's wording; a `429` or a `500` that mentions the context window is not an overflow. When the failure never arrived as an HTTP error, for example because your code wrapped it, the wording alone decides. The wording of OpenAI, Azure OpenAI, Anthropic, Bedrock, Google, Mistral and Cohere is recognised. A provider whose rejection is not recognised gets no rescue, and its turns fail with an ordinary error.

## What the person sees

A failed rescue ends the turn with a `RUN_ERROR` whose code is `context_limit` and whose message says what to do. The web chat shows it as an error block headed *conversation too long*.

| Situation | Message |
| --- | --- |
| Memory was compacted, but the turn could not be repeated. | "The conversation grew past the model's context window mid-reply. Its history has been compacted to fit — please send your message again." |
| There is nothing older to fold: the latest message overflows by itself. Memory is left as it was. | "This message is too large for the model's context window on its own, so shortening the earlier conversation cannot help — please try a shorter message or a smaller attachment." |
| The summarising model failed. Memory is left as it was. | "The conversation grew past the model's context window, and it could not be summarized just now — please try again in a moment, or start a new conversation." |
| Budgeted compaction ran and the history is still over the budget. | "This conversation no longer fits the model's context, even after compacting it. Start a new chat, and paste the parts you still need." |
| Pi could not compact its own session. | "The conversation no longer fits the model's context window, and Pi could not compact it. Please start a new conversation." |

The wording differs slightly between adapters. A client of your own should render the message as given and keep the composer usable: for the first row, sending the same message again works.

## Per SDK

Each adapter uses its SDK's own way of shortening a history. How you serve the agent decides whether the turn can be repeated.

<div class="table"><table>
<thead><tr><th>Adapter</th><th>Served as</th><th>On overflow</th><th>Options</th></tr></thead>
<tbody>
<tr><td rowspan="2">Pydantic AI<br><code>rb2-adapters-pydantic</code></td><td><code>PydanticAgentAdapter</code></td><td>Folds everything before the most recent messages into a summary written by a model, then repeats the run once.</td><td><code>autocompact</code> (default <code>True</code>)<br><code>compaction_model</code> (default: the agent's own model)</td></tr>
<tr><td>agent function</td><td>Compacts memory the same way and fails the turn. The summariser is the model named in the newest stored reply, which resolves only when the name carries a provider prefix such as <code>openai:</code>.</td><td><code>compaction_model</code> on <code>PydanticFunctionAdapter</code></td></tr>
<tr><td rowspan="2">OpenAI Agents<br><code>rb2-adapters-openai</code></td><td><code>OpenAIAgentAdapter</code></td><td>Sends the stored items to the Responses API's server-side compaction and repeats the run once. Needs an OpenAI model.</td><td><code>autocompact</code> (default <code>True</code>)</td></tr>
<tr><td>agent function</td><td>Compacts memory the same way and fails the turn. The model name is read off the run's stream, so an overflow before the first model response is an ordinary error.</td><td>None</td></tr>
<tr><td>Claude Agent SDK<br><code>rb2-adapters-claude</code></td><td><code>ClaudeAgentAdapter</code></td><td><b>Nothing.</b> The SDK keeps its own session and manages its own context. The adapter has no rescue and never reports <code>context_limit</code>.</td><td>None</td></tr>
<tr><td rowspan="3">Ragbits v1<br><code>rb2-adapters-ragbits</code></td><td><code>RagbitsAgentAdapter</code></td><td>Folds the older messages into a summary written by the agent's own LLM, keeping the system message, then repeats the run once.</td><td><code>autocompact</code> (default <code>True</code>)</td></tr>
<tr><td>agent function</td><td>Shortens memory and fails the turn. With no LLM given it <b>trims</b>: the older messages are dropped and a note says how many.</td><td><code>autocompact</code> (default <code>True</code>)<br><code>compaction_llm</code> on <code>RagbitsFunctionAdapter</code>, to summarise instead of trim</td></tr>
<tr><td><code>serve_chat_interface</code></td><td>Trims memory and fails the turn. The interface owns its agent, so there is no model to summarise with.</td><td><code>autocompact</code> on <code>RagbitsChatAdapter</code></td></tr>
<tr><td>LangGraph<br><code>rb2-adapters-langgraph</code></td><td>agent function</td><td><b>Nothing.</b> The stored state is the graph's own, and the adapter neither shortens it nor reports <code>context_limit</code>: an overflow fails the turn as an ordinary error. Trim or summarise messages inside the graph.</td><td>None</td></tr>
<tr><td>Pi<br><code>rb2-adapters-pi</code></td><td><code>PiAgentAdapter</code></td><td><b>Nothing of its own.</b> Pi compacts its session itself, and the adapter records each compaction as a model call of the turn. If Pi's compaction fails on an overflow, the turn fails with <code>context_limit</code>.</td><td>None</td></tr>
</tbody></table></div>

- **What is kept.** The Pydantic AI and Ragbits summaries keep the six most recent messages word for word, extended back to the start of a user turn so that no tool call is separated from its result. Everything older becomes one summary exchange.
- **The Ragbits adapters also react to v1's own limits.** An agent configured with `max_prompt_tokens` or `max_total_tokens` raises before the provider would, and that counts as an overflow.
- **Cost.** A Pydantic AI or Ragbits summary is a model call. It is recorded with the turn's model calls, tagged `agent_id="compaction"`, on failed turns too. OpenAI's server-side compaction is a billable call that is only logged: it does not appear in the turn's usage.
- **A first turn has nothing to compact.** With no stored history the overflow is the message itself. The Pydantic AI and Ragbits class adapters say so with `context_limit` and the "too large on its own" message; elsewhere the turn fails with an ordinary error.

## Configure the rescue

An agent served as a **class adapter** takes its options where you build the adapter. The key under `adapters` is the name conversations are pinned to and must equal the adapter's `sdk`:

```python title="server.py"
import rb2
import uvicorn
from pydantic_ai import Agent
from rb2.core.config import serve_host, serve_port
from rb2.adapters.pydantic import PydanticAgentAdapter

app = rb2.create_app()
agent = Agent("openai:gpt-4o", instructions=INSTRUCTIONS)

adapter = PydanticAgentAdapter(
    agent=agent,
    compaction_model="openai:gpt-4o-mini",  # a cheaper model writes the summary; default is the agent's own
    # autocompact=False,                     # let the provider's error through untouched
)

if __name__ == "__main__":
    uvicorn.run(app.fastapi(adapters={"pydantic_ai": adapter}), host=serve_host(), port=serve_port())
```

`compaction_model` is anything a Pydantic AI `Agent` accepts: a name string or a `Model` instance.

An **agent function** registered with `@app.agent` gets its adapter built for it with the defaults in the table, and `@app.agent` has no compaction arguments. To set one, build the function's adapter yourself and pass it under the agent's name. The registration stays: it still supplies the agent's roster.

```python title="server.py"
from rb2.adapters.pydantic import PydanticFunctionAdapter


@app.agent(name="helpdesk")
async def helpdesk(user_input, agui_history, agent_history, user_context, settings):
    async with agent.run_stream_events(user_input, message_history=agent_history) as events:
        async for event in events:
            yield event


adapter = PydanticFunctionAdapter(fn=helpdesk, sdk="helpdesk", compaction_model=gateway_model)

if __name__ == "__main__":
    uvicorn.run(app.fastapi(adapters={"helpdesk": adapter}), host=serve_host(), port=serve_port())
```

Two cases call for it:

- **A Pydantic AI function whose stored model name does not resolve by itself.** The function adapter finds its summariser from the model name stored with the newest reply, and that name resolves only when it carries a provider prefix. When it does not, for example with a `Model` you built yourself for a gateway or a custom provider, the summary cannot be written and the person is told the conversation "could not be summarized just now". Pass that model as `compaction_model`.
- **A Ragbits function that should summarise instead of trim.** The equivalent is `RagbitsFunctionAdapter(fn=..., sdk=..., compaction_llm=llm)`.

Passing `adapters=` replaces every adapter the app would have built from its `@app.agent` registrations, so list all the agents you serve.

## Budgeted compaction for Pydantic AI {#budgeted-compaction}

The rescue costs the person a failed turn whenever the run cannot be repeated. `ContextManagement`, from `rb2.adapters.pydantic.context`, avoids that for a Pydantic AI agent: it measures each model request and compacts the history before sending it when it would pass a budget. It also moves large tool output out of the history. It is a library your application wires in. Choosing the Pydantic AI adapter does not turn it on.

You build one `ContextManagement` per process with a cache and a summarising model, then add a turn's capabilities to the agent's run:

```python
from rb2.adapters.pydantic.context import ContextManagement, ContextSettings

context_management = ContextManagement(
    cache=cache,  # your key-value cache with a time limit per key
    summarizer=summarizer_model,  # a pydantic_ai Model
    settings=ContextSettings(),  # the defaults below
    instructions="",  # what your summaries must keep, added to the summary prompt
)

# Per turn, where you hold the turn's TurnContext:
budget = context_management.budget(128_000)  # the model's context window, in tokens
context = await context_management.turn(ctx, budget)
async with agent.run_stream_events(
    user_input, message_history=agent_history, capabilities=context.capabilities()
) as events:
    async for event in events:
        yield event
```

<div class="note warn"><span class="glyph">!</span><p><code>turn()</code> takes the turn's <code>TurnContext</code>, which an adapter's <code>stream(ctx)</code> receives. The five-argument agent function is handed a <code>UserContext</code> instead, so budgeted compaction cannot be wired from an <code>@app.agent</code> function alone: it needs an adapter of your own around the run. See <a href="write-an-adapter.html">Write an adapter</a>.</p></div>

### How it decides

The budget is `min(window_fraction × window, cap_tokens)`: with the defaults, 90% of the model's window and never more than 200,000 tokens. A request over the budget is compacted down to 40% of it, cheapest step first:

1. Clamp an oversized assistant text or tool-call argument to its head and tail.
2. Clear the results of older tool calls, keeping the most recent ones.
3. Swap in a summary prepared in the background, which costs no model call.
4. Summarise the earlier turns with the summarising model, falling back to dropping older turns.

The turn in progress is always kept. A request is compacted at most once; if it is still over the budget, the turn ends with `context_limit`. The rescue stays in place underneath as the last resort.

| `ContextSettings` field | Default | Meaning |
| --- | --- | --- |
| `window_fraction` | `0.9` | Share of the model's window that counts as the budget. |
| `cap_tokens` | `200_000` | Upper bound on the budget, for models whose window is far larger than a chat needs. |
| `target_fraction` | `0.4` | Where compaction aims, as a share of the budget. |
| `prepare_fraction` | `0.6` | Usage after a turn from which a summary is prepared in the background. |
| `keep_tokens` | `20_000` | Recent messages, and earlier user messages, that a summary keeps word for word. |
| `clear_keep_pairs` | `3` | Tool call and result pairs that keep their result when older results are cleared. |
| `clear_min_tokens` | `5_000` | Results are cleared only when that frees at least this much. |
| `clamp_part_chars` | `40_000` | Length above which an assistant text or tool-call argument is clamped. |
| `spill_over_chars` | `20_000` | A tool result longer than this goes to the cache; the model gets a preview and a handle to read it back. |
| `spill_preview_chars` | `2_000` | Length of that preview. |
| `spill_ttl_seconds` | `3_600` | How long spilled output stays readable. |
| `summary_ttl_seconds` | `86_400` | How long a prepared summary is kept. |
| `max_background_summaries` | `2` | Summaries prepared at the same time, per process. |

`target_fraction` must be below `prepare_fraction`, and both at most 1.

### What it adds to the stream

- `ragbits.compaction`, a `CUSTOM` event with `phase` `started` and then `done`, carrying the token counts before and after and the summary. The Pydantic AI function adapter forwards it, and the web chat draws a divider at the place it ran.
- `ragbits.context_usage`, the reading for the chat's context gauge: `used_tokens`, `budget_tokens`, `window_tokens` and `resolved`. Your code yields it: `context.usage_event(messages)` builds the event.
- `context.prepare_in_background(messages)`, called after a run, prepares the summary once usage passes `prepare_fraction`.
- `await context.compact(messages, reason=MANUAL)` summarises the whole history on request. Use it to build a `/compact` command of your own; the library registers none.

### Limits to know

- You supply the model's window size. Token counts are estimates anchored on the provider's last reported usage, not a guarantee of the request's size.
- Spilled tool output lives only in your cache. When its time limit passes, the handle reads nothing and the tool has to run again.
- Prepared summaries and their unbilled spend also live in the cache. With several server processes sharing one cache, updates can race, and spend prepared for a conversation that never has another turn is never recorded.
- Cache keys join tenant and conversation id with `/`. Ids that themselves contain `/` can collide.

## Compaction and the two histories

Compaction changes what the model reads, never what the person saw. The event log, which replay, sharing, search and analytics read, is not compacted: a reload shows the whole transcript, including the turn that failed with `context_limit`. Only the agent's memory is rewritten.

A compacted memory is stored as a full new copy that replaces the earlier steps as the starting point for the next turn. The earlier steps stay on disk, which is what lets an operator trim them later with the retention purge's journal pruning (see [Retention and erasure](retention.html)). For how the two histories relate, see [The conversation record](conversation-record.html#two-histories-handled-differently).

<div class="next">
  <a href="conversation-record.html"><small>Previous</small>The conversation record</a>
  <a class="fwd" href="evaluation.html"><small>Next</small>Evaluation →</a>
</div>
