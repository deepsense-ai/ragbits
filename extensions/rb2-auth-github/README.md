# rb2-auth-github

Sign in with GitHub for [`rb2-auth`](../rb2-auth/README.md). Imports as `rb2.auth_github`
([ADR 0165](../../docs.old/adr/0165-sign-in-issuers-are-distributions-of-their-own.md)).

```bash
GITHUB_CLIENT_ID=...
GITHUB_CLIENT_SECRET=...
GITHUB_ORG=acme   # optional second lock on the organization, see below
```

Browser sign-in is the launcher's, so declare GitHub there too
([ADR 0276](../../docs/adr/0276-the-launcher-signs-people-in-with-github-and-reads-identity-from-its-api.md)):

```toml
[[server.console_auth.providers]]
name = "github"
kind = "github"
display_name = "GitHub"
client_id = "${GITHUB_CLIENT_ID}"
client_secret = "${GITHUB_CLIENT_SECRET}"
organization = "acme"   # optional: admit this organization's active members only
```

Register `{public_url}/api/auth/callback/github`, the launcher's address, as the OAuth app's callback
URL.

GitHub's OAuth apps mint no ID token, so identity is read from GitHub's API during the sign-in:
`/user` for the numeric id (the identity's `sub`), `/user/emails` for the primary address and whether
GitHub verified it. The launcher's `kind = "github"` provider does this and drops the access token
when the sign-in ends; **`GitHubSignInProvider`** takes the result through the launcher's login hook
and builds the user, the tenant, the account and the session.

With `organization` on the launcher's entry, the launcher also asks for `read:org`, admits active
members only and forwards the organization as a claim; those people share the tenant `github:<org>`.
Without it, every user is a tenant of one. `GITHUB_ORG` on the application's side is a second lock:
set, it refuses any login the launcher did not check against that same organization, so set it only
together with `organization` on the launcher's entry.

GitHub Enterprise Server is not covered, and GitHub brings no groups.
