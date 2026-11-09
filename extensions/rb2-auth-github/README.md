# rb2-auth-github

Sign in with GitHub for [`rb2-auth`](../rb2-auth/README.md). Imports as `rb2.auth_github`
([ADR 0165](../../docs.old/adr/0165-sign-in-issuers-are-distributions-of-their-own.md)).

```bash
GITHUB_CLIENT_ID=...
GITHUB_CLIENT_SECRET=...
GITHUB_ORG=acme   # optional: admit this organization's active members only
```

Register `{BASE_URL}/api/auth/callback/github` as the OAuth app's callback URL.

GitHub's OAuth apps mint no ID token, so **`GitHubSignInProvider`** reads identity from GitHub's API
during the sign-in — `/user` for the numeric id (the identity's `sub`), `/user/emails` for the primary
address and whether GitHub verified it — and drops the access token when the sign-in ends. With
`organization`, it also asks for `read:org` and admits active members only; they share the tenant
`github:<org>`. Without it, every user is a tenant of one.

Behind the launcher this provider is not available: the launcher's sign-in verifies an ID token, and
GitHub has none to give it.
