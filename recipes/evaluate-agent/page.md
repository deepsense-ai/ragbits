## Goal {#goal}

One loop from the first test to the live product: simulated users try the agent before a release, people rate the answers, an LLM judge and a rule score the recorded conversations, and one dashboard shows all three.

It measures. It does not change your prompt for you.

## Questions this answers {#questions}

### How do I test an AI agent before production?

Write down a few conversations that must work, let a simulated user play them against the real agent, and check each reply for something it must contain. Run it before each release.

Related: [Ask HN: How are you testing AI agents before shipping to production?](https://news.ycombinator.com/item?id=47325105) (Hacker News).

### How do people evaluate AI agents?

With more than one signal. A fixed check finds a broken agent, a judge compares quality over time, and ratings show what the judge misses.

Related: [Ask HN: How are people doing AI evals these days?](https://news.ycombinator.com/item?id=47319587) (Hacker News), [How to Evaluate my RAG System using Local / free tier API model](https://stackoverflow.com/questions/79939816) (Stack Overflow).

### How do I improve an agent after I find a bad answer?

Turn it into a scenario. The failure is then tested on every run, and you can see when the fix works.

Related: [Trace-to-Fix: how are you actually improving RAG/agents after observability flags issues?](https://stackoverflow.com/questions/79902381) (Stack Overflow).

## Run it {#run-it}

```bash
ragbits init --name my-assistant --framework pydantic_ai --recipes evaluate-agent
cd my-assistant
```

The recipe also works with `openai_agents` and `claude_agent`, and [together with other recipes](../help-centre/page.md). Set `OPENAI_API_KEY` in `.env`: the judge and the simulated user need it, whichever model answers.

```bash
ragbits up
```

Then follow the loop:

1. **Simulate.** In the console, open Simulations, choose "This project's agent" and start a run.
2. **Collect.** Have a few conversations and rate the answers with the thumbs.
3. **Score.** Open Evaluations, add a definition with "Helpfulness, 1 to 5" and "Words per answer", and queue a run. Set it to online to score each new conversation.
4. **Look.** Open Analytics for the three together, and Reports for what people wrote.
5. **Repeat.** Add the worst conversation to `scenarios.json`, fix the agent, and simulate again.

To try it without a key, use Pydantic AI and add `PYDANTIC_AI_MODEL=test` to `.env`. The simulated user then repeats each goal, the demo replies fail the scenarios, and the judge is shown as not ready.

## How it works {#how-it-works}

The recipe is one file with the metrics, the simulation target and the dashboard.

```python file="evaluate_agent.py"
```

The scenarios for the command line are in this file. `expected` is the text a reply must contain.

```json file="evaluate_agent_data/scenarios.json"
```

| Part | Extension | What it needs from the others |
| --- | --- | --- |
| `_target` | `simulations` | The app itself, through `keep_target_open`, so the real tools and instructions are tested. |
| `METRICS` | `evaluations` | The recorded conversations. |
| `extensions/feedback.py` | `feedback` | Nothing. A new project already has it. |
| `LAYOUT` | `analytics` | The datasets the other three publish. |

1. A simulated conversation runs in this process on a temporary database, so it never appears among real ones.
2. The simulated user sees the persona and the goal, and never the expected text.
3. An evaluation reads conversations from the record. It does not call your agent again.
4. A judge that fails stores an error, not a low score.

## Test it {#test-it}

Play every scenario from the command line. It exits with 1 when one fails, so CI can run it:

```bash
uv run python -c "from recipes.evaluate_agent import main; main()"
```

```text
passed: Keeps track of the conversation
```

1. Change `Warsaw` in `scenarios.json` to `Oslo` and run it again. It says `failed`. A test that cannot fail tells you nothing.
2. In the console, check that Evaluations shows the judge as ready.
3. Queue an evaluation over one conversation. It has two scores.

## Change it {#change-it}

- **The scenarios.** Replace the sample with your own agent's most important conversations. Up to 10 tasks each.
- **The rubric.** Describe what good means for your agent, and raise `JUDGE_VERSION`. Scores of different versions are not averaged.
- **The rules.** Add a `Metric` for what code can check: a source is named, a tool was called (`conversation.tools`).
- **Stars for whole conversations.** Write `extension = feedback(conversation_rating=True)` in `extensions/feedback.py`. The third panel shows them.
- **Labels.** Add [annotations](../../website/pages/ext-annotations.md) to evaluate one topic at a time.

## Limits {#limits}

- **The agent's tools really run in a simulation.** If one sends mail or changes data, run this in a test project or give it a sandbox there.
- **Simulated users share one account,** so an agent that [remembers people](../remember-people/page.md) carries what one run said into the next until the server restarts.
- **A tool that needs a running extension may fail in the command line run,** where the server's background tasks do not start. Start such a run from the console.
- **The judge is a model and can be wrong.** Read ten of its scores yourself before you trust the average.
- **Every judged conversation goes to OpenAI and costs tokens.** Use sampling in the definition.
- **It cannot be combined with withheld conversations.** After you set `withhold_conversations` from [Keep chats private](../private-chats/page.md), operators can no longer evaluate real ones. Simulations still work.
