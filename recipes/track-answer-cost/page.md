## Goal {#goal}

A line in the log for each answer with its tokens and price, spend over time in the console, and a warning when one answer costs more than you want.

It reports what was spent. It does not stop an answer half way.

## Questions this answers {#questions}

### How do I measure what an agent answer costs?

Add up every model call of the turn, not only the last one: an agent that uses a tool calls the model at least twice. Ragbits records each call, and this recipe sums them.

Related: [Ask HN: How are people forecasting AI API costs for agent workflows?](https://news.ycombinator.com/item?id=47332177) (Hacker News), [Azure OpenAI Realtime API: Token usage from `response.done` event does not match Azure Cost Management meter data](https://stackoverflow.com/questions/79918080) (Stack Overflow).

### How do I control token costs?

Find the expensive answers first. They usually come from long histories, large tool results or attached files. The log line shows input, cached and output tokens, which tells you which it is.

Related: [Ask HN: How are you controlling Token Costs?](https://news.ycombinator.com/item?id=48869320) (Hacker News), [Ask HN: How are you controlling costs and enforcing limits for LLM calls?](https://news.ycombinator.com/item?id=47671453) (Hacker News).

### How do I limit how much one user can spend?

Limit their turns: `config.limits.turns_per_hour` is 120 in a new project, and an operator can change it in the console.

Related: [How to Limit the Usage of Key Tokens](https://stackoverflow.com/questions/79901574) (Stack Overflow).

## Run it {#run-it}

```bash
ragbits init --name my-assistant --framework pydantic_ai --recipes track-answer-cost
cd my-assistant
```

The recipe also works with `openai_agents` and `claude_agent`, and [together with other recipes](../help-centre/page.md). Set the key for your model in `.env`. Set `ANSWER_COST_WARNING_USD` too if you want a warning, for example `0.05`.

```bash
ragbits up
```

Ask something and look at the log with `ragbits logs`. Then open the console and choose Analytics.

To try the chat without a key, use Pydantic AI and add `PYDANTIC_AI_MODEL=test` to `.env`. The demo model has no price, so its answers are logged as unpriced.

## How it works {#how-it-works}

The recipe is one file with a hook that runs after each answer.

```python file="track_answer_cost.py"
```

| Part | Connects to |
| --- | --- |
| `setup(app)` | Called by `server.py`. Adds a small extension that holds the hook. |
| `after_commit` | Called by Ragbits when a turn is stored, with the turn's model calls in `ctx.llm_calls`. |
| `price_calls` | Ragbits' price list. The console uses the same one. |
| `analytics` | An installed extension. It needs no code. |

1. The agent answers. The person sees the reply before the hook runs.
2. The hook prices each call and adds them up. If any call has no known price, the answer is "unpriced", not cheaper than it was.
3. Above the limit the line is a warning, so that your log alerts can find it.

## Test it {#test-it}

1. Set `ANSWER_COST_WARNING_USD=0.000001`, restart and ask something.
2. The log has a line that starts with `Expensive answer, over $1e-06`, with the conversation's id.
3. Set the limit to `1` and ask again. The line starts with `Answer cost`.
4. Open Analytics in the console. The spend includes both answers.

If the price is `unpriced`, the model is not in the price list. See the next section.

## Change it {#change-it}

- **Where the warning goes.** `after_commit` is async. Post to a chat or a tracker there.
- **A model without a price, or your own rates.** Call `register_pricing` from `rb2.history.pricing` in `setup`.
- **What the console shows.** See the [analytics extension](../../website/pages/ext-analytics.md).

## Limits {#limits}

- **It is an estimate from list prices.** Your provider's invoice decides. Discounts and taxes are not in it.
- **Only model calls are counted.** Embeddings, speech and paid tools are not.
- **An answer that fails or is stopped can be missing or incomplete,** because the provider did not report its tokens.
- **A warning is not a cap.** Set a budget at your model provider as well.
