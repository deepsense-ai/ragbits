# rb2-auth

The Auth capability for `ragbits` apps — one of the five capabilities (Chat, API, Auth,
Observability, Impact) `rb2.create_app()` products get. Imports as `rb2.auth`.

This is a **serve extension**: installing the distribution is what turns sign-in on, via the
`rb2.extensions` entry point. It depends on `ragbits`, never the reverse ([ADR 0039](../../docs/adr/0039-identity-is-a-core-seam-with-a-three-valued-provider-chain.md)) — core
owns the identity *seam* in `rb2.serve.identity` and this package supplies an implementation of it,
so nothing in core knows the provider is Google. It owns the `auth/*` namespace in the embedded
rb2-db file, which is also its extension id.

- **`OAuth2AuthenticationBackend`** / **`GoogleOAuth2Provider`** — Google OAuth2/SSO, session-backed.
- **`AuthConfig`** — static config (client id/secret, provider, redirect URI) held on
  `app.state.auth_config`; each request builds a short-lived backend over the process-wide
  database via `AuthConfig.backend(db)`. Wire it in via `app.use(google_oauth(...))`.
- **`EmbedTokenProvider`** / **`SessionCookieProvider`** (`identity.py`) — the two
  `rb2.serve.identity.IdentityProvider`s this package contributes, in precedence order:
  `Authorization: Bearer <embed-token>` first (the embedded-widget case — see `embed_tokens.py`),
  then the `session_id` cookie (the logged-in browser case). Core's `rb2.serve.identity.get_principal`
  walks them; a credential that is presented and invalid ends the walk rather than falling
  through to the next one.
- **`router`** — `/api/auth/{authorize,callback}/google`, `/logout`, `/user`, `/embed-token`.
- **`AuthSessionStore`** — ragbits-db-backed `SessionStore` over the `auth/*` tables (`tables.py` —
  the deliberate tenant-exception module: identity precedes tenancy). It also satisfies
  `rb2.serve.identity.UserDirectory` structurally, which is how core names people in a share without
  importing this package. `AUTH_SCHEMA` reaches `rb2.db.apply_schemas` through the extension.
- **`google_oauth(...)`** / **`extension()`** — the `Extension` this package registers. Configure
  it explicitly with `app.use(google_oauth(AuthConfig(...)))`, or let it read the environment.

Harvested and adapted from the `feature/google-sso` exploration branch's `packages/auth` — see
`backends.py`/`session_store.py`/`router.py` docstrings for what changed and why.
