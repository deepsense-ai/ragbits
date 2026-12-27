## Goal {#goal}

A chat with an attach button that takes PDFs. You attach a contract or a report, ask a question, and keep asking: the files stay in the conversation's memory.

This is for reading a few documents in one conversation. It is not a searchable PDF library: Ragbits does not extract text from the PDFs or index them, and a PDF attached in one conversation is unknown to every other.

## Questions this answers {#questions}

### How do I let users ask questions about a PDF they upload?

Send the file to a model that reads PDFs, inside the message. For a few documents in one conversation you need no text extraction, no chunks and no vector store.

Related: [Building a RAG chatbot where users can upload their own documents mid-conversation — how are you guys handling this?](https://stackoverflow.com/questions/79880260) (Stack Overflow).

### How many tokens does a PDF cost?

Its full count on each turn, because the file stays in the conversation. Add [Track answer cost](../track-answer-cost/page.md) to see the real number for your documents.

Related: [How can I estimate or count input tokens for a PDF before sending it to AWS Bedrock, since CountTokens API doesn't support document input?](https://stackoverflow.com/questions/79898245) (Stack Overflow).

## Run it {#run-it}

```bash
ragbits init --name my-assistant --framework pydantic_ai --recipes chat-with-pdfs
cd my-assistant
```

The recipe also works with `openai_agents` and `claude_agent`, and [together with other recipes](../help-centre/page.md). Set the key for your model in `.env`, for example `OPENAI_API_KEY`, then start the project.

```bash
ragbits up
```

Open the chat, attach a PDF and ask about it.

To try the chat without a key, use Pydantic AI and add `PYDANTIC_AI_MODEL=test` to `.env`. The upload works, and a scripted reply says that the file arrived and that no model read it.

## How it works {#how-it-works}

The recipe is one file. It says which files the chat accepts and how the agent should treat them.

```python file="chat_with_pdfs.py"
```

| Part | Connects to |
| --- | --- |
| `UPLOADS` | Read by `recipes.setup(app)` in `server.py`, which turns uploads on. The chat shows the attach button because of it. |
| `INSTRUCTIONS` | Added to the agent's own by `recipes.instructions()`. |

`server.py` turns uploads on with these limits, and `agent.py` adds the instructions to the agent's own (`server.py` with the Claude Agent SDK).

1. The web chat sends the PDF inside the message. The server checks the declared type, the size and the count, and answers `RUN_ERROR` if one is outside the limits.
2. The adapter passes the file to the SDK, which sends it to the model provider as a document.
3. The file stays in the agent's memory of the conversation, so the model can read it again on later turns.

## Test it {#test-it}

1. Attach a PDF and ask for something that is written on its second page.
2. Ask a follow-up question without attaching it again. The answer still uses the file.
3. Attach an image. The chat refuses it, because only PDFs are in `allowed_mime_types`.
4. Start a new conversation and ask about the file. The assistant does not know it.

## Change it {#change-it}

- **The model.** Set the model in `.env`. It has to read PDFs. OpenAI models that take images do, and so does every active Claude model. With Pydantic AI, `google:` models need `uv add "pydantic-ai-slim[google]"`, and `groq:` models do not take PDFs.
- **The limits.** Edit `UPLOADS`. The body of one chat request is capped at 40 MiB by `config.server.max_request_bytes`, and a file grows by a third in transit, so raise both together.
- **Other files.** Add a type such as `image/png` or `text/plain` to `allowed_mime_types`. Convert Word and Excel files to PDF first: not every provider reads them.
- **What it does with a document.** Edit `INSTRUCTIONS`: which documents to expect, which one wins when two disagree, what to return. To calculate with values from a document, [write a tool](../../website/pages/agents.md) instead of asking the model for arithmetic.

## Limits {#limits}

- **Later turns pay for the PDFs again.** A long PDF costs its full token count on each question, unless the provider caches it, and all files in the conversation count towards the provider's limits. OpenAI takes [50 MB of files in a request](https://developers.openai.com/api/docs/guides/file-inputs). Claude takes [600 pages, or 100 when the context window is under 1M tokens](https://platform.claude.com/docs/en/build-with-claude/pdf-support).
- **A conversation that outgrows the context window can lose its older PDFs.** The older messages are [shortened to a summary](../../website/pages/context-limits.md). Attach the PDF again.
- **The model may not see file names.** Only the OpenAI Agents SDK adapter passes them on. Ask about "the lease", not `scan_0042.pdf`.
- **Only the declared type is checked.** A damaged or password-protected PDF is accepted, and the provider then refuses it during the turn.
- **Answers can be wrong.** Page numbers come from the model. Check them before you rely on one.
- **The files are stored** with the conversation until someone deletes it. See [Retention and erasure](../../website/pages/retention.md).
