## Goal {#goal}

An assistant that remembers what a person asks it to, and uses it in all their later conversations. Entries are encrypted, and each person can read, change and delete their own.

This is memory across conversations. Within one conversation the agent remembers without a recipe.

## Questions this answers {#questions}

### How do I give an agent long-term memory?

Keep entries per person in a database, outside the conversation, and give them to the model at the start of each turn. The memory extension does both.

Related: [Ask HN: How are you solving long-term memory for production AI agents in 2026?](https://news.ycombinator.com/item?id=48683139) (Hacker News).

### How do I manage memory next to document search?

Keep them apart. Memory holds a few facts about one person and is always in the context. Documents are the same for everybody and are searched when needed. Add [Search your documents](../search-docs/page.md) for those.

Related: [Manage context memory and Document retrieval in AI Agent](https://stackoverflow.com/questions/79938439) (Stack Overflow).

## Run it {#run-it}

```bash
ragbits init --name my-assistant --framework pydantic_ai --recipes remember-people
cd my-assistant
uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

The last command prints a key. Set it as `RAGBITS_MEMORY_KEY` in `.env`, and keep a copy with your other secrets. Also set the key for your model. The recipe works with `openai_agents` and `claude_agent` too.

```bash
ragbits up
```

Write "Remember that I prefer short answers in bullet points.". Start a new conversation and ask something.

To try the chat without a model key, use Pydantic AI and add `PYDANTIC_AI_MODEL=test` to `.env`. Entries are then saved, and the scripted reply does not use them.

## How it works {#how-it-works}

The recipe is one file. It turns the memory extension on and sets the rules.

```python file="remember_people.py"
```

| Part | Connects to |
| --- | --- |
| `setup(app)` | Called by `server.py`. Configures the `memory` extension with the key. |
| `Policy` | Decides what is kept and how much is given to the model. |
| `RagbitsTools(context=True)` or `build_context()` in `agent.py` | Puts the entries into the turn. The Claude Agent SDK adapter does it by itself. |
| `INSTRUCTIONS` | Tell the model how to use what it knows. |

1. Before a turn, the extension reads the person's entries and adds them to the context.
2. After the reply, `explicit_request_extractor` looks for "Remember that …" in the message. It is a rule, so it costs nothing.
3. The entry is encrypted and stored under the person's id.

## Test it {#test-it}

1. Write "Remember that I prefer short answers in bullet points.". A note says that it was saved.
2. Start a new conversation and ask for advice. The answer uses bullet points.
3. Open the Memory panel, delete the entry and start another conversation. The preference is gone.
4. Sign in as somebody else, or open the project with another account. They see none of your entries.

## Change it {#change-it}

- **What is kept.** Replace the extractor to keep facts without being asked. The [memory extension](../../website/pages/ext-memory.md) shows one that uses a model, and the consent modes.
- **How much.** `max_entries_per_user` and `max_render_chars` in `Policy`.
- **Who the person is.** Memory follows the signed-in account. Use [Add sign-in](../add-sign-in/page.md) before other people use the project.

## Limits {#limits}

- **A lost key loses every entry.** There is no way to read them without it.
- **Without sign-in everybody is one person.** A new project runs with `RAGBITS_AUTH_DISABLED=1`, and then all visitors share one memory.
- **English requests only.** The rule finds "Remember that". Other languages need another extractor.
- **Each entry costs tokens on every turn,** up to `max_render_chars`.
- **What was said stays in the conversation too.** Deleting an entry does not delete the chat it came from.
