# rb2-auth-google

Google sign-in for [`rb2-auth`](../rb2-auth/README.md). Imports as `rb2.auth_google`
([ADR 0165](../../docs.old/adr/0165-sign-in-issuers-are-distributions-of-their-own.md)).

Installing it offers a Google button wherever the environment configures a client and the app states
no provider list of its own:

```bash
GOOGLE_CLIENT_ID=...
GOOGLE_CLIENT_SECRET=...
GGG_URL=...     # optional: group membership from the Google Groups service
GGG_TOKEN=...
```

Register `{BASE_URL}/api/auth/callback/google` as the client's redirect URI.

- **`GoogleOAuth2Provider`** — Google's endpoints, issuer and key set as constants; identity is the
  verified ID token ([ADR 0072](../../docs.old/adr/0072-the-id-token-is-verified-against-the-issuers-published-keys.md)).
- **`derive_tenant_key`** — Google's tenant rule: the verified Workspace domain (`hd`), else a tenant
  of one.
- **`google_groups(url, token)`** — the Google Groups service as `AuthConfig(groups_for=...)`, parent
  groups expanded.
- **`provider_from_env()`** — the `rb2.auth.providers` entry point (ADR 0260).

An app that states its providers uses the constant directly:

```python
OAuth2SignInProvider(
    AuthConfig(provider=GoogleOAuth2Provider, client_id=..., client_secret=..., redirect_uri=...),
    user_factory=acme_user,
)
```
