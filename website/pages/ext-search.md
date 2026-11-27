---
title: search
head_title: search · ragbits v2 extensions
eyebrow: Extension
lede: Conversation search: find one of your conversations by its title or by a word that was said in it, and open it at the message that matched.
meta:
  - Package <code>rb2-search</code>
  - Shows up in the chat
---

## Use case {#use-case}

**Find that refund conversation.** "What did we tell that customer about their refund last week?" Someone on Acme's support team remembers the answer was given, but not in which of a few dozen conversations.
{: .uc }

Acme Helpdesk is the support agent every extension page uses as its example. With search on, they press <kbd>Ctrl</kbd> <kbd>K</kbd>, type "refund", and get the conversations whose title or messages contain the word. Picking a message opens the conversation scrolled to it.

## Set it up {#set-it-up}

```bash
uv add rb2-search
```

Search works as soon as it is installed and needs no configuration. Acme lists it anyway, so the one `app.configure([...])` call names everything the app runs:

```python title="server.py"
from rb2.search import search

app.configure(
    [
        search(),
    ]
)
```

Nothing is indexed: each search reads the recent conversations and matches them on the spot. Two limits bound that work. Pass them to reach further back or to return more results:

```python title="server.py"
search(conversation_limit=500, result_limit=50)  # the defaults are 100 and 30
```

The agent function needs no change. Search is a route and a dialog; it adds nothing to a turn.

## What people see {#what-people-see}

<figure class="shot"><a href="assets/tour/search-dialog.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/search-dialog.webp" width="1600" height="950" loading="lazy" alt="The search dialog with the query refund, matching a chat title and a message."></a><figcaption><kbd>Ctrl</kbd> <kbd>K</kbd> opens the search dialog: titles match as you type, and messages are searched in the most recent conversations.</figcaption></figure>

- **At the top of the chat:** a <i>Search</i> field showing the shortcut. Where there is no room for it, on a phone or in the embedded widget, a <i>Search</i> entry in the workspace menu opens the same dialog.
- **The shortcut:** <kbd>Ctrl</kbd> <kbd>K</kbd>, or <kbd>⌘</kbd> <kbd>K</kbd> on a Mac, from anywhere in the chat.
- **The dialog:** recent conversations before you type. Then two groups: <i>Chats</i>, matched on the title from the first character, and <i>Messages</i>, matched on the server once a word has two characters. A message result shows the text around the match, who wrote it and when.
- **Under the input:** a line saying how many recent conversations a message search reaches, taken from the configured limit.

## Options {#options}

| Option | Default | What it does |
| --- | --- | --- |
| `conversation_limit` | 100 | How many of the caller's most recent conversations one search scans for message matches. |
| `result_limit` | 30 | The most results one search returns. A conversation appears at most once. |

Both can be set without code. An argument passed to `search()` wins over the environment. A value that is not a whole number, or is below 1, fails the app at startup.

| Environment variable | Default | What it sets |
| --- | --- | --- |
| `RAGBITS_SEARCH_CONVERSATION_LIMIT` | 100 | `conversation_limit` |
| `RAGBITS_SEARCH_RESULT_LIMIT` | 30 | `result_limit` |

## How it works {#how-it-works}

- **Nothing stored.** The extension has no tables and no index. A search is one read over the recorded events of the conversations it scans, the same rows a replay renders.
- **The route.** `GET /api/search?q=…` takes a query of 1 to 200 characters and answers with one result per matching conversation: its first matching message, a snippet and the message id. Conversations come most recently active first.
- **Matching.** A query is a set of words. A message matches when it contains every one of them, in any order. Case is ignored, and so are inline markdown markers and dashes: `sha256` finds `SHA-256`. The match is literal, not by meaning.
- **What is searched.** Only text the timeline showed: the person's messages and the assistant's replies. Tool arguments, tool results and hidden context are left out.
- **Whose conversations.** The ones the sidebar lists for the caller: those they own and, with [shares](ext-shares.html) installed, those shared with them. Search takes that list from the server's own listing and makes no access decision itself. Rows another extension moved into a sidebar section of its own are searched only when that section is marked searchable.
- **Not in the turn.** No hook runs and the model gets no tool. The agent cannot search conversations through this extension.
- **Erasure.** The extension keeps no rows, so erasing a conversation or a tenant leaves nothing of search's behind.
- **Switching it off.** `RAGBITS_DISABLE_EXTENSIONS=search`, or `disabled("search")` in the configure list, removes the route, the field and the shortcut. Wrapped in `behind_feature_flag(search())`, an operator can switch it from the console's Plugins page; off, the route answers 404.

## Related {#related}

- [shares](ext-shares.html): conversations shared with a person are searched along with their own.
- [memory](ext-memory.html): facts the agent carries across conversations, so they need not be looked up.
- [vector\_store](ext-vector-store.html): search by meaning over your own documents, for the agent rather than for the person.
- [Configure in one place](extensions.html#configure-in-one-place): feature flags and what an operator can switch.
- Source: [`extensions/rb2-search`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-search), used in [`examples/extension_tour`](https://github.com/deepsense-ai/ragbits/tree/main/examples/extension_tour).

<div class="next" data-ext-next></div>
