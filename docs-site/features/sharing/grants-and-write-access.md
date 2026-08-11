# Grants and write access

Share a conversation with a specific person by email, at `read` or `write`. Nothing is mailed and
no token changes hands — the recipient discovers the share **in the app**, under "shared with
you", badged as new. Sharing is within-tenant; for the whole-organization link, see
[Share links](share-links.md). Like all sharing, this is `503`'d under `RAGBITS_AUTH_DISABLED`.

## Inviting by email

`POST /api/conversations/{id}/invites` with `{email, permission}` — owner only (every non-owner
outcome is a 404, before the email is even looked at). Three outcomes:

| Outcome | When | What happens |
| --- | --- | --- |
| `granted` | The address belongs to a known user in this tenant | The grant lands on their `user_id` immediately. Re-inviting updates the permission; inviting yourself is a no-op. |
| `pending` | No signed-in user has that address (or their tenant can't be confirmed yet) | The share is **parked** against the address and claimed on their first verified sign-in. |
| `400` | The address belongs to a user in *another* organization | Refused plainly — a cross-tenant grant would never resolve. |

A `pending` response may carry `outside_org: true` when the address looks unable to ever join
this organization (a personal-account tenant, or a different domain). It is a **warning, never a
refusal** — Workspace domain aliases mean a legitimate colleague can carry an off-domain address.

## Verified-email claiming

A pending share is claimed only by a principal whose **email is verified**
(`Principal.email_verified`) and whose derived tenant matches — an unverified or self-asserted
address must never claim a grant addressed to an address it hasn't proven; embed tokens carry no
email and never claim. Claiming happens on the conversation reads (list/load), not at sign-in:
a share invited *while* the recipient is already signed in lands on their next list refresh
instead of waiting for a re-login.

Pending shares expire after `RAGBITS_PENDING_SHARE_TTL_DAYS` (default 30); re-inviting restarts
the clock. An expired row is never claimed, and the owner can withdraw one early
(`DELETE /api/conversations/{id}/pending-shares/{email}`).

## Managing grants

`GET /api/conversations/{id}/shares` (owner only) lists current grantees (with name/email where
known), pending addresses, and the org link if live. `PATCH .../shares/{user}` flips a grantee
between `read` and `write` — 404 if they were never invited; flipping is not a way to invite.
`DELETE .../shares/{user}` revokes, idempotently and owner-scoped: a non-owner's attempt is a
silent no-op that reveals nothing.

The effective permission is always the **highest** of three sources: ownership (always write), a
direct grant, and the live org link — combined in one place
(`ConversationShareStore.effective_permission`).

## What a grantee can and cannot do

Two independent flags shape the widget for a shared conversation:

- **`permission`** gates continuation. `read` renders no composer and disables live
  tool-confirmation buttons (clicking would POST into the owner's conversation and be refused
  server-side). `write` renders a live composer with a notice: *"your replies are visible to
  everyone with access"* — replies land in the shared conversation itself, attributed to their
  author in replay.
- **`owned`** gates the owner-only affordances. A grantee — even with write — cannot rename,
  delete, or share the conversation (the sidebar offers none of those on shared rows), and gets
  no message thumbs: ratings are the owner's private record, so the feedback plugin contributes
  no thumbs when the conversation is someone else's.

The conversation list marks shared rows with who shared them (`shared_by`) and badges ones not
yet opened (`unseen`). Rows reachable only through the org link are never badged — an org-wide
link would otherwise light up everyone's sidebar.

## Not shipped

Usage and cost of a turn written by a grantee are still recorded against the conversation as a
whole, not attributed to the writing user.
