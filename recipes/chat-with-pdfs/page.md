## Goal {#goal}

A chat with an attach button that takes PDFs. You attach a contract or a report, ask a question, and keep asking: the files stay in the conversation's memory.

This is for reading a few documents in one conversation. It is not a searchable PDF library: Ragbits does not extract text from the PDFs or index them, and a PDF attached in one conversation is unknown to every other.

## Run it {#run-it}

```bash
ragbits init --recipe chat-with-pdfs
cd chat-with-pdfs
```

Set `OPENAI_API_KEY` in `.env`, then start the project.

```bash
ragbits up
```

Open the chat, attach a PDF and ask about it.

To try the chat without a key, add `PYDANTIC_AI_MODEL=test` to `.env`. The upload works and the reply is synthetic: the test model does not read the file.

## How it works {#how-it-works}

The server turns uploads on, accepts only PDFs, and sets the limits.

```python file="server.py"
```

The agent is plain Pydantic AI with no tools. Its instructions ask for page numbers and for "not in the document" instead of a guess.

```python file="agent.py"
```

1. The web chat sends the PDF inside the message. The server checks the declared type, the size and the count, and answers `RUN_ERROR` if one is outside the limits.
2. `add_agent` passes the file to Pydantic AI, which sends it to the model provider as a document.
3. The file is stored once, and the conversation's memory keeps a reference to it. On every later turn Ragbits puts the file back into the history, so the model reads it again.

## Change it {#change-it}

- **The model.** Set `PYDANTIC_AI_MODEL` in `.env`. The provider must take PDFs:

| Model prefix | PDFs | To use it |
| --- | --- | --- |
| `openai:` | Yes, on a model that also takes images. `openai:gpt-4o-mini` is the default. | `OPENAI_API_KEY` |
| `anthropic:` | Yes, on every active Claude model. | `ANTHROPIC_API_KEY` |
| `google:` | Yes. | `uv add "pydantic-ai-slim[google]"` and the provider's key |
| `groq:` | No. The turn fails. | |

- **The limits.** Edit `set_uploads` in `server.py`. The body of one chat request is capped at 40 MiB by `config.server.max_request_bytes`, and a file grows by a third in transit, so raise both together.
- **Other files.** Add a type such as `image/png` or `text/plain` to `allowed_mime_types`. Convert Word and Excel files to PDF first: not every provider reads them.
- **What it does with a document.** Edit `INSTRUCTIONS` in `agent.py`: which documents to expect, which one wins when two disagree, what to return. To calculate with values from a document, [add a tool](../../website/pages/agents.md) instead of asking the model for arithmetic.

## Limits {#limits}

- **Every turn sends every PDF again.** A long PDF costs its full token count on each question, and all files in the conversation count towards the provider's limits. OpenAI takes [50 MB of files in a request](https://developers.openai.com/api/docs/guides/file-inputs). Claude takes [600 pages, or 100 when the context window is under 1M tokens](https://platform.claude.com/docs/en/build-with-claude/pdf-support).
- **A conversation that outgrows the context window loses its older PDFs.** Ragbits replaces the older messages with a [summary](../../website/pages/context-limits.md), and the files in them are no longer sent. Attach the PDF again.
- **The model does not see file names.** Ask about "the lease", not `scan_0042.pdf`.
- **Only the declared type is checked.** A damaged or password-protected PDF is accepted, and the provider then refuses it during the turn.
- **Answers can be wrong.** Page numbers come from the model. Check them before you rely on one.
- **The files are stored** with the conversation until someone deletes it. See [Retention and erasure](../../website/pages/retention.md).
