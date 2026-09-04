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

## Uninstalling

The share rows are this extension's, in its own namespace. Uninstalling the wheel leaves them
**dormant, not revoked** — nothing reads them, so every grant stops resolving; reinstalling
restores every grant, org link and pending invite exactly as they were. Erasing the data is a
tenant or conversation erase, not an uninstall.

See ADR 0059 for this decision and [ADR 0017](../../docs/adr/0017-the-access-model.md) for the
access model itself.
