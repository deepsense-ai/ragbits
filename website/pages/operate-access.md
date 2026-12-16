---
title: Operator access
eyebrow: Operate
lede: Decide who may open the console and run the CLI against your deployment, what each of them may do there, and how to shut one of them out in a hurry.
---

## The first owner

The launcher keeps its own accounts for the people who operate a deployment. A fresh deployment has none, so it does not ship a default password. While no account exists, every start of the launcher logs a one-time setup link:

```text
Create the application owner (expires in 30 minutes): http://localhost:8000/ragbits/setup?token=…
```

1. Open the link in a browser. It takes you to the console at `/admin/`.
2. Enter an email address and a password of at least 12 characters, or sign in with a provider you have configured. A provider must report the address as verified.
3. You are signed in as the owner, an account with the `admin` role.

A link works once and for 30 minutes. Restarting the launcher issues a new one and cancels the old one. Once an owner exists the link is never offered again, even if every account is later deleted.

## Roles and permissions

A **permission** names one thing a person may do in the console, written `admin:<area>:<action>`: `admin:logs:read`, `admin:projects:operate`, `admin:workflows:run`. The set is fixed by the launcher and the extensions you installed, because each permission guards a real route. A **role** is a named set of permissions that you build. Each account holds one role.

Three roles are created on a new deployment. They are ordinary roles afterwards: edit them, or delete one that nobody holds.

| Role | Grants |
| --- | --- |
| `viewer` | Read access: `admin:projects:read`, `admin:logs:read`, `admin:reports:read`, `admin:analytics:read`, `admin:auth:users:read`, `admin:permissions:read`, `admin:annotations:read`, `admin:features:read`, `admin:config:read`, `admin:channels:read`. |
| `manager` | Everything in `viewer`, plus `admin:projects:operate`, `admin:auth:users:manage`, `admin:permissions:manage`, `admin:analytics:layouts:write`, `admin:annotations:manage`, `admin:features:manage`, `admin:config:manage`, `admin:channels:manage`, `admin:reports:triage`. |
| `admin` | `admin:*`: every permission, including ones an extension adds later. |

On **Configuration → Plugins**, `admin:features:read` allows an operator to view the project’s [extension panels](extension-reference.html#console). A panel can contain inline scripts and is isolated from the console in a sandboxed frame. Viewing a panel does not grant permission to change feature flags. That requires `admin:features:manage`.

Manage roles and people on the console's **Access** pages: <i>Users</i>, <i>Service accounts</i> and <i>Roles &amp; permissions</i>. The role editor lists every permission the deployment enforces, with a sentence on what each opens.

- **Wildcards.** A permission ending in `:*` covers everything below it: `admin:analytics:*` is every analytics action, `admin:*` is everything. A wildcard is only accepted at the end.
- **Exceptions for one person.** On top of a role, an account can carry **overrides**: one permission allowed or denied, with an optional expiry time and a note. A deny always wins over an allow.
- **Changes apply on the next request.** Roles, overrides and the disabled switch are read on every request, so nobody has to sign out for a change to land. An expired override stops counting the moment it passes.
- **Someone must stay in charge.** The launcher refuses any change that would leave no enabled account holding both `admin:console:users:manage` and `admin:console:roles:manage`.
- **Conversation content is separate.** `admin:conversations:read` opens what people said to the agent. Of the built-in roles only `admin` holds it. Setting `withhold_conversations = true` under `[project]` takes it away from everyone.
- **Extensions add their own.** An extension declares permissions under `admin:<extension id>:`; see the [extension reference](extension-reference.html) and each [extension's page](extensions.html) for the ones it uses.

## Signing in to the console

The console is at `/admin/` on the launcher's address. Out of the box it offers a password form for the launcher's own accounts. Failed attempts are throttled, and an administrator can disable an account without deleting it.

To offer single sign-on, declare providers under `[[server.console_auth.providers]]` in `ragbits.toml`. Each one becomes a button on the sign-in screen. [Sign-in providers](sign-in.html) and the [auth extension](ext-auth.html) describe the provider settings; the same sign-in serves your application's users and the console.

```toml title="ragbits.toml"
[server.console_auth]
session_ttl_hours = 12          # default 24, at most 2160 (90 days)
```

Signing in does not by itself grant console access. What a person may do is the role on their account, and an account with no role holds no permission.

### A launcher reachable from other machines

A launcher bound to anything but loopback refuses to start without `server.public_url` and a `[server.admin_auth]` table. That table names an **authenticating edge**: a proxy in front of the launcher, such as an ingress with oauth2-proxy, that performs the login and passes the identity on in request headers.

```toml title="ragbits.toml"
[server]
bind = "0.0.0.0"
public_url = "https://helpdesk.example.com"

[server.admin_auth]
plugin = "proxy_headers"
trusted_proxies = ["10.8.0.0/16"]   # required: the only peers whose headers are believed
user_header = "x-auth-request-email"
name_header = "x-auth-request-user"
roles_header = "x-ragbits-roles"
admin_role = "admin"
```

The four header and role settings show their defaults. The launcher accepts a request this way only when it comes from a trusted proxy and `roles_header` lists `admin_role`. A person admitted by the edge holds every permission and has no account to narrow, so who gets the admin role is decided at your identity provider. The launcher's own accounts keep working beside it.

<div class="note warn"><span class="glyph">!</span><p>Every host inside <code>trusted_proxies</code> can claim to be any administrator. List only the network your proxy's traffic comes from, and make the proxy overwrite these headers on every request.</p></div>

## The CLI on the launcher's machine

A connection from the same machine is not a credential. Commands that talk to a running launcher present a console session, which you get once with:

```bash
ragbits login --local                    # prompts for the subject and the password
ragbits login --local --subject ada@acme.com
ragbits logout --local                   # ends the session at the launcher and forgets it
```

The subject is the account's sign-in name, normally its email address. For scripts, set `RAGBITS_CONSOLE_PASSWORD` instead of answering the prompt; the password is never a command-line argument. The session has the account's permissions, so `ragbits start` needs `admin:projects:operate` as the console's button does. The session is stored in `credentials.toml`, described below.

## The CLI against a remote launcher

A **remote** is a launcher somewhere else, named in the configuration file on your own machine. The address must be `https://` unless the entry sets `insecure = true`, because a token travels to it.

```toml title="ragbits.toml"
default_remote = "prod"            # a top-level key: keep it above the first table

[remotes.prod]
url = "https://helpdesk.example.com"

[remotes.lab]
url = "http://10.0.0.12:8000"
insecure = true
```

```bash
ragbits status --remote prod         # a named remote, or a URL
ragbits status --remote              # bare: $RAGBITS_REMOTE, then default_remote
RAGBITS_REMOTE=prod ragbits status     # every command goes to prod
```

A command without `--remote` stays local even when `default_remote` is set. Only `RAGBITS_REMOTE` redirects a bare command.

### Sign in with a device code

The remote launcher does not check your credential itself. You sign in at its authenticating edge, and the edge vouches for you on every call. The deployment publishes what the CLI needs under `[server.admin_auth.cli]`:

```toml title="ragbits.toml"
# on the remote launcher
[server.admin_auth.cli]
issuer = "https://acme.eu.auth0.com/"     # must be https
client_id = "ragbits-cli"                   # a public client allowed the device-code grant
audience = "https://helpdesk.example.com" # optional: what the edge checks
scopes = "openid profile email offline_access"   # the default
```

1. Run `ragbits login prod`. The CLI reads those settings from the open route `/ragbits/cli-auth` and prints a URL and a code.
2. Open the URL, enter the code and sign in with your identity provider.
3. The CLI checks the new token against the launcher's `/api/me`, then stores it and prints who you are signed in as.

Tokens are kept per remote in `credentials.toml` in the deployment home (the project's `.ragbits/` directory, or `RAGBITS_HOME`), readable by its owner only, and never in `ragbits.toml`. When a call is answered 401 the CLI refreshes the token once, then asks you to log in again. `ragbits logout prod` forgets the session.

The edge has to accept bearer tokens from this issuer, pass the same identity headers it passes for a browser, and leave `/ragbits/cli-auth` open. A launcher without the `cli` table answers 404 there and `ragbits login` says so.

### What works remotely

| Command | Calls | Permission |
| --- | --- | --- |
| `ragbits status --remote` | `GET /api/agents` | `admin:projects:read` |
| `ragbits start --remote`<br>`ragbits stop --remote` | `POST /api/agents/{name}/start`<br>`POST /api/agents/{name}/stop` | `admin:projects:operate` |
| `ragbits logs --remote` | `GET /api/agents/{name}/logs` | `admin:logs:read` |

- None of them takes a project name. A launcher serves one project, and `start`, `stop` and `logs` first look it up with the `status` call, so they need `admin:projects:read` too.
- `logs` prints the last 200 lines; `--tail` changes that, and `--follow` re-reads the tail every 2 seconds.
- `stop` is refused when the remote launcher runs its project on a remote execution provider. See [Revisions and rollouts](operate-rollouts.html).
- A remote session is admitted by the edge and so holds every permission. The column decides what a local session may do.
- Nothing edits a remote launcher's configuration from the CLI. The [CLI reference](cli.html) lists every command.

## Service accounts and keys

A **service account** is an account of your application that is not a person, used by a program that calls it. The console lists them under **Access → Service accounts**. An operator mints a key for one on the **Channels** page of a channel that takes keys, which today is the [MCP channel](channel-mcp.html).

- Minting needs `admin:channels:manage` and `admin:auth:users:manage`, because a key acts with everything its service account holds. Revoking needs `admin:channels:manage`.
- The secret starts with `ragbits_sk_` and is shown once. Afterwards the console shows only its prefix.

The launcher itself issues no API keys for operators. Scripts use `ragbits login --local`, or a token from your identity provider through the edge.

## Break glass

Two commands are run from a shell on the launcher's own machine. In a cluster that means `kubectl exec` into the launcher's pod.

### Change someone's role: `ragbits users`

`ragbits users` is an interactive picker: search the accounts, choose one, choose its new role and confirm. It needs a real terminal.

- With the launcher running it uses your `ragbits login --local` session, and the usual permissions apply.
- With the launcher stopped it edits the launcher's store directly and prints where that is. This is the way back in when nobody can sign in as an administrator.
- Overrides and the disabled switch are left as they are, and a change that would leave nobody in charge is refused.

### Shut someone out: `ragbits revoke`

```bash
ragbits revoke ada@acme.com          # deny this subject now
ragbits revoke --list                # who is denied
ragbits revoke --undo ada@acme.com   # let them back in
```

The subject is the name the person is signed in under: what `ragbits login` printed and what `/api/me` reports, usually an email address. Use it for a stolen laptop or `credentials.toml`, or a colleague who has left.

- Revoking denies the person, not one session. Every console and CLI session they hold, on every device, is refused from its next request, whether it came from a password, a provider or the edge. They get a 403 that names the undo command.
- The list survives restarts. If it cannot be read, administration answers 503 instead of letting everyone in.
- With no launcher running, the command writes the store directly and tells you so. That affects only launchers that read this store.
- Remove the person at your identity provider as well. Revoking buys you the time to do it.

**Why it only works locally.** The launcher accepts a change to the list only over a loopback connection that does not come from a browser, and asks for no sign-in there. A remote administrator cannot reach it, however well authenticated, because a remote administrator is exactly who might hold the stolen credential: they could restore themselves or shut out everyone else.

<div class="next">
  <a href="operate-backup.html"><small>Previous</small>Backup and recovery</a>
  <a class="fwd" href="sign-in.html"><small>Next</small>Sign-in providers →</a>
</div>
