# OAuth 2.0 connections

`OAuth2Resolver` is the shipped `Connectable` credential resolver: it runs a real
authorization-code exchange against a third-party provider, stores the resulting tokens, and
refreshes them transparently on later turns.

## The flow

1. The user clicks **Connect** in the widget's connections panel. The frontend opens a blank
   popup window synchronously, inside the click handler — before awaiting anything — because a
   popup opened after an `await` loses the click's user-activation and gets blocked by the
   browser (Safari especially).
2. The frontend calls `GET /api/connections/{id}/authorize?return_to=<current URL>`. The server
   builds the provider's authorization URL and persists a short-lived (10 minute), single-use CSRF
   state row keyed by a random `state` value, recording which `scope_key` and `connection_id` it
   belongs to. The popup is navigated to that URL.
3. The provider redirects back to one shared route, `GET /api/connections/callback`, common to
   every connection and every provider — the redirect itself carries no `connection_id`. The CSRF
   state row *is* the dispatch table: consuming it (delete-on-read, so it can't be replayed) is
   what tells the callback which resolver to hand the code to.
4. The resolver exchanges the code for tokens, upserts a `ConnectionGrant`, and the callback route
   renders a small HTML page that `postMessage`s the result to `window.opener` and closes. The
   panel's listener checks the message's origin against the *API's* origin (not the frontend's —
   they routinely differ in development) and that it came from the popup it actually opened,
   before trusting it.

Declining consent (`error=access_denied`) or presenting an invalid/expired/already-used state
writes no grant and renders a page explaining the failure — never a raw error page.

## Storage and encryption

Grants live one row per `(scope_key, connection_id)` in `auth_connection_grants`:
`credential_data` is opaque text — the resolver's own shape, not a fixed schema — encrypted with
Fernet under `RAGBITS_CONNECTION_ENCRYPTION_KEY` when set. Left unset, credentials are stored in
plaintext and the server logs one loud warning per process, not per write — a deliberate soft
failure so a local dev setup keeps working without the key configured, while a real deployment
that forgets it can't miss the warning in its logs.

## `resolve()`: connected means usable, not merely granted

`GET /api/connections` and the tool-resolution path both ask the same question — `resolver.resolve()`
— rather than checking whether a grant row exists. A grant revoked upstream (the user removes the
app's access at the provider) leaves the row behind; only attempting to actually use it reveals
it's dead. `resolve()`:

- Returns `None` if there's no grant at all.
- Returns the stored access token directly, with no network call, if it isn't expired.
- If expired, requires a stored refresh token; refreshes it, keeping the existing refresh token if
  the provider's response omits a new one — a provider that doesn't rotate refresh tokens
  otherwise loses connectivity the moment a token is naively overwritten with nothing. On refresh
  failure, returns `None` without touching the stored grant.

An unreadable existing grant (a rotated encryption key, a corrupted row) is treated as no grant at
all: reconnecting forces fresh consent and simply overwrites it, so the connection self-heals
rather than getting permanently stuck.

## A known gap: partial consent isn't detected

A provider's consent screen can let a user grant some requested scopes and deny others while
still approving the connection overall. `resolve()` only checks that a token exists and isn't
expired — it never compares the scopes the token actually carries against the scopes the
connection requested. The result: the widget shows a green "Connected" light, the agent is
offered the full tool set, and every call that needs a denied scope comes back a bare `403` with
no signal that the real problem is a scope, not a broken connection. Everything needed to fix this
already exists — the token response's granted-scope list is parsed and stored — but nothing
compares it to what was requested. Filed and not yet fixed; see the linked task below for the
open design question (reject the connection outright, or filter the tool list to what's actually
granted).

## Other known gaps

- **Refresh isn't concurrency-safe.** `resolve()`'s refresh is an unlocked read-modify-write.
  Harmless for a provider that doesn't rotate refresh tokens (Google), but a real hazard for one
  that does: two turns racing a refresh could have the loser overwrite the winner's good token.
- **Disconnect is local-only.** `DELETE /api/connections/{id}` removes the stored grant but never
  calls the provider's own revoke endpoint — the app keeps showing up under the user's
  third-party-access list at the provider, and the forgotten refresh token stays valid there.

## Decisions behind this

- **ADR 0006 — Connections are resolver-shaped.** Why a generic OAuth2 resolver, parameterized by
  provider, rather than one class per third party.
- **Task 0024 — verify granted scopes on `resolve()`, not just token presence.** The partial-consent
  gap above.
- **Task 0023 — make OAuth2 grant refresh atomic before a rotating-refresh provider lands.**
- **Task 0025 — revoke a connection upstream on disconnect.**
