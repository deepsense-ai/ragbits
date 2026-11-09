# rb2-auth-slack

Sign in with Slack for [`rb2-auth`](../rb2-auth/README.md). Imports as `rb2.auth_slack`
([ADR 0165](../../docs.old/adr/0165-sign-in-issuers-are-distributions-of-their-own.md)).

Slack's sign-in is OpenID Connect, so it sits on the same seat as Google: the ID token is verified
against Slack's published keys and identity comes from it.

```bash
SLACK_CLIENT_ID=...
SLACK_CLIENT_SECRET=...
SLACK_TEAM_ID=T0123ABC   # optional: admit this workspace only
```

Give the Slack app the `openid`, `email` and `profile` user scopes and register
`{BASE_URL}/api/auth/callback/slack` as its redirect URL.

- **`SlackOAuth2Provider`** — Slack's endpoints, issuer and key set as constants.
- **`for_team(team_id)`** — Slack admitting one workspace: the verified `https://slack.com/team_id`
  claim must name it, or the sign-in is refused (403).
- **`team_tenant`** — the workspace is the tenant (`slack:<team id>`); a login with no workspace
  claim is a tenant of one.
- **`provider_from_env()`** — the `rb2.auth.providers` entry point (ADR 0260).

Behind the launcher, the login hook receives only `sub` and `email`, so a workspace-restricted Slack
provider refuses those logins: nothing in them shows which workspace the person belongs to.
