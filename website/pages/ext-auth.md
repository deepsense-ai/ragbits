---
title: auth
head_title: auth · ragbits v2 extensions
eyebrow: Extension
lede: Turns a person the launcher signed in into an account in your app: which identity providers you admit, the tenant each person lands in, and who administers the console.
meta:
  - Package <code>rb2-auth</code>, with one package per identity provider: <code>rb2-auth-google</code>, <code>rb2-auth-github</code>, <code>rb2-auth-slack</code>
  - Shows up in the sign-in page and the console
---

## Use case {#use-case}

**Sign in with the company account.** Acme's support staff sign in with their Google Workspace accounts; the team lead also administers the console. Nobody else gets in.
{: .uc }

Acme Helpdesk is the support agent every extension page uses as its example. The launcher, the process that runs your app and serves the console, owns browser sign-in: a person signs in once for the chat and the console alike. With auth configured, the app says which identity providers it accepts, everyone in Acme's Workspace domain shares one tenant (the boundary data is kept within), and the team lead gets the console's `admin` role.

## Set it up {#set-it-up}

```bash
uv add rb2-auth
uv add rb2-auth-google     # one package per identity provider you sign people in with
```

Auth works as soon as it is installed: with nothing listed, it accepts whoever the launcher signed in. List it in `app.configure([...])` to say which providers the app admits and who gets a console role.

For local work, use the developer sign-in: a page where you describe the person you want to be. Declare it for the launcher in `ragbits.toml`:

```toml title="ragbits.toml"
[[server.console_auth.providers]]
name = "developer"
kind = "developer"
display_name = "Developer"
```

Then admit it in the app. `console_role` is a function from the signed-in user to a console role; here, whoever ticked `admin` on the developer page administers the console:

```python title="server.py"
from rb2.auth import DeveloperSignInProvider, auth

app.configure(
    [
        auth(
            providers=[DeveloperSignInProvider()],
            console_role=lambda user: "admin" if "admin" in user.metadata.get("roles", ()) else None,
        )
    ]
)
```

The launcher refuses to start with a developer entry unless it is bound to a loopback address, and the provider refuses every sign-in when `BASE_URL` is not local.

In production the launcher runs the redirect to the identity provider and verifies the ID token it gets back. Declare the issuer for it, and the address domains you let in. The entry's `name` must be the provider's name (`google`, `slack`, `github`), and the redirect URI to register at Google is `/api/auth/callback/google` on the launcher's public address:

```toml title="ragbits.toml"
[server.console_auth]
allowed_domains = ["acme.example"]

[[server.console_auth.providers]]
name = "google"
issuer = "https://accounts.google.com"
client_id = "${GOOGLE_CLIENT_ID}"
client_secret = "${GOOGLE_CLIENT_SECRET}"
```

On the app side, install the provider's package. Each one offers itself when its variables are set, and brings the rule that decides a person's tenant:

| Package | Environment | Tenant |
| --- | --- | --- |
| `rb2-auth-google` | `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | the verified Workspace domain; a personal account is a tenant of one |
| `rb2-auth-github` | `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET`, optional `GITHUB_ORG` | `github:<org>` when the launcher's entry names an `organization`, else a tenant of one |
| `rb2-auth-slack` | `SLACK_CLIENT_ID`, `SLACK_CLIENT_SECRET`, optional `SLACK_TEAM_ID` | `slack:<team id>` |

```python title="server.py"
from rb2.auth import auth, installed_providers_from_env

app.configure([auth(providers=installed_providers_from_env())])  # every installed provider whose variables are set
```

A stated list is closed: a sign-in through a provider that is not on it is refused, and if no provider's variables are set the list is empty and nobody gets in. To keep the developer sign-in out of production, pick the list by build with `in_debug(...)`, shown in [Configure in one place](extensions.html#configure-in-one-place).

GitHub is the exception to the ID token: it issues none. Its launcher entry is a kind of its own, with a client and no issuer. The launcher reads who signed in from GitHub's API (the account's numeric id and its primary, verified address) and drops the access token afterwards. With `organization` set, it admits only active members of that organization, and they share one tenant:

```toml title="ragbits.toml"
[[server.console_auth.providers]]
name = "github"
kind = "github"
display_name = "GitHub"
client_id = "${GITHUB_CLIENT_ID}"
client_secret = "${GITHUB_CLIENT_SECRET}"
organization = "acme"     # optional
```

`GITHUB_ORG` on the app's side is a second lock, not the check itself: set, the app refuses any sign-in the launcher did not check against that same organization. Set it only together with `organization` on the launcher's entry.

One limit follows from the launcher verifying Slack's ID token. The launcher passes on only the subject and the address unless its entry names more under `forward_claims`, and Slack's tenant rule and `SLACK_TEAM_ID` both read the `https://slack.com/team_id` claim: without it a Slack person is a tenant of one, and a workspace restriction refuses everyone.

## What people see {#what-people-see}

<figure class="shot"><a href="assets/tour/auth-developer-sign-in.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/auth-developer-sign-in.webp" width="1600" height="950" loading="lazy" alt="The developer sign-in page: email, full name, groups, and checkboxes for the roles admin and team-lead and the scopes permissions:admin and reports:export."></a><figcaption>The developer sign-in lists the roles and scopes this app declares, so you can sign in as a team lead or as anyone else on the team without a real identity provider.</figcaption></figure>

- **Sign-in page:** served by the launcher, for the chat and the console alike. The developer page takes an email, a name, groups, and the roles and scopes to sign in with.
- **Console:** the <i>Users</i> page lists one account per person. An operator assigns project roles there, and disables or removes an account.
- **In the agent:** nothing to draw. Every turn receives the person as `user_context`: `user_id`, `email`, `groups` and `roles`.

## Options {#options}

| Option | Default | What it does |
| --- | --- | --- |
| `providers` | `None` | The providers this app admits, in order. `None` uses the installed provider packages the environment configures and accepts any identity the launcher verified. |
| `console_role` | `None` | A function from the user to a console role, asked at sign-in. It sets the role only while the launcher has recorded none for the account: `None` is no opinion, `""` is a decision for no role. |
| `on_login` | `None` | An async callback run once the session exists, with the user, the session id and the provider's tokens. Raising refuses the sign-in and removes the session. |
| `user_model` | `User` | Your `User` subclass, restored from sessions. Extra fields need defaults. |
| `account_id` | `None` | A function naming the id your own code uses for a person, when that is not the auth store's. |
| `credential_status` | `None` | An async callback that answers `GET /api/auth/credentials/{provider}/status`: whether a credential your app kept for that provider still works. Without it the route answers 404. |
| `contribute_identity` | `True` | `False` leaves resolving the caller to an identity extension of your own. The login hook and the user directory stay. |
| `authorization_server` | `False` | Serves the project as an OAuth 2.1 authorization server, so an MCP client can act as a signed-in person. |
| `auth_config`, `password_auth` | `None` | The older way to state one OAuth2 issuer and the password form. Cannot be combined with `providers`. |

`DeveloperSignInProvider()` takes `user_factory` and `tenant_from` to change the user it builds and the tenant it picks. By default everyone at one address domain shares a tenant, so two developer users can test sharing.

Besides the provider variables above, `AUTH_ROLES=reviewer,analyst` declares project roles next to `admin`, which always exists. How long a sign-in lasts is the launcher's `session_ttl_hours` under `[server.console_auth]`: 24 hours by default.

## How it works {#how-it-works}

- **Who signs people in.** The launcher. It keeps the browser session and forwards each request to the app with a signed assertion of who is asking. The app serves no login, callback or logout route of its own.
- **The login hook.** After it has verified a sign-in, the launcher calls `POST /api/launcher/auth/login`. The named provider builds the user, the account is found or created, a session is written, then `console_role` and `on_login` run. If either fails the session is taken back. An unverified address is refused with 403, and so is a provider the app did not list.
- **Storage.** Accounts, their addresses, linked identities and sessions live in the app's own database under `auth/*`. These tables are not keyed by tenant, because a person is identified before their tenant is known: the tenant is stamped on the account when it is created. Expired sessions are swept every hour.
- **Routes.** The user directory under `/api/auth/admin` answers the launcher only and is what the console's <i>Users</i> page reads. It adds two console permissions, `admin:auth:users:read` and `admin:auth:users:manage`.
- **Erasure.** Erasing a tenant removes its accounts with their addresses, linked identities, sessions and password credentials. Deleting a conversation removes nothing here.
- **No feature flag.** Auth decides identity, so `app.configure` refuses to put it behind a feature flag. `RAGBITS_AUTH_DISABLED=1` replaces sign-in with one synthetic developer account for local work, and the server refuses to start with it on a non-local `http://` address.

## Related {#related}

- [Sign-in providers](sign-in.html): password sign-in, Microsoft 365, a generic OpenID Connect issuer and identity linking.
- [Operator access](operate-access.html): console roles, the remote CLI and locking an operator out.
- [permissions](ext-permissions.html): what a signed-in person may reach, by role and by scope.
- [connections](ext-connections.html): a person's credentials for other services, which sign-in does not hand over.
- [shares](ext-shares.html): hand a conversation to a colleague, found through the user directory.
- [Setting up an agent](agents.html): reading `user_context` in the agent function.
- Source: [`extensions/rb2-auth`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-auth), used in [`examples/extension_tour`](https://github.com/deepsense-ai/ragbits/tree/main/examples/extension_tour).

<div class="next" data-ext-next></div>
