## Goal {#goal}

A model picker in the chat's settings. Each person chooses from a list you control, and their choice applies to all their conversations until they change it.

This is a choice for people. To send some of the traffic to another model and compare, use [experiments](../../website/pages/ext-experiments.md).

## Questions this answers {#questions}

### How do I let users switch between LLM models?

Give them names such as "Fast" and "Thorough", keep the model ids in your code, and pick the model at the start of each turn.

Related: [Ask HN: What is your AI harness that lets you switch LLM models easily?](https://news.ycombinator.com/item?id=48821642) (Hacker News).

### How do I use several models with one agent?

Keep one agent with its instructions and tools, and change only the model for the turn. The conversation goes on, because the history belongs to the conversation and not to the model.

Related: [Ask HN: Which agent harness do you use for working with multiple Models?](https://news.ycombinator.com/item?id=50369140) (Hacker News).

## Run it {#run-it}

This recipe changes `server.py`, which `ragbits init` cannot do for you. Add it to a project you have, or make one first:

```bash
ragbits init --name my-assistant --framework pydantic_ai
cd my-assistant
```

Copy the recipe's file into `recipes/`, install the extension, and make the edit below.

```bash
uv add rb2-settings
```

The quickest way is to let your coding agent do it: give it the address at the top of this page.

Then run `ragbits up`, open Settings in the workspace menu and choose "Fast".

## Connect it {#connect-it}

Build the agent per turn, with the person's settings.

### Pydantic AI

```diff title="server.py"
 from config import config
 from rb2.web import WebChannel
+from recipes.choose_model import with_choice
@@
-app.add_agent(agent, name="my-agent")
+
+
+def chosen_agent(settings: dict):
+    """Called once per turn. The settings are those of the person who writes."""
+    return with_choice(agent, settings)
+
+
+app.add_agent(factory=chosen_agent, name="my-agent", framework="pydantic_ai")
```

### OpenAI Agents SDK

```diff title="server.py"
 from config import config
 from rb2.web import WebChannel
+from recipes.choose_model import with_choice
@@
-app.add_agent(factory=build_agent, name="my-agent", framework="openai_agents")
+
+
+def chosen_agent(settings: dict):
+    """Called once per turn. The settings are those of the person who writes."""
+    return with_choice(build_agent(), settings)
+
+
+app.add_agent(factory=chosen_agent, name="my-agent", framework="openai_agents")
```

With the OpenAI Agents SDK, also write the models in `MODELS` without `openai:`.

## How it works {#how-it-works}

The recipe is one file with the list, the form and the function that applies the choice.

```python file="choose_model.py"
```

| Part | Connects to |
| --- | --- |
| `Choices` | The form. `setup(app)` hands it to the `settings` extension, which shows and stores it. |
| `chosen_agent(settings)` | Called by Ragbits at the start of each turn, with the person's answers. |
| `with_choice` | Copies the agent and sets the model. The shared agent does not change, so two people can use two models at once. |
| `MODELS` | The only place where a model id is written. An answer that is not in it means the default. |

## Test it {#test-it}

1. Open Settings, choose "Fast" and ask something.
2. Open Analytics in the console, or add [Track answer cost](../track-answer-cost/page.md) and read the log. The answer names the fast model.
3. Choose "Standard" and ask again in the same conversation. It continues on `config.model`.
4. Send a model that is not on the list. The server answers 422, and the saved choice stays:

```bash
curl -X PATCH http://127.0.0.1:8101/api/settings -H 'content-type: application/json' -d '{"values": {"model": "gpt-99"}}'
```

## Change it {#change-it}

- **The list.** Edit `MODELS` and the names in `Choices` together.
- **Another provider.** With Pydantic AI, write `anthropic:` or `google:` models, install that provider's extra, and set its key.
- **More settings.** Add a field to `Choices`, such as a language, and use it in `chosen_agent`. The [settings extension](../../website/pages/ext-settings.md) lists the field types.
- **Who may choose.** `chosen_agent` can also take `user_context`, and ignore the choice for some people.

## Limits {#limits}

- **A better model costs you more, not the person who picks it.** Set `config.limits.turns_per_hour`, and look at the spend per model.
- **Not every model can do everything.** One that takes no files fails on an attached PDF. Offer only models you tested with your tools.
- **The Claude Agent SDK is left out.** Its adapter takes one model for the whole project.
- **Changing the model in a long conversation loses the provider's prompt cache,** so the next answer costs more.
