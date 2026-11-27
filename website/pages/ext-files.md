---
title: files
head_title: files · ragbits v2 extensions
eyebrow: Extension
lede: Generated files: what a tool produces during a turn is stored for the person who asked, offered as a download in the chat, and kept with the conversation.
meta:
  - Package <code>rb2-files</code>
  - Shows up in the chat
---

## Use case {#use-case}

**Hand over the weekly report.** The team lead asks for this week's numbers as a spreadsheet, and wants to find it again next week.
{: .uc }

Acme Helpdesk is the support agent every extension page uses as its example. With files on, the tool that builds the report registers it as a generated file: a file the agent produced for one person. A download card appears under the reply, and the conversation's Files list still has it next week.

## Set it up {#set-it-up}

```bash
uv add rb2-files
```

Files works as soon as it is installed: the bytes go in the app's database, nothing expires and there are no page previews. List it in `app.configure` only to change those defaults. Acme deletes files after 30 days:

```python title="server.py"
from rb2.files import files

app.configure([files(retention_days=30)])
```

A tool registers what it produced with `register_generated_file(name, data, mime_type)`. It needs no handle on the turn: the owner and the conversation are taken from the turn that is running.

```python title="server.py"
from io import StringIO

from rb2.files import register_generated_file


@agent.tool_plain
async def export_report(title: str) -> str:
    """Build this week's support summary as a CSV the user can download."""
    rows = StringIO()
    rows.write("day,conversations,resolved,refunds\n")
    for day, n, r, f in [
        ("Mon", 22, 20, 3),
        ("Tue", 25, 23, 2),
        ("Wed", 19, 17, 4),
        ("Thu", 31, 28, 2),
        ("Fri", 31, 28, 1),
    ]:
        rows.write(f"{day},{n},{r},{f}\n")
    stored = await register_generated_file("weekly-support-summary.csv", rows.getvalue().encode(), "text/csv")
    return f"Created {stored.filename}"
```

The call returns the stored record, with `filename`, `version` and `download_url`. To revise a file, register the new bytes with `parent_id=` set to the earlier file's `file_id`: the result is a new file one version up, and the earlier one stays as it was.

## What people see {#what-people-see}

<figure class="shot"><a href="assets/tour/files-card.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/files-card.webp" width="1600" height="950" loading="lazy" alt="The agent calls export_report and a download card for weekly-support-summary.csv appears under the answer; the header shows a Files button with a count of 1."></a><figcaption>The download card under the answer, and the <i>Files</i> button in the conversation header.</figcaption></figure>

- **In the turn:** a card with the file's name, size and version and a download button. When the file has page previews (images of its pages), the card shows them.
- **In the conversation header:** a <i>Files</i> button with a count, once the conversation has at least one file. It opens the Generated files panel: everything the conversation produced, newest first.
- **In a shared conversation:** the person it was shared with gets no card and no Files button. Only the owner sees and downloads a generated file.

## Options {#options}

| Option | Default | What it does |
| --- | --- | --- |
| `storage` | `None` | Where the bytes go: any `FileStorage`, such as a bucket of yours. `None` keeps them in a table in the app's database. |
| `render_pages` | `None` | An async function `(name, mime_type, data)` that returns one PNG per page. It runs once, at registration, for files a tool registers without pages. `None` means those files have no preview. |
| `retention_days` | `None` | Deletes files older than this many days. `None` keeps a file until its conversation is erased. |
| `cleanup_interval_hours` | `6.0` | How often the cleanup pass runs. It applies retention and frees the bytes of erased files. |
| `conversation_action` | `True` | `False` removes the header's Files button and its panel. The card in the turn stays. |

The extension reads no environment variables. `register_generated_file` takes three more keyword arguments: `metadata=` (a dict of yours, stored and returned as is), `pages=` (the page images, when the tool already has them) and `parent_id=`.

## How it works {#how-it-works}

- **Storage.** Each file has a record in the app's database, keyed by tenant and file id: its owner, conversation, filename, media type, size, version and parent. The bytes sit behind the file storage. A stored file never changes: a revision is a new file with a new id.
- **During the turn.** A turn hook makes the running turn reachable from any tool the run calls, which is how `register_generated_file` knows the owner. The file is stored at once. Outside a served turn the call raises.
- **After the turn commits.** Each file registered in the turn is announced as a `files.generated` event, which the chat shows as the card. It is sent only after the commit, so a card never points at a file whose turn was dropped.
- **Routes.** `GET /api/files` lists the caller's files, those of one conversation with `?conversation_id=`. `GET /api/files/{id}` downloads one, always as a forced download, never shown inline. `GET /api/files/{id}/pages/{n}` returns one page preview. Someone else's file answers the same 404 as a missing one.
- **Not an artifact.** `rb2.emit_artifact` attaches a blob to the transcript, open to everyone the conversation reaches. A generated file is owned by the person who asked.
- **Erasure.** Deleting a conversation removes its generated files: the records go at once and the bytes are freed by the next cleanup pass. Retention works the same way. Erasing a tenant removes every record, and the bytes too when they are in the app's database.
- **What an operator can switch.** `RAGBITS_DISABLE_EXTENSIONS=files` removes the extension at deploy, and `behind_feature_flag(files(...))` puts it on the console's Plugins page. With the extension removed, `register_generated_file` raises `RuntimeError`, so a tool that exports should handle that.

## Related {#related}

- [shares](ext-shares.html): hand a conversation to a colleague. Its generated files stay with their owner.
- [permissions](ext-permissions.html): scopes and roles, for when only some people may export.
- [Setting up an agent](agents.html): tools, artifacts and uploads in the agent function.
- [Configure in one place](extensions.html#configure-in-one-place): feature flags and what an operator can switch.
- Source: [`extensions/rb2-files`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-files), used in [`examples/extension_tour`](https://github.com/deepsense-ai/ragbits/tree/main/examples/extension_tour).

<div class="next" data-ext-next></div>
