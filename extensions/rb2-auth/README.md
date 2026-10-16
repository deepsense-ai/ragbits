# rb2-auth

The Auth capability for `ragbits` apps — one of the five capabilities (Chat, API, Auth,
Observability, Impact) `rb2.create_app()` products get. Imports as `rb2.auth`.

This is a **serve extension**: installing the distribution is what turns sign-in on, via the
`rb2.extensions` entry point. It depends on `ragbits`, never the reverse ([ADR 0039](../../docs/adr/0039-identity-is-a-core-seam-with-a-three-valued-provider-chain.md)) — core
owns the identity *seam* in `rb2.serve.identity` and this package supplies an implementation of it,
so nothing in core knows the provider is Google. It owns the `auth/*` namespace in the embedded
rb2-db file, which is also its extension id.

- **Issuers are separate distributions** ([ADR 0165](../../docs/adr/0165-sign-in-issuers-are-distributions-of-their-own.md)):
  [`rb2-auth-google`](../rb2-auth-google/README.md), [`rb2-auth-slack`](../rb2-auth-slack/README.md)
  and [`rb2-auth-github`](../rb2-auth-github/README.md). Each registers an environment factory
  under the `rb2.auth.providers` entry point; installed and configured, it is offered. This package
  names no issuer itself.
- **`OAuth2Provider`** / **`OAuth2AuthenticationBackend`** — the shape an issuer fills (endpoints, ID-token
  facts, tenant rule, `admit`) and the shared code exchange, account resolution and session write.
- **`AuthConfig`** — static config (client id/secret, provider, redirect URI, an optional
  `groups_for` resolver) held on `app.state.auth_config`; each request builds a short-lived backend over the process-wide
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
  The document also decides how the token endpoint wants this client authenticated and where to end
  the session upstream ([ADR 0051](../../docs/adr/0051-an-issuer-owns-its-token-auth-tenant-rule-and-sign-out.md)).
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

## Adding a sign-in provider

A provider is a value in a list, not a subclass and not a code change to this package. There are
three ways in, in increasing order of effort — most deployments never get past the first.

**0. A named issuer, by installing it.** `uv add rb2-auth-google` (or `-slack`, `-github`) and set
its variables — `GOOGLE_CLIENT_ID`/`GOOGLE_CLIENT_SECRET`, `SLACK_CLIENT_ID`/`SLACK_CLIENT_SECRET`
(`SLACK_TEAM_ID` to admit one workspace), `GITHUB_CLIENT_ID`/`GITHUB_CLIENT_SECRET` (`GITHUB_ORG` to
admit one organization). Each is offered beside whatever else this project serves, in entry-point-name
order.

**1. An OpenID Connect issuer, from the environment.** Nothing to write. Point `OIDC_ISSUER` at any
conformant issuer — AWS Cognito, Okta, Auth0, Keycloak, Entra ID, Authentik — add a client id and
secret, and it is served beside whatever else this project offers:

```bash
OIDC_ISSUER=https://cognito-idp.<region>.amazonaws.com/<user-pool-id>
OIDC_CLIENT_ID=...
OIDC_CLIENT_SECRET=...
OIDC_NAME=cognito          # the {provider} in the route and the redirect_uri; default `oidc`
OIDC_DISPLAY_NAME=Cognito  # what the button says
```

The endpoints, the PKCE methods, the token-endpoint authentication method and the sign-out endpoint
all come from the issuer's own discovery document. Register
`{BASE_URL}/api/auth/callback/{OIDC_NAME}` as a redirect URI there and you are done. A partial
configuration is skipped with a warning naming the variable that is missing, rather than silently.

**2. Several providers, stated by the app.** When one environment-driven issuer is not enough — two
issuers, or an explicit order on the sign-in screen — hand `auth()` the list. Order is the order the
screen renders them:

```python
class AcmeUser(rb2.auth.User):
    department: str = ""


def acme_user(claims: dict) -> AcmeUser:
    base = GoogleOAuth2Provider.create_user_from_data(claims)
    return AcmeUser(**base.model_dump(), department=claims.get("hd", ""))


app.use(
    auth(
        providers=[
            OAuth2SignInProvider[AcmeUser](google_config, user_factory=acme_user),
            OidcSignInProvider(
                name="corp",
                issuer="https://id.corp.example",
                client_id=...,
                client_secret=...,
                redirect_uri=f"{BASE}/api/auth/callback/corp",
            ),
            OidcSignInProvider(
                name="cognito",
                issuer="https://cognito-idp.eu-west-1.amazonaws.com/eu-west-1_ab12",
                client_id=...,
                client_secret=...,
                redirect_uri=f"{BASE}/api/auth/callback/cognito",
                sign_out_return_param="logout_uri",
            ),
            PasswordSignInProvider(),
        ],
        user_model=AcmeUser,
    )
)
```

`examples/pydantic_travel/server.py` is this, running: four ways in, each skipped when unconfigured.
The list and the environment are mutually exclusive — passing a list means the environment is not
read, because which one wins would otherwise be guesswork.

**Your own user model.** `rb2.auth.User` is the base every provider produces; an app that needs
more on a user subclasses it and hands its provider a `user_factory` that returns the subclass.
`auth(user_model=...)` is the other half: it is the type `auth/sessions` rows are read back as (a
session keeps whatever the factory's model dumped) and the type whose `public_fields`
`/api/auth/user` reports beyond the base ones. Every other extra field stays server-side, like
`metadata`: publishing one is the app's decision (`public_fields = frozenset({"department"})` on the
model), not publishing never leaks. The factory may be a
coroutine function, for an app that asks a directory who this person is first. Two rules follow. The
extra fields need defaults, because a session written by a provider that has no app factory — the
local password login — is restored as the same model. And `user_id` is still the account's
([ADR 0071](../../docs/adr/0071-an-account-is-an-opaque-id-and-an-address-is-an-attribute.md)):
the store resolves the account and the id the factory proposed is replaced, so an app that keys
its own data on an issuer's subject keeps that subject on a field of its model rather than in
`user_id`.

**Behind the launcher.** When the Rust launcher owns browser sign-in
([ADR 0144](../../docs/adr/0144-shared-browser-authentication-is-owned-by-the-launcher.md)), it
verifies the person itself and then calls the project's `POST /api/launcher/auth/login`. This
extension hosts that hook
([ADR 0154](../../docs/adr/0154-the-launchers-login-hook-is-hosted-by-ragbits-auth.md)): the verified
login reaches the declared provider's `user_factory` as claims (`sub`, `email`, `email_verified`,
`provider`), the user and a session land in `auth/*`, and the launcher gets back `user_id`,
`session_id`, `email`, `full_name` and, when the app says so, `console_role`
([ADR 0151](../../docs/adr/0151-console-roles-may-come-from-the-applications-login-hook.md)). The
app's two callbacks ride on `auth()`:

```python
app.use(
    auth(
        providers=[OAuth2SignInProvider[AcmeUser](google_config, user_factory=acme_user)],
        user_model=AcmeUser,
        console_role=lambda user: "admin" if "admins" in user.groups else "",  # None = no opinion
        on_login=keep_google_tokens,  # async (LauncherLogin) -> None: user, session_id, the launcher's tokens
    )
)
```

A provider the app did not declare is refused (403), and so is an unverified address. The factory
refuses by raising `SignInRefused(detail, status_code=403 | 503)` — the same refusal, with the same
status, on the redirect callback. Without a launcher the route refuses every call, so leaving it
mounted costs nothing. Behind the launcher `/api/config` describes the launcher's providers
(`RAGBITS_AUTH_PROVIDERS`), not the registry's. An app that resolves its own principals there — it
reads the launcher's assertion itself — passes `contribute_identity=False`, because the identity
seam admits one contributor ([ADR 0039](../../docs/adr/0039-identity-is-a-core-seam-with-a-three-valued-provider-chain.md)),
and reads the session back with `session_store(app)`. That app also gets none of the browser
sign-in routes (`/api/auth/login`, `authorize`, `callback`, `logout`, `user`), since nobody would
read a session they created; the account administration under `/api/auth/admin/` and the hook stay.

**Reconnecting a provider.** An app that keeps a provider's refresh token for work done while the
person is away answers `GET /api/auth/credentials/{provider}/status` through
`auth(credential_status=...)`: called with the signed-in principal and the provider's name, it
returns the JSON the browser reads (`{"offline_access": false}`, say) or `None` for a provider it
holds nothing for (404). The answer is never cached. Reconnecting is a sign-in started again
(`GET /api/auth/authorize/{provider}` and follow `authorize_url`): behind the launcher every Google
sign-in carries `access_type=offline&prompt=consent`, so a fresh refresh token comes back through
`on_login`.

**3. A provider of your own.** Implement `RedirectProvider` (`start` / `complete` / `sign_out_url`)
or `CredentialsProvider` (`authenticate`) and put it in the same list — `rb2-auth-github` is one,
for an issuer with no ID token. To have it found without a list, register a factory under the
`rb2.auth.providers` entry point. Nothing else changes: the
routes, `/api/auth/providers`, `/api/config`, the sign-in screen and the console's create-user form
all read the one registry.

### What a provider owns

Three things issuers genuinely disagree about live on the provider rather than in shared code, which
is what keeps a second issuer from needing a branch ([ADR 0051](../../docs/adr/0051-an-issuer-owns-its-token-auth-tenant-rule-and-sign-out.md)):

| | |
|---|---|
| `token_auth` | `basic` or `body` — how the token endpoint wants the client authenticated. Discovered; Basic when the issuer offers it or says nothing. |
| `tenant_from` | Which tenant its users land in. Google keys on the Workspace `hd`; an OIDC issuer is its own tenant, so one pool is one organisation. |
| `end_session_url` / `end_session_return_param` | Where to end the session upstream, and what that endpoint calls the return URL (`post_logout_redirect_uri`, or Cognito's `logout_uri`). |

Harvested and adapted from the `feature/google-sso` exploration branch's `packages/auth` — see
`backends.py`/`session_store.py`/`router.py` docstrings for what changed and why.
