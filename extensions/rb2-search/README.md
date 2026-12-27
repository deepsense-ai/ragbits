# rb2-search

Conversation search for the ragbits chat. A person finds one of their conversations by its title or by
a word that was said in it, and opens it at the message that matched. Imports as `rb2.search`.

## Install

```sh
uv add rb2 rb2-search rb2-adapters-pydantic
```

Search works as soon as it is installed. It adds the route `GET /api/search?q=...` and a search
dialog to the web chat, opened with Ctrl+K or Cmd+K.

## Example

Declare it only to change its limits. Save this as `server.py`. Pydantic AI's test model needs no API
key.

```python
import rb2
from pydantic_ai import Agent
from rb2.search import search

app = rb2.create_app().add_channel(rb2.WebChannel())
app.add_agent(Agent("test"), name="helpdesk")
app.use(search(conversation_limit=500, result_limit=50))  # the defaults are 100 and 30

if __name__ == "__main__":
    app.run()
```

For a local test without sign-in, run it with `RAGBITS_AUTH_DISABLED=1 uv run server.py`. Remove that
variable before you expose the service to anyone else.

`RAGBITS_SEARCH_CONVERSATION_LIMIT` and `RAGBITS_SEARCH_RESULT_LIMIT` set the same limits without code.

## Limits

- Matching is literal, not by meaning. A message matches when it contains every word of the query, in
  any order. Case is ignored.
- There is no index. Each search reads the caller's most recent conversations, up to
  `conversation_limit`, and returns each conversation at most once.
- Only the person's messages and the assistant's replies are searched, not tool arguments or results.
- It covers the conversations the caller's sidebar lists, including those shared with them.
- The agent gets no search tool. To search your own documents by meaning, see
  [vector_store](https://ragbits.dev/ext-vector-store.html).

## Documentation

[Search](https://ragbits.dev/ext-search.html) covers the dialog, matching rules and how to switch it off.
