---
title: shares
head_title: shares · ragbits v2 extensions
eyebrow: Extension
lede: Conversation sharing: the owner gives a colleague, or everyone in the organisation, access to one conversation, and the server decides on every request who may open it.
meta:
  - Package <code>rb2-shares</code>
  - Shows up in the chat
---

## Use case {#use-case}

**Hand a conversation to a colleague.** Someone on Acme's support team has worked through a tricky refund with the helpdesk and wants the team lead to look at it. Copying and pasting the transcript loses the tool calls and files, and is out of date the moment the conversation continues.
{: .uc }

Acme Helpdesk is the support agent every extension page uses as its example. With shares on, the owner presses <i>Share</i> and types the team lead's email. The conversation then appears in the team lead's own list, to read, with new replies arriving as they are added. Without the extension a conversation is reachable by its owner and nobody else.

## Set it up {#set-it-up}

```bash
uv add rb2-shares
```

Sharing is on as soon as the package is installed, with the defaults in the table below. It needs real sign-in: a share names a person, so the app must have an identity extension such as [auth](ext-auth.html) that knows who is calling and can look a colleague up by email. Without one, every share route answers 503 and the <i>Share</i> button is not shown.

Acme lists it to state its choice in code. An organisation link is one link per conversation that every signed-in member of the owner's organisation can open. `org_links=True` is also the default.

```python title="server.py"
from rb2.shares import shares

app.configure(
    [
        shares(org_links=True),
    ]
)
```

Two optional functions connect sharing to systems outside the server. A user suggester answers "who could I mean" while the owner types. A share notifier is told after a share is stored, so you can post a message. Here `acme_directory` and `acme_slack` stand for your own clients.

```python title="server.py"
from rb2.shares import ShareEvent, SuggestedUser, shares


async def suggest_colleagues(principal, query: str, *, limit: int) -> list[SuggestedUser]:
    people = await acme_directory.search(query, tenant=principal.tenant_key, limit=limit)
    return [SuggestedUser(email=person.email, name=person.name) for person in people]


async def tell_on_slack(event: ShareEvent) -> None:
    sharer = event.owner_name or event.owner_email or "A colleague"
    await acme_slack.dm(event.recipient_email, f"{sharer} shared a conversation with you.")


shares(org_links=True, suggest_users=suggest_colleagues, notify=tell_on_slack)
```

The notifier is an outlet, not a gate: the share exists before it is called. A note the owner adds arrives as raw text in `event.note`, so escape it for wherever you post it.

Recipients can read but not reply. To let an owner choose, per share, that a recipient may also continue the conversation, pass `allow_reply_grants=True`.

## What people see {#what-people-see}

<figure class="shot"><a href="assets/tour/shares-dialog.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/shares-dialog.webp" width="1600" height="950" loading="lazy" alt="The Share conversation dialog: an email field, an organisation link option and the list of people with access."></a><figcaption>Share with a person by email, or create the organisation link. The list below shows everyone who has access, the owner first.</figcaption></figure>

- **For the owner, in the chat header:** a <i>Share</i> button on a conversation they own. Once anyone has access it reads <i>Shared</i> and shows who. The conversation list's <i>Share</i> opens the same dialog.
- **In the dialog:** add people by email, create or revoke the organisation link, and remove a person or cancel an invite that is still waiting. With a notifier configured, the owner chooses per invite whether it is announced and may add a note.
- **For the recipient:** the conversation appears under <i>Shared with you</i> in their list, marked as new until first opened. A line above the transcript says who shared it and when, with <i>Remove from my list</i> to leave it.
- **Nothing is emailed.** The server sends no message and hands out no invite token. The recipient finds the share in the app, unless your notifier tells them.

## Options {#options}

| Option | Default | What it does |
| --- | --- | --- |
| `org_links` | `True` | Whether a conversation can carry an organisation link. Off, sharing with named people still works. |
| `allow_reply_grants` | `False` | Whether an owner may give `write` (the recipient can continue the conversation) instead of `read`. Off, every non-owner is limited to reading and a `write` request is refused with 403. |
| `suggest_users` | none | The user suggester: an async function given the caller's principal, the text typed and a `limit`, returning `SuggestedUser` rows. Without it the dialog offers a plain email field. |
| `notify` | none | The share notifier: an async function given a `ShareEvent` after the share is stored. It runs off the request; if it raises, the error is logged and the share stands. |
| `recipient_domains` | none | A tuple of email domains that people may be invited at. Any other address is refused. An empty tuple turns invitations by email off. |
| `recipient_note` | none | One line shown in the dialog saying what a recipient will be able to see. |

Three environment variables set limits an operator may want to change:

| Environment variable | Default | What it limits |
| --- | --- | --- |
| `RAGBITS_PENDING_SHARE_TTL_DAYS` | 30 | How long an invite waits for an address that has never signed in. |
| `RAGBITS_SHARE_ACTIONS_PER_HOUR` | 60 | Invites and organisation links one person may create per hour. 0 removes the limit. |
| `RAGBITS_SHARE_LOOKUPS_PER_HOUR` | 600 | Organisation links one person may open per hour. 0 removes the limit. |

## How it works {#how-it-works}

- **Three ways in.** A conversation reaches someone who does not own it through a grant to that person, through the organisation link, or through a pending invite to an email that has no account yet. The link is itself the access for every member: nobody redeems it, and revoking it withdraws that access at once.
- **Storage.** The extension's own `shares` tables. Grants are keyed by tenant, conversation and recipient, pending invites by tenant, conversation and email. An organisation link is keyed by its random token, with at most one live link per conversation.
- **The access policy.** The server asks one access policy whether a caller may reach a conversation they do not own, and may load the images and files stored with it. Shares contributes it. The answer is the highest of ownership, a grant, the live organisation link and a pending invite to the caller's verified email, limited to `read` for everyone but the owner unless `allow_reply_grants` is on. It also decides who may continue a conversation, so a recipient with `read` cannot start a turn in it.
- **Within one organisation.** Sharing never crosses tenants, the organisations people sign in under. Inviting someone who belongs to another organisation is refused.
- **Pending invites.** An invite to an unknown address waits, by default 30 days. It becomes a grant the first time that person loads their conversation list or opens the conversation, signed in with that email verified.
- **Routes.** Under `/api/conversations`: `invites`, `shares`, `pending-shares`, `share-links`, `share-suggestions` and `shared` (the recipient leaving). `GET /api/share-links/{token}` turns an organisation link into the conversation to open. Only the owner can manage access; a request from anyone else changes nothing.
- **Erasure.** Erasing a conversation removes its grants, links and pending invites in the same transaction. Erasing a tenant removes all of them.
- **Switching it off.** `RAGBITS_DISABLE_EXTENSIONS=shares` removes it at deploy, and conversations are owner-only again. Removing or uninstalling the extension leaves the stored shares dormant, not revoked: they apply again when it is back. Shares cannot be put behind a feature flag, because it contributes the access policy.

## Related {#related}

- [Embed the chat](embed.html): opening a shared conversation in an embedded widget.
- [auth](ext-auth.html): sign-in and the user directory that sharing needs.
- [search](ext-search.html): finds conversations shared with a person along with their own.
- [permissions](ext-permissions.html): scopes and roles for what a person may do in the app. A share's `read` or `write` is separate and covers one conversation.
- [Configure in one place](extensions.html#configure-in-one-place): how the app lists what it runs and what an operator can switch.
- Source: [`extensions/rb2-shares`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-shares), used in [`examples/extension_tour`](https://github.com/deepsense-ai/ragbits/tree/main/examples/extension_tour).

<div class="next" data-ext-next></div>
