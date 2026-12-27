## Goal {#goal}

An assistant that answers from a folder of Markdown files. It finds passages by meaning, names the section it used, and says so when nothing in the documents is close to the question.

For a few dozen short entries, [Answer from your FAQ](../help-centre/page.md) needs no embeddings and no key.

## Questions this answers {#questions}

### Why does my vector search return results for unrelated questions?

A vector search returns the nearest passages, however far away they are. This recipe drops those below `MIN_SCORE`, so an unrelated question gets no passages at all.

Related: [pgvector always returns top-k rows even when the question is unrelated to the documents](https://stackoverflow.com/questions/80012994) (Stack Overflow).

### How do I keep answers grounded in my documents?

Give the model only passages that passed the cut-off, tell it to answer from them alone, and make it name the source. A reader can then check the answer.

Related: [How can I ensure LLM-generated answers are strictly grounded in RAG source documents?](https://stackoverflow.com/questions/80024495) (Stack Overflow), [Ask HN: How are you preventing LLM hallucinations in production systems?](https://news.ycombinator.com/item?id=46610280) (Hacker News).

### How do I improve the results of a RAG chatbot?

Start with the passages. Here one section is one passage, and its heading is embedded with it. Then test real questions and look at the scores before you change the model.

Related: [Improve the RAG chatbot result](https://stackoverflow.com/questions/79900654) (Stack Overflow).

## Run it {#run-it}

```bash
ragbits init --name my-assistant --framework pydantic_ai --recipes search-docs
cd my-assistant
```

The recipe also works with `openai_agents` and `claude_agent`, and [together with other recipes](../help-centre/page.md). Set `OPENAI_API_KEY` in `.env`: the embeddings use it, whichever model answers.

```bash
ragbits up
```

Ask "Who pays for my home desk?", then something the handbook does not cover, such as "What is the dress code?". Open the tool call to see the passages and their scores.

To try the chat without a key, use Pydantic AI and add `PYDANTIC_AI_MODEL=test` to `.env`. The tool then answers that the documents cannot be searched without `OPENAI_API_KEY`.

## How it works {#how-it-works}

The recipe is one file with a search tool, the embeddings and the index.

```python file="search_docs.py"
```

It searches this sample handbook. Each `##` heading is one passage.

```markdown file="search_docs_data/handbook.md"
```

| Part | Connects to |
| --- | --- |
| `setup(app)` | Called by `server.py`. Configures the `vector_store` extension with the embeddings, and starts `_start` beside the server. |
| `_start` | Takes the running store from the extension and fills the index. |
| `search_docs` | Given to the agent through `TOOLS`. Reads the same index. |
| `INSTRUCTIONS` | Added to the agent's own. Say when to search and how to cite. |

1. At the start, each passage is embedded once and kept in the project's database. The index name holds a hash of the documents and the model, so a change to either builds a new index and deletes the old one.
2. The model calls `search_docs` with the question. The question is embedded and compared with the passages.
3. Passages below `MIN_SCORE` are dropped. With none left, the tool says that nothing is close.

## Test it {#test-it}

1. Ask "Who pays for my home desk?". The tool result holds `handbook.md, Home office`, and the answer names it.
2. Ask "What is the dress code?". The result has no passages and the assistant says that the documents do not cover it. If passages come back, raise `MIN_SCORE`.
3. Change an amount in `recipes/search_docs_data/handbook.md`, restart and ask again. The answer has the new amount.

To see the scores without a model, call `search_docs` while the project runs, or open the tool call in the chat.

## Change it {#change-it}

- **The documents.** Put your own `.md` files in `recipes/search_docs_data/`, with `##` headings, and restart. Text before the first `##` is not indexed.
- **The cut-off.** Ask ten questions the documents answer and ten they do not. Set `MIN_SCORE` between the two groups of scores.
- **The embeddings.** Replace `OpenAIEmbeddings` with a class that has the same two methods, and set `MODEL` and `DIMENSIONS` to match.
- **Another store.** The [vector store extension](../../website/pages/ext-vector-store.md) describes the options.

## Limits {#limits}

- **Everybody sees every document.** Do not put anything in the folder that some users may not read.
- **It reads Markdown only.** Convert PDFs first. To ask about one PDF in one conversation, use [Chat with PDFs](../chat-with-pdfs/page.md).
- **A long section is one passage.** The embedding model refuses a text over its limit, and a long passage matches less precisely. Split it with more headings.
- **The cut-off is a starting value.** 0.3 has not been measured on your documents.
- **The texts go to OpenAI** to be embedded: the documents once, and each question.
