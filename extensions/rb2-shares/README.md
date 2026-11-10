# rb2-shares

Conversation sharing for the ragbits serving layer, as a serve extension (ADR 0059).

Installing this distribution is what turns sharing on. It contributes the
`/api/conversations/{id}/…` share-management routes and the `/api/share-links/{token}` lookup,
the `shares/*` tables the grants live in, an `on_erase` sweep so a conversation's access dies with
it, and the one `AccessPolicy` core asks about who may reach a conversation they do not own.

Without it a deployment is **owner-only**: core's `OwnerOnlyAccess` default gives a conversation to
its owner and to nobody else.

Sharing needs a real, named principal and a user directory to name other people with — both come
from whatever extension contributes identity (`rb2-auth` in this repo). This package imports
nothing from `rb2-auth`; it goes through `rb2.serve.identity`'s seam, so any identity
contributor works.

## The application's two seams

```python
from rb2.shares import shares

app.use(shares(org_links=True, suggest_users=directory.search, notify=slack.share_dm))
```

Recipients can read but not reply unless the application opts in with
`shares(allow_reply_grants=True)` (default `False`, [ADR 0152](../../docs.old/adr/0152-applications-can-disable-reply-grants.md)):
while off, every non-owner is capped at `read`, `write` invites and links are refused with `403`,
and stored `write` grants stay dormant rather than erased.

`suggest_users` answers `GET /api/conversations/share-suggestions` — who the owner may mean while typing into the
share dialog (`features.shares.user_suggest` says whether one is configured). `notify` is told
after a grant lands or an invite is parked, off the request path, best-effort. Both default to
nothing. A recipient may leave a shared conversation with `DELETE /api/conversations/shared`.
See [ADR 0114](../../docs.old/adr/0114-sharing-names-people-and-tells-them-through-application-seams.md).

With a notifier, the owner chooses per invite whether it runs and may add a note
(`features.shares.notifies`). The note is raw owner text: escape it for wherever the notifier
posts it. `recipient_domains` (published lower-cased, `null` when unrestricted)
lets the dialog refuse an address at any other domain before sharing; the server still enforces
it. `recipient_note` is the line the dialog shows on what a recipient can
reach — what a share hands over depends on what the application keeps in a conversation. See
[ADR 0216](../../docs.old/adr/0216-a-share-says-who-holds-it-and-the-owner-chooses-whether-it-is-announced.md).

The extension ships the share dialog as its web surface (`ui/`), opened from its header action and
from the conversation list (`SHARE_CONVERSATION_REQUEST`), and the recipient's banner above a shared
transcript: `ShareDialog`, `ShareForm`, `RecipientPicker` and `RecipientBanner` are library exports
for a host composing its own shell.

## Uninstalling

The share rows are this extension's, in its own namespace. Uninstalling the wheel leaves them
**dormant, not revoked** — nothing reads them, so every grant stops resolving; reinstalling
restores every grant, org link and pending invite exactly as they were. Erasing the data is a
tenant or conversation erase, not an uninstall.

See ADR 0059 for this decision and [ADR 0017](../../docs.old/adr/0017-the-access-model.md) for the
access model itself.
