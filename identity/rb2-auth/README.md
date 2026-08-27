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
  database via `AuthConfig.backend(db)`. Wire it in via `app.use(auth(...))`.
- **`EmbedTokenProvider`** / **`SessionCookieProvider`** (`identity.py`) — the two
  `rb2.serve.identity.IdentityProvider`s this package contributes, in precedence order:
  `Authorization: Bearer <embed-token>` first (the embedded-widget case — see `embed_tokens.py`),
  then the `session_id` cookie (the logged-in browser case). Core's `rb2.serve.identity.get_principal`
  walks them; a credential that is presented and invalid ends the walk rather than falling
  through to the next one.
- **`SignInRegistry`** / **`SignInProvider`** (`registry.py`) — the sign-in providers this project
  serves, in the order a sign-in screen offers them, behind two protocols: `RedirectProvider`
  (an issuer round trip) and `CredentialsProvider` (a secret this project verifies itself). Held on
  `app.state.sign_in_providers`, and the one place the routes, `/api/config` and the console's
  create-user validation ask what this server offers ([ADR 0049](../../docs/adr/0049-sign-in-providers-are-a-registry-and-identities-are-provider-scoped.md)).
  Not to be confused with the two `IdentityProvider`s below: those recognize a caller who is
  already signed in.
- **`OidcSignInProvider`** (`oidc.py`) — any OpenID Connect issuer, configured by issuer URL alone;
  its endpoints come from the issuer's discovery document, fetched on first use and checked before
  it is trusted ([ADR 0050](../../docs/adr/0050-a-generic-oidc-provider-is-configured-by-issuer-and-discovers-the-rest.md)).
- **`router`** — `/api/auth/providers`, `/api/auth/{authorize,callback}/{provider}`, `/login`,
  `/logout`, `/user`, `/embed-token`. `/providers` is the unauthenticated list a client reads
  before signing in — it exists because `/api/config` belongs to the web channel, so a server
  installed without the SPA would otherwise publish this package's own facts nowhere. `/authorize/google` *is* the generic route, which is what keeps an already
  registered callback URL resolving unchanged.
- **`AuthSessionStore`** — ragbits-db-backed `SessionStore` over the `auth/*` tables (`tables.py` —
  the deliberate tenant-exception module: identity precedes tenancy). It also satisfies
  `rb2.serve.identity.UserDirectory` structurally, which is how core names people in a share without
  importing this package. `AUTH_SCHEMA` reaches `rb2.db.apply_schemas` through the extension.
- **`auth(...)`** / **`extension()`** — the `Extension` this package registers. Configure it
  explicitly with `app.use(auth([...]))` or `app.use(auth(auth_config=AuthConfig(...)))`, or let it
  read the environment. (`google_oauth(...)` is the deprecated former name.)

Harvested and adapted from the `feature/google-sso` exploration branch's `packages/auth` — see
`backends.py`/`session_store.py`/`router.py` docstrings for what changed and why.
