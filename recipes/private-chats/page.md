## Goal {#goal}

People can write to the assistant without its operators reading along. The console shows usage and no messages. With one more edit the database is encrypted, and e-mail addresses, phone numbers, card numbers and IBANs are masked before a turn is stored.

This protects stored conversations. It is not end-to-end encryption: the server and the model provider process every message.

## Questions this answers {#questions}

### How do I stop admins from reading user conversations?

Do not serve the content to the console at all, instead of hiding it behind a role that somebody can grant. `app.withhold_conversations()` removes those routes, and nothing in the console can bring them back.

Related: [Ask HN: How do you use LLMs for private discussions?](https://news.ycombinator.com/item?id=48885422) (Hacker News).

### How do I keep personal data out of stored chats?

Mask it after the reply and before the write. The person still sees their own words while they chat, and the database holds `[email]`.

Related: [How to show PII in the final chat answer while keeping it out of the LLM context? (sanitize → infer → re-hydrate)](https://stackoverflow.com/questions/79963083) (Stack Overflow).

### What are good privacy defaults for an AI agent?

Store less, encrypt what you store, and keep the key away from the backups. Then say plainly who can still read what: see [Limits](#limits).

Related: [Ask HN: Best practices for AI agent safety and privacy](https://news.ycombinator.com/item?id=46996368) (Hacker News).

## Run it {#run-it}

```bash
ragbits init --name my-assistant --framework pydantic_ai --recipes private-chats
cd my-assistant
```

The recipe also works with `openai_agents` and `claude_agent`, and [together with other recipes](../help-centre/page.md). Set the key for your model in `.env`.

```bash
ragbits up
```

Chat, then open the console as an administrator. Usage is there and the conversation is not.

To try it without a key, use Pydantic AI and add `PYDANTIC_AI_MODEL=test` to `.env`.

## Connect it {#connect-it}

The console is closed to conversations as soon as the recipe is in the project. The rest takes three steps.

**1. Tell the launcher too,** in the project's configuration file (`.ragbits/config.toml`, or `ragbits.toml` if the project has one). The console then stops offering the permission to read conversations.

```toml title=".ragbits/config.toml"
[project]
withhold_conversations = true
```

**2. Make a key** and set it as `CHATS_KEY` in `.env`:

```bash
uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

**3. Serve with it.** Change the end of `server.py`:

```diff title="server.py"
 if __name__ == "__main__":
-    app.run()
+    from recipes.private_chats import serve
+
+    serve(app)
```

The project now starts with an empty database, `.ragbits/private.redb`. Earlier conversations stay readable in the old file until you delete it.

## How it works {#how-it-works}

The recipe is one file with the three layers.

```python file="private_chats.py"
```

| Part | Connects to |
| --- | --- |
| `setup(app)` | Called by `server.py`. Withholds conversations from the console. |
| `serve(app)` | Replaces `app.run()`. Hands the server the encrypted database and the masking. |
| `MaskPersonalData` | Called by Ragbits after each reply, before the turn is written. |
| `EncryptedValues` | Called by the database for every value it writes or reads. |

1. The reply streams to the person unchanged.
2. The turn's events, title and message are masked. If that fails, the turn is not stored.
3. Every value is encrypted with `CHATS_KEY`, together with its table and key.
4. When the person opens the conversation again, it is decrypted for them, with the masked text.

## Test it {#test-it}

1. Write "I am maya@example.com and my zebra is ill.". The reply arrives, and your message shows the address.
2. Reload the page. Your message now shows `[email]`.
3. Look for the words in the database file. Nothing is found:

    `grep -c zebra .ragbits/private.redb` prints `0`.

4. Sign in to the console as an administrator. There is no way to open the conversation.
5. Change one letter of `CHATS_KEY` and restart. The project refuses to open the database. Put the key back.

## Change it {#change-it}

- **What is masked.** Edit `PATTERNS`. For names and addresses, call a detection model or service in `prepare`: it is async, and an error there stores nothing.
- **Where the database is.** Edit `DATABASE`. For PostgreSQL, return `Database.open_postgres(dsn, schema=..., codec=codec)` from `open_database`.
- **How long chats are kept.** See [Retention and erasure](../../website/pages/retention.md).

## Limits {#limits}

- **Somebody with the key and the database can read everything.** So can somebody who can change the code on the server. Keep `CHATS_KEY` in a secret manager that database administrators and backups do not reach.
- **The agent's own memory is encrypted and not masked,** so that it can still use an address you gave it. With `CHATS_KEY` it can be read.
- **The model provider receives the full message,** and so do the tools the agent calls.
- **Patterns miss things.** They do not find names, street addresses or numbers written in an unusual way.
- **Reports are not conversations.** What a person writes in a feedback note or a bug report is meant for the operators, and they can read it.
- **You cannot help by reading along.** Operators cannot open a conversation to find a problem, and [evaluations](../evaluate-agent/page.md) of real conversations are closed to them.
- **A lost key loses every conversation.** Changing it is not covered here.
