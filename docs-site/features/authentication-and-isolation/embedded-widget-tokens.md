# Embedded-widget tokens

An embedded widget runs inside someone else's page, on someone else's origin. It cannot run the
full-page redirect that [browser authentication](browser-authentication.md) depends on, so it
authenticates a different way: the *host* mints a short-lived, signed token server-to-server and
hands it to the widget as a prop.

## Shape

An embed token is `base64url(json payload).base64url(HMAC-SHA256 signature)`, where the payload
is `{user_id, tenant_key, exp}`. It is deliberately not a full JWT — no header, no algorithm
negotiation, one fixed signing scheme — because the only two operations it ever needs are "mint"
and "verify," both inside code the framework itself controls.

- **Minted** by `POST /api/auth/embed-token`, guarded by
  `Authorization: Bearer <EMBED_SIGNING_SECRET>` compared with `hmac.compare_digest` (constant
  time). This endpoint is called from the host application's own backend — never from a browser,
  since the signing secret would be exposed to anyone who opened devtools.
- **Verified** by `verify_embed_token(token, secret)`: checks the signature, then the payload
  shape, then `exp`. Any failure — tampered signature, malformed payload, expired token — returns
  `None`. Verification does no database lookup, so the widget's auth path stays stateless: no
  session store round trip on every `/agui` call.
- **Default TTL is 15 minutes.** A widget embedded on a long-lived page needs the host to
  periodically re-mint and hand it a fresh token; the framework does not refresh tokens on its
  own.

## Wiring it into the widget

`ChatWidget` takes an optional `token` prop. When set, every HTTP call the widget makes —
`runAgent`, the history client's list/get/rename/delete calls — carries
`Authorization: Bearer <token>` instead of relying on cookies. Passing a `token` also turns off
`SignInGate` entirely for that widget instance: the two authentication paths are mutually
exclusive per instance, never combined.

```tsx
<ChatWidget token={EMBED_TOKEN} variant="embedded" />
```

The reference embed-demo app (`frontend/apps/embed-demo`) reads a pre-minted token from
`VITE_EMBED_TOKEN` for local development, but the comment in that file spells out the real
production flow: the host's own backend calls the mint endpoint with the shared signing secret,
and only the resulting short-lived token ever reaches the browser.

## Server-side identity

On the server, `get_principal()` tries the bearer embed token first, before the session cookie
and before the dev escape hatch. A valid embed token resolves straight to a `Principal` built
from its payload — no session row, no cookie. Everything downstream (owner checks, tenant
scoping, [user context](user-context.md)) treats an embed-token `Principal` identically to a
cookie-authenticated one; there is no reduced-trust tier for embedded callers.

## Configuration

| Env var | Purpose |
| --- | --- |
| `EMBED_SIGNING_SECRET` | The shared secret used to both mint and verify embed tokens. Must match on whichever service calls `/api/auth/embed-token` and on the ragbits server itself. |

## Decisions behind this

- **Devlog 0013 — per-user isolation baseline** treats an embed-token `Principal` and a
  cookie-session `Principal` as the same input to the owner checks in
  [Tenant and owner isolation](tenant-and-owner-isolation.md) — the isolation boundary doesn't
  know or care which authentication path produced the caller's identity.
