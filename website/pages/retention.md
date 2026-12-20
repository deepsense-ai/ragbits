---
title: Retention and erasure
eyebrow: Operate
lede: What a ragbits v2 deployment keeps, how long, and how each kind of data is removed: by a person deleting a conversation, or by you running a retention purge.
---

## Two ways data leaves

<div class="cards">
  <div class="card"><span class="id">erasure</span><p>A person deletes one of their conversations. It happens at once and takes everything that conversation's content touches. No time limit is involved.</p></div>
  <div class="card"><span class="id">retention purge</span><p>You age content out by policy: a command you run and schedule, with a time limit per class of data, measured from each conversation's last activity.</p></div>
</div>

<div class="note"><span class="pet" data-pet="head"></span><p><b>Nothing expires by default.</b> The server never deletes conversation content by itself. Until someone deletes a conversation or you run a purge, everything below is kept.</p></div>

## What the record holds

A conversation's data falls into classes that age and are removed separately. The **event log** is what the person saw; the **agent's memory** is what the model reads back on the next turn (see [The conversation record](conversation-record.html)).

| Class | What it is | Retention purge | Deleting the conversation |
| --- | --- | --- | --- |
| **Replay** | The event log, the title (it is taken from the first message), and the links that authorise downloading the conversation's files. | Removed by `--replay-ttl-days` | Removed |
| **Agent memory** | The memory the adapter stored for the conversation, including a Claude session's mirrored transcript. | Removed by `--memory-idle-days` | Removed |
| **Older memory steps** | The agent's memory as it stood before its newest full copy was written, for example before a compaction. Not read on a normal turn. | Removed by `--journal-idle-days` | Removed |
| **File bytes** | Uploaded attachments and files the agent produced, stored once per tenant by content. | Kept. Only the download links go. | Removed, unless another conversation holds the same bytes |
| **Usage** | One row per turn and one per model call: tokens, model, cost, status. | Never | Anonymised and kept, or deleted (your choice) |
| **Labels** | The [annotations](ext-annotations.html) extension's closed-set labels. | Kept | Removed |
| **The conversation's row** | Id, owner, the agent it is pinned to, status, timestamps. | Kept. A replay purge marks it as purged. | Kept as a gravestone, with its owner, title and labels cleared |
| **Extension data** | Ratings, bug reports, shares, generated files and the rest. | Not touched | Each extension's own rule |

## Delete a conversation

Only the conversation's owner may rename or delete it. Someone it is shared with cannot, whatever their access. Ids travel in the query string or the body, never in the path.

<div class="table"><table>
<thead><tr><th>Request</th><th>Does</th><th>Answers</th></tr></thead>
<tbody>
<tr><td><code>PATCH /api/conversations</code><br>body <code>{"conversation_id", "title"}</code></td><td>Renames. The title is trimmed and may be 1 to 80 characters.</td><td>The renamed conversation, <code>400</code> for a bad title, <code>404</code> if it is not the caller's</td></tr>
<tr><td class="wrap-code"><code>DELETE /api/conversations?conversation_id=…</code></td><td>Erases the conversation.</td><td><code>204</code>, or <code>404</code> if it is not the caller's or is already erased</td></tr>
<tr><td class="wrap-code"><code>GET /api/conversations/dependents?conversation_id=…</code></td><td>Lists the conversations derived from this one.</td><td class="wrap-code"><code>{"dependents": [{"conversation_id", "kind", "title"}], "fingerprint"}</code></td></tr>
<tr><td class="wrap-code"><code>DELETE /api/conversations?conversation_id=…&amp;dependents=true&amp;fingerprint=…</code></td><td>Erases the conversation and its dependents in one transaction.</td><td><code>204</code>, <code>409</code> if refused, <code>422</code> if only one of the two parameters is sent</td></tr>
</tbody></table></div>

In the web chat this is the delete action in the conversation list. A channel does the same through the runtime's `erase_conversation(principal, conversation_id)`.

### Dependents

A **dependent** is a conversation derived from another: one started from it, a bug report's excerpt of it, a [breakdown](ext-breakdown.html)'s deep dive. A plain delete leaves dependents alone. To take them along, the client first asks for the list, shows it to the person, and sends back the list's `fingerprint` with `dependents=true`.

- The client never names the dependents. The server finds them again inside the erase and refuses with `409` unless they are exactly the set the fingerprint describes. Nothing the person was not shown is ever deleted.
- A dependent owned by someone else, or more than 256 of them, refuses the listing and the delete alike. On a refusal nothing is erased, the source included.
- Only direct dependents go. A dependent's own dependents are not followed.
- The web chat asks when a conversation has dependents: the confirmation shows a checkbox listing them, unticked.

## What a delete removes, and what stays

Deleting is erasure, not hiding. In one transaction it removes:

- the event log and the agent's memory, in full;
- the conversation's files, except bytes another conversation also holds;
- the title, the owner and the labels on the conversation's row;
- every installed extension's data about the conversation, by that extension's rule. Shares, links and pending invites are revoked this way.

Three things stay, each for a reason:

| Stays | What is left | Why |
| --- | --- | --- |
| **The gravestone** | The conversation's row with status `deleted` and its owner, title, labels and link to a parent conversation cleared. | A turn that was still streaming when the delete landed must not bring the conversation back by saving late. The server refuses to write to a gravestone, reads treat it as not found, and the id is never reused. In the console the conversation stays listed as *erased*, with no transcript. |
| **Usage rows** | Tokens, model, provider, cost and timestamps, moved under a random `deleted:…` key that cannot be traced back to the conversation. The error text, the raw payload, the provider's response id and the ids of the agent and the person are cleared. | The tenant's cost totals stay correct. Who spent what in that conversation can no longer be answered. |
| **Some extension records** | A [rating](ext-feedback.html) keeps its thumb and reason and loses its comment and author. A [bug report](ext-bugreports.html) keeps its description and loses its link to the conversation, the selection and the filer. | They are the team's operational records, not the conversation's content. |

To delete usage rows outright instead of anonymising them, serve the app with `erase_usage="delete"`:

```python title="server.py"
import rb2

app.run(options=rb2.ServeOptions(erase_usage="delete"))  # default: "tombstone"
```

If you build the FastAPI application yourself, pass the same options to it: `app.fastapi(options=rb2.ServeOptions(erase_usage="delete"))`. See [Serving options](app-hooks.html#serving-options).

Choose `delete` only when another system is your record of usage. It applies to every delete on that server.

## How extensions take part

Core does not know an extension's tables. Each extension that stores data declares its **erasure**: a function for "this conversation is being erased" and one for "this tenant is being erased". Both run inside the erase transaction, so an extension's rows go in the same commit as the transcript, or the whole erase fails.

```python
from rb2.ext import Data, Erasure, Extension

Extension(
    EXTENSION_ID,
    data=Data(schema=SCHEMA, erasure=Erasure(conversation=erase_conversation, tenant=erase_tenant)),
)
```

- Every installed extension's erasure runs on a delete, whether or not it is on the agent's roster.
- An extension may keep rows on purpose, as feedback and bug reports do. What it keeps and why is on its own page: every `ext-*` page has an *Erasure* line.
- Data that belongs to a person and not to a conversation is not removed by deleting a conversation: [memory](ext-memory.html) entries, [settings](ext-settings.html), [connections](ext-connections.html). The person removes those where they manage them.
- A retention purge calls no extension. An extension that ages its own data has its own setting, such as [files](ext-files.html)' `retention_days`.

To write an erasure, see [Data and erasure](extension-reference.html#data-and-erasure) in the extension reference and [Build an extension](tutorial-build-extension.html).

## Erasing a person or a tenant

Three limits to know before you answer a request to delete a person's or a customer's data:

- **The unit of erasure is a conversation.** No route, command or console action erases every conversation of one person. Only the owner can delete a conversation through the API.
- **Deleting an account does not delete history.** Removing a user from the project's directory removes the account, its addresses, linked identities, password and sessions. Their conversations, turns and spend stay, under an id that no longer signs in.
- **A tenant erase is a Python function, not a command.** `rb2.history.retention.delete_tenant(db, tenant_id, extension_erasers=...)` deletes every core row keyed by the tenant, gravestones and usage included, and runs the tenant erasure of each extension you pass it, in one transaction. Nothing shipped calls it: no route, no CLI command, no console button. An extension you do not pass is not swept.

## The retention purge

The purge is a command you run against the deployment's database. It applies only the limits you pass, counted in days since each conversation's last activity.

```bash
# See what a policy would touch. Nothing is deleted.
python -m rb2.history purge --replay-ttl-days 365 --memory-idle-days 90 --dry-run

# Apply it.
python -m rb2.history purge --replay-ttl-days 365 --memory-idle-days 90
```

| Flag | Effect on a conversation idle that long |
| --- | --- |
| `--replay-ttl-days N` | Removes the replay class. The conversation's row stays, without a title or a transcript, and is marked as purged. |
| `--memory-idle-days N` | Removes the agent's memory. The transcript can still be read; a new message there starts the agent with no memory of it. |
| `--journal-idle-days N` | Removes only the older memory steps. The agent reads exactly the same memory afterwards. What is lost, for good, is the ability to reproduce the memory as it stood before those steps. |
| `--journal-keep-checkpoints K` | With `--journal-idle-days`: how many of the newest full copies of memory to keep; everything before the oldest of them goes. Default `1`, the live one only. |
| `--tenant ID` | Limits the run to one tenant. Default: all. |
| `--dry-run` | Reports how many conversations each class would touch and deletes nothing. |

- At least one of the three limits is required. `--journal-idle-days` must be shorter than `--memory-idle-days` when both are given, and `--journal-keep-checkpoints` needs `--journal-idle-days`.
- Each conversation is purged in one transaction, and its age is checked again inside it. A conversation that received a turn since the scan is skipped.
- Erased conversations are skipped: they have no content left.
- A purged conversation says so. Its row records when the transcript was removed and that retention removed it, and the console shows it as *purged*, not as an empty conversation. Its place in a list ordered by last activity does not change.

### Purge compared with erase

|  | Retention purge | Erasing a conversation |
| --- | --- | --- |
| Who starts it | The operator, by command | The conversation's owner |
| Scope | Every conversation idle longer than a limit | One conversation, and its dependents if chosen |
| Transcript and memory | Each only if its limit was passed | Both |
| File bytes | Kept | Removed when no other conversation holds them |
| Labels, shares, extension data | Kept | Removed or scrubbed by each extension |
| Usage rows | Kept, still tied to the conversation | Anonymised or deleted |
| Owner on the conversation's row | Kept | Cleared |

<div class="note warn"><span class="glyph">!</span><p>A purge is not an erasure. It leaves the owner's id on the conversation, the usage rows linked to it, the labels, the shares and every extension's records. It does not satisfy a request to delete a person's data.</p></div>

### Run and schedule it

1. Run the command in the project's Python environment, for example with `uv run`, against the server's database file. It opens `RAGBITS_DB_PATH`, else `ragbits.redb` under `RAGBITS_STATE_DIR`, else `.ragbits/ragbits.redb` under the current directory. [CLI reference](cli.html) shows the path a launcher deployment uses.
2. Stop the server first. One process owns the database file, and the command exits with an error while a server holds it.
3. Try a new policy with `--dry-run` before applying it.
4. Schedule it yourself, with cron or whatever the deployment already uses, in a window where the server can be down. The server does not schedule it.
5. Deleted rows keep their space in the embedded file. Run `python -m rb2.history compact` afterwards to return it to the filesystem.

The command works on a file backend only. With the PostgreSQL backend it has no file to open and fails. The policy itself is a Python function, `rb2.history.retention.purge(db, RetentionPolicy(...), tenant_id=None, dry_run=False)`; no command wraps it for PostgreSQL.

## Related settings

| Setting | Default | Effect |
| --- | --- | --- |
| `RAGBITS_DB_PATH` | unset | The database file the server and the purge open. |
| `RAGBITS_STATE_DIR` | set by the launcher | The directory holding the database file when `RAGBITS_DB_PATH` is unset. |
| `RAGBITS_DB_BACKEND` | `redb` | Which backend the command opens: `redb` or `sqlite`. See [Configure a deployment](operate-configure.html). |
| `rb2.ServeOptions(erase_usage=…)` | `"tombstone"` | Whether a delete anonymises usage rows or removes them. |
| `RAGBITS_PENDING_SHARE_TTL_DAYS` | `30` | How long a share to an address with no account yet waits before it lapses. |
| `RAGBITS_EVICTION_IDLE_DAYS` | unset: never | Only for a server that replicates its record to an aggregate store. Drops the local copy of an idle conversation's replay class once the aggregate has acknowledged it. Fractions allowed; `0` means as soon as acknowledged. |
| `RAGBITS_EVICTION_SWEEP_INTERVAL_S` | `300` | How often that sweep runs. |

On a server that replicates to an aggregate store, `purge` itself becomes that eviction: it removes only the local replay rows, only for acknowledged conversations, and refuses `--memory-idle-days` and `--journal-idle-days`.

## What is not removed

- **Anything already outside the database.** Spans exported by [otel](ext-otel.html) live in your tracing backend and are deleted there. The same goes for server logs, your backups of the database file, and anything a feedback sink or your own code sent elsewhere.
- **Records at the model provider.** Prompts and replies the provider retained are governed by your agreement with it.
- **Tokens at upstream services.** Deleting a conversation removes no [connection](ext-connections.html). Erasing a tenant removes its service accounts' bindings but not people's grants, and neither revokes a token at the service that issued it.
- **An external vector store.** With [vector-store](ext-vector-store.html) pointed at your own store, erasing what it holds is your application's job.
- **Secrets in the agent's memory.** Credential redaction cleans the event log as it is written, not the agent's memory. A secret pasted into a chat stays in that memory until the memory is purged or the conversation is erased. See [Credential screening](credential-screening.html).
- **File bytes after a purge.** A replay purge removes the download links and leaves the stored bytes. Only erasing the conversation removes them.
- **A person's cross-conversation data.** Memory entries, settings and connections outlive any one conversation.

<div class="next">
  <a href="sign-in.html"><small>Previous</small>Sign-in providers</a>
  <a class="fwd" href="credential-screening.html"><small>Next</small>Credential screening →</a>
</div>
