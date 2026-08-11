# rb2-auth

The Auth capability for `ragbits` apps — one of the five capabilities (Chat, API, Auth,
Observability, Impact) `rb2.create_app()` products get. Imports as `rb2.auth` (namespace
package — the core `rb2` distribution depends on this, not the other way around, so this
package has no `ragbits` dependency itself and owns its own `auth/*` namespace in the embedded
rb2-db file).

- **`OAuth2AuthenticationBackend`** / **`GoogleOAuth2Provider`** — Google OAuth2/SSO, session-backed.
- **`AuthConfig`** — static config (client id/secret, provider, redirect URI) held on
  `app.state.auth_config`; each request builds a short-lived backend over the process-wide
  database via `AuthConfig.backend(db)`. Wire it in via `RagbitsApp.set_auth(...)`.
- **`get_principal`** — the FastAPI dependency every protected route resolves the caller through:
  `Authorization: Bearer <embed-token>` first (the embedded-widget case — see `embed_tokens.py`),
  then the `session_id` cookie (the logged-in browser case).
- **`router`** — `/api/auth/{authorize,callback}/google`, `/logout`, `/user`, `/embed-token`.
- **`AuthSessionStore`** — ragbits-db-backed `SessionStore` over the `auth/*` tables (`tables.py` —
  the deliberate tenant-exception module: identity precedes tenancy). Pass the exported
  `AUTH_SCHEMA` to `rb2.db.apply_schemas` at boot.

Harvested and adapted from the `feature/google-sso` exploration branch's `packages/auth` — see
`backends.py`/`session_store.py`/`router.py` docstrings for what changed and why.
