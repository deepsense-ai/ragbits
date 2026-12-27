## Goal {#goal}

An assistant that answers customer questions from an FAQ file. It names the entry each answer came from, and says so when the FAQ has no answer.

This suits a few dozen entries in one file. It is not a search engine over a large knowledge base.

## Questions this answers {#questions}

### How do I make a chatbot answer from our FAQ?

Give the agent one tool that searches the FAQ, and tell it to answer only from what the tool returns. A few dozen entries need no embeddings.

Related: [How can I ensure LLM-generated answers are strictly grounded in RAG source documents?](https://stackoverflow.com/questions/80024495) (Stack Overflow).

### How do I stop a chatbot from making up answers?

Let the search come back empty, and tell the model what to say then. Naming the entry in each answer lets the reader check it.

Related: [Ask HN: How are you preventing LLM hallucinations in production systems?](https://news.ycombinator.com/item?id=46610280) (Hacker News).

## Run it {#run-it}

```bash
ragbits init --name my-assistant --framework pydantic_ai --recipes help-centre
cd my-assistant
```

The recipe also works with `openai_agents` and `claude_agent`. Set the key for your model in `.env`, for example `OPENAI_API_KEY`, then start the project.

```bash
ragbits up
```

Ask "How long do I have to return something?", then something the FAQ does not cover, such as "Do you have a shop in Oslo?". Open the tool call in the chat to see which entries came back.

To try it without a key, use Pydantic AI and add `PYDANTIC_AI_MODEL=test` to `.env`. A scripted demo then searches the FAQ with your question and shows the entries it found. No model writes an answer from them.

To also answer questions about attached documents, pick [Chat with PDFs](../chat-with-pdfs/page.md) as well: `--recipes help-centre,chat-with-pdfs`.

## How it works {#how-it-works}

The recipe is one file with a search tool and the instructions for using it.

```python file="help_centre.py"
```

It searches this sample FAQ. Each `##` heading is one entry.

```markdown file="help_centre_data/faq.md"
```

| Part | Connects to |
| --- | --- |
| `TOOLS` | Given to the agent by `recipes.tools()`. |
| `INSTRUCTIONS` | Added to the agent's own by `recipes.instructions()`. They say when to call the tool. |
| `help_centre_data/faq.md` | Read by the tool. |

1. `agent.py` gives the agent the tool and adds the instructions to its own (`server.py` with the Claude Agent SDK).
2. For a question about the shop, the model calls `search_help_centre` with the main words.
3. The tool returns up to three entries that share the most words with the query. The model answers from them and names the title.
4. When nothing matches, the tool says so and lists the titles, so the model can search again or say that the help centre does not cover it.

## Test it {#test-it}

1. Ask "How long do I have to return something?". The tool call shows the entry, and the answer names it.
2. Ask "Do you have a shop in Oslo?". The assistant says that the help centre does not cover it.
3. Change a number in `recipes/help_centre_data/faq.md`, restart and ask again. The answer has the new number.

## Change it {#change-it}

- **The entries.** Edit `recipes/help_centre_data/faq.md` and restart.
- **The subjects.** The first line of `INSTRUCTIONS` says which questions go to the help centre. Change it with the entries.
- **What happens without an answer.** Say in `INSTRUCTIONS` where to send the customer, such as a contact address.
- **The welcome text.** Edit `Welcome` in `config.py`.

## Limits {#limits}

- **The search matches words, not meaning.** "Send it back" does not find "Returns" unless the model rewrites the query. For a large or varied collection, use [Search your documents](../search-docs/page.md).
- **The model can still get it wrong.** The instructions ask it to answer only from the entries. Nothing in the code enforces that, so test it with your own questions.
- **Every user sees the same entries.** Do not put anything private in the file.
- **It cannot look up an order or an account.** That needs a [tool of your own](../../website/pages/agents.md) that checks who is asking.
