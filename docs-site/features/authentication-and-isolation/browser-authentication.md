# Browser authentication

The full/standalone chat variant signs the user in with Google through `rb2-auth`: an
authorization-code OAuth2 exchange that ends in an opaque, server-held session — not a JWT, and
not something the browser ever has to parse.

## The package boundary

`rb2-auth` is a **serve extension** and depends on `ragbits`; core depends on no auth package
(@nb/adr/0045). It once ran the other way, and duplicated a handful of helpers (`load_env`,
`default_tenant`, `base_url`, ...) by hand to avoid the cycle that would have caused — those
live in `rb2.config` now and are simply imported.

Core owns the *seam*, in `ragbits.identity`: the `Principal` type, the provider chain
`get_principal` walks, and the `UserDirectory` protocol sharing reads. `rb2-auth` supplies an
implementation of that seam and nothing in core knows it is Google. Uninstalling the
distribution leaves a server that boots, serves no `/api/auth/*`, and 401s every protected
route — which is the test that keeps the boundary honest.

## The flow

1. `GET /api/auth/authorize/google?return_to=<url>` — persists `(state, return_to)` server-side
   (`save_oauth_state`) and returns `{authorize_url, state}`. The frontend redirects the whole
   page to `authorize_url`.
2. Google redirects back to `GET /api/auth/callback/google?code&state`. The callback:
   - Rejects a denied-consent callback (`error=access_denied`, no `code`) with a clean `302` to
     `/` — not a `422`.
   - Consumes `state` exactly once (`consume_oauth_state` deletes on read) — a replayed callback
     fails.
   - Exchanges `code` for a Google access token, then calls Google's `userinfo` REST endpoint to
     build a `User`. The access token's `id_token` is never parsed — identity comes from the
     userinfo response, not a decoded claim.
   - Mints an opaque `session_id` (`secrets.token_urlsafe(32)`), stores it server-side in
     `auth/sessions`, and sets it as an `httponly`, `samesite=lax` cookie with `secure` derived
     from the server's own `base_url()` scheme — not hardcoded `True`. A hardcoded `Secure` flag
     silently drops the cookie when the deployment is still on plain HTTP, which is exactly the
     bug `test_google_oauth2_flow_authorize_callback_agui_and_history` guards against.
   - Redirects to the vetted `return_to` (see below) or `/`.
3. Every subsequent request rides the `session_id` cookie. `GET /api/auth/user` resolves it to
   `{user_id, username, email, full_name, groups}`, or `401` if missing/expired.
4. `POST /api/auth/logout` revokes the session and clears the cookie.

## Identity: `Principal`

Every protected route depends on `get_principal(request) -> Principal`. It walks the identity
providers the installed extension contributed, in the order that extension chose — for
`rb2-auth`, a bearer embed token, then the session cookie — followed by the dev escape hatch
when it is switched on.

Each provider answers with one of three outcomes, and the third is the reason this is not a
`Principal | None`: `Resolved` returns the caller, `Absent` means "no credential of my kind is
here, try the next one", and `Rejected` **ends the walk immediately**. So a credential that *is*
presented but invalid (garbage bearer, unknown or expired cookie) 401s; it never falls through
to the next mechanism, and never to the escape hatch.

```python
@dataclass
class Principal:
    user_id: str
    tenant_key: str
    email: str | None = None
    groups: list[str] = field(default_factory=list)
    anonymous: bool = False  # the dev principal; sharing and connections refuse it
```

## Tenant derivation

`derive_tenant_key(user)` decides whether a signed-in user's conversations belong to an
organization-wide tenant or to a tenant of one:

```python
def derive_tenant_key(user: User) -> str:
    hd = user.metadata.get("hd")
    if hd and user.metadata.get("verified_email"):
        return str(hd)
    return user.user_id
```

A Google Workspace hosted domain (`hd`), present only when Google's own `verified_email` flag is
also set, makes the whole organization share one `tenant_key`. A personal Gmail account has no
`hd` and becomes its own tenant. This runs once, at sign-in — never re-derived per request from a
claim that could have gone stale.

## The open-redirect guard

`return_to` is attacker-controlled input riding a query string through a redirect chain, so it's
validated, not trusted: `validate_return_to()` accepts a relative path only if it isn't
protocol-relative (`//evil.example`) or a backslash bypass (`/\evil.example`) — both are
browser-normalization tricks a naive "starts with `/`" check would miss — and accepts an absolute
URL only if it matches the configured CORS allowlist. Anything else is silently dropped and the
callback falls back to `/`.

## Configuration

| Env var | Purpose |
| --- | --- |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | Enables Google OAuth2. Unset (or left at the `.env.example` placeholder `CHANGE_ME`) reports `authentication.enabled: false` rather than failing a Google call. |
| `BASE_URL` (falls back to `AGUI_HOST`/`AGUI_PORT`) | Builds the OAuth2 callback URL and, indirectly, the cookie's `secure` flag. |
| `AGUI_ALLOWED_ORIGINS` | CORS allowlist; also the absolute-URL half of `validate_return_to`. A literal `*` raises at startup — browsers reject wildcard origins combined with credentialed requests, so this fails loudly instead of silently breaking sign-in later. |
| `RAGBITS_AUTH_DISABLED` | The dev escape hatch — see [User context](user-context.md). |

If auth is unconfigured and the escape hatch is off, the server logs a loud startup warning:
cookie-based sign-in is unavailable and every request without a valid embed bearer token will
401. An hourly background loop purges expired sessions and OAuth2 states from `auth/sessions` /
`auth/oauth_states`.

## Storage

The auth tables live in the same embedded database file as `rb2.history`, under the `auth`
module namespace (`auth/users`, `auth/sessions`, `auth/oauth_states`) — one file serves both by
default — but `conversations.user_id` deliberately does not reference `auth/users` (the two
modules only share the file). `user_id` stays an opaque string so the history
store keeps working even if the auth backend is swapped or its rows are pruned independently.
`auth/users` is a durable profile, refreshed on every sign-in, and outlives any individual
session.

## The frontend gate

`SignInGate` guards only the full/standalone widget variant, and only once `/api/config` has
confirmed `authentication.enabled: true` — the widget shows a loading placeholder rather than
risk flashing unauthenticated chrome while that's still unknown. On mount it calls
`GET /api/auth/user` with `credentials: 'include'`; a non-`ok` response (typically `401`) renders
a "Sign in with Google" screen that redirects the page to `authorize_url` on click. Signing out
posts to `/api/auth/logout` and remounts the gate to force a fresh check.

The embedded widget variant never renders this gate — it authenticates through an
[embedded-widget token](embedded-widget-tokens.md) instead, since it can't run a full-page OAuth2
redirect inside a host page.

## Decisions behind this

- **Devlog 0013 — per-user isolation baseline.** Builds directly on the `Principal`/session
  shape introduced here; see [Tenant and owner isolation](tenant-and-owner-isolation.md).
