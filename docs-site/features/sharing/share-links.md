# Conversation share links

One live **org link** per conversation: an opaque token that grants access to *every member of the
owner's organization* who opens it, at a permission the owner picks. There is no redemption step,
no per-recipient state, and no email involved — the link row itself is the grant, evaluated on
every read. Sharing is within-tenant only; for inviting a specific person, see
[Grants and write access](grants-and-write-access.md).

All sharing routes require real authentication: under `RAGBITS_AUTH_DISABLED` the whole router
answers `503` — "share with a specific user" is meaningless when every caller collapses to the
one synthetic dev principal.

## Creating and revoking

The owner manages the link from the share modal (any conversation row's share action):

| Route | What it does |
| --- | --- |
| `POST /api/conversations/{id}/share-links` | Mint the conversation's org link, or re-permission the one it already has. Returns the opaque token; the frontend builds the URL from its own origin. |
| `DELETE /api/conversations/{id}/share-links/{token}` | Revoke it. Because the link *is* the grant, this withdraws access from everyone reaching the conversation through it, at once. Idempotent. |

Changing a link between `read` and `write` **keeps the existing token**, so a URL already
circulating in a channel keeps working. Rotating the token is deliberately a separate act:
revoke, then create. Per-person grants are independent of the link and survive its revocation.

## Opening a link

`GET /api/share-links/{token}` resolves the token to a conversation id — and grants nothing. The
app then loads the conversation normally, and the org-link branch of `effective_permission` (the
single access decision, in `ConversationShareStore`) is what admits the caller.

Two triggers, one per widget variant:

- **Full app:** the standalone app owns its URL and picks `?share=<token>` up from it on load,
  then strips the parameter. This is also how the OAuth flow arrives — the login redirect reloads
  the page with the token still in the URL and a fresh session, so the second load succeeds.
- **Embedded widget:** an embedded widget must not consume its host page's URL, so the host reads
  its own `?share=` and passes it as the `shareToken` prop. Opening is keyed on the token
  *value*: a new token passed later (an SPA route change) opens it; a re-render with the same
  token does not.

## Nothing is consumed

A link is a **standing grant to the organization**, not a one-time invitation. Opening it twice,
or by two people, is the ordinary case rather than a race; handing the same token to the widget
again is harmless. That is also why the resolve endpoint is a plain lookup — there is no
"already redeemed" state to protect.

## Permissions

The owner picks `read` or `write` per link:

| Permission | Grants |
| --- | --- |
| `read` | View the transcript. The widget renders no composer at all ("Shared with you · read-only"), and tool-confirmation buttons render disabled. |
| `write` | Also continue the conversation. The composer is live, with a notice that replies are visible to everyone with access. |

Either way the conversation stays *someone else's*: owner-only affordances (rename, delete,
message ratings) remain off — see
[Grants and write access](grants-and-write-access.md) for the exact rules.

## Failure modes

- **404** — unknown, revoked, or another organization's token. All three are indistinguishable
  by design: tokens are unguessable, so the only way to probe the endpoint is to already hold
  one. The widget strips the `?share=` parameter and shows the server's reason in a dismissible
  banner.
- **401 before login (full app)** — expected on the first load of a shared URL: the token is left
  in the URL, no warning is shown, and the post-login reload retries it.
- **401 in the embedded widget** — the embed token was rejected; the widget cannot run a login
  itself, so it shows the session-expired banner and fires `onAuthError` for the host to re-mint.
