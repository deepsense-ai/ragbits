---
title: Sign-in providers
eyebrow: Operate
lede: Choose how people sign in to the chat and the console: the built-in password form, Microsoft 365, or any OpenID Connect issuer. Then let one person use several of them for the same account.
---

## Who signs people in

The launcher, the process that runs your app and serves the console, owns browser sign-in. A person signs in once for the chat and the console alike. The launcher keeps the session and forwards each request to the app with a signed statement of who is asking. The app serves no login, callback or logout route of its own.

That splits the configuration in two:

| Where | What it decides |
| --- | --- |
| `ragbits.toml`, under `[server.console_auth]` | Which providers the sign-in screen offers, each provider's client and issuer, which address domains are let in, and how long a session lasts. The launcher runs the redirect and verifies the result. |
| The app's `auth(...)`, in `app.configure([...])` | Which of those providers the app admits, the tenant each person lands in, the roles a sign-in derives, and the console role a new account starts with. It needs no client id, secret or redirect URI. |

After it has verified a sign-in, the launcher asks the app whether it admits that person. An app that lists no providers accepts whoever the launcher verified. A stated `providers` list is closed: a sign-in through a provider that is not on it is refused. The [auth extension](ext-auth.html) page covers `auth(...)` itself, and Google, GitHub and Slack.

The first time a verified person signs in through a provider, the launcher creates an account for them with no console role. They can use the chat; the console opens nothing for them until an operator assigns a role. See [Operator access](operate-access.html).

<div class="note warn"><span class="glyph">!</span><p>An issuer that lets anyone register lets anyone sign in. Restrict it with <code>allowed_domains</code> under <code>[server.console_auth]</code>, which admits only addresses in the listed domains whatever the provider, or with the app's own provider list.</p></div>

### The console role a sign-in sets

`auth(console_role=...)` takes a function from the signed-in user to a console role. The launcher applies its answer only while nobody has decided that account's role. The first answer is recorded and later ones are ignored, so a role an operator sets in the console survives every sign-in. `None` is no opinion yet; `""` is a decision for no role. On a deployment with no account at all, an answer naming a role that can administer users and roles creates the first owner, in place of the setup link. A role name the console does not have refuses the sign-in.

## Password sign-in {#password}

The password form is on by default and needs no provider entry. Its accounts are the launcher's own.

- **The first owner.** While no account exists, `ragbits up` logs a setup link that expires in 30 minutes. Opening it lets you create the owner with an email address and a password, or by signing in with a provider you configured. [Operator access](operate-access.html) walks through it.
- **Everyone else.** An operator adds people and resets passwords on the console's **Access → Users** page. A person whose password an operator reset must change it at their next sign-in. A password is at least 12 characters.
- **Session length.** `session_ttl_hours` under `[server.console_auth]` applies to every sign-in, password or provider: 24 hours by default, at most 90 days.

<div class="note warn"><span class="glyph">!</span><p>An app that declares a login hook, which is any of <code>providers</code>, <code>console_role</code> or <code>on_login</code> on <code>auth(...)</code>, admits verified addresses only. A password proves no address, so that app refuses password sign-ins. Give such a deployment an identity provider.</p></div>

## A generic OpenID Connect issuer {#openid-connect}

Any issuer that publishes an OpenID Connect discovery document can be a provider: a Keycloak realm or a Cognito user pool, for example. Declare it for the launcher:

```toml title="ragbits.toml"
[server.console_auth]
allowed_domains = ["acme.example"]      # optional

[[server.console_auth.providers]]
name = "company"
display_name = "Acme SSO"
issuer = "https://identity.acme.example"
client_id = "${OIDC_CLIENT_ID}"
client_secret = "${OIDC_CLIENT_SECRET}"
```

Register one redirect URI at the issuer: `/api/auth/callback/company` on the launcher's public address (`server.public_url`). `issuer`, `client_id` and `client_secret` accept `${NAME}`, read from the launcher's environment or the project's env file. With the variable unset, the provider is shown as not configured.

| Key | Default | Meaning |
| --- | --- | --- |
| `name` | required | One path-safe word. It is the `{provider}` in the callback URL and the name the app's provider must carry. |
| `display_name` | the name | What the button says. |
| `issuer` | required | The issuer URL. Its discovery document names every other endpoint. |
| `client_id`, `client_secret` |  | The client registered at the issuer. Omit the secret for a public client; PKCE is then the whole proof. |
| `scopes` | `openid email profile` | The scopes requested. |
| `audience` | the client id | What the issuer's ID tokens name as `aud`, for an issuer that mints for a named resource. |
| `clock_skew_secs` | 60 | Tolerance on the token's time claims. |
| `jwks_cache_secs`, `jwks_min_refetch_secs` | 3600, 60 | How long the issuer's signing keys are cached, and the least time between refetches. |
| `subject_claim` | `sub` | The claim that names the person, for an issuer whose `sub` is not stable. A token without the named claim is refused. |
| `verified_email_domains` | none | Domains whose addresses count as verified when the token does not say so itself. |
| `forward_claims` | none | Verified claims passed on to the app's provider, beside the subject, the address and the issuer. Only the claims named here are forwarded. |

### What the launcher verifies

- **Issuer.** The discovery document must name the issuer you configured, every discovered endpoint must be HTTPS (plain HTTP is accepted on loopback only), and the token's `iss` must match.
- **Signature.** The ID token is checked against the keys the issuer publishes. Only asymmetric algorithms are accepted. Identity is never read from the userinfo endpoint.
- **Audience and expiry.** `aud` must be the client id or the configured `audience`; `exp`, `nbf` and `iat` are checked with the clock tolerance.
- **State.** A single-use value, good for ten minutes, mirrored in a cookie so the callback must come from the browser that started the sign-in.
- **Nonce and PKCE.** The nonce the launcher minted must come back inside the token, and every code exchange carries a PKCE verifier.
- **Address.** The token must carry an `email` that is shaped like an address and counts as verified. A sign-in without one is refused.

On the app side, a generic issuer needs nothing when `auth(...)` lists no providers: the person is accepted as verified. To give everyone the issuer signs in a tenant of their own, also set `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` and `OIDC_NAME` in the app's environment, with `OIDC_NAME` equal to the launcher entry's `name` (it defaults to `oidc`).

## Microsoft 365 (Entra ID) {#microsoft-365}

Microsoft 365 sign-in is Microsoft Entra ID, an OpenID Connect issuer with two differences the settings below account for: its `sub` differs per app registration, and it never states that an address is verified.

<ol>
<li><b>Register the application in Entra.</b> In the tenant's app registrations, create a web application whose redirect URI is <code>https://helpdesk.acme.example/api/auth/callback/microsoft</code>, with your launcher's address. Under <em>Token configuration</em>, add the optional <code>email</code> claim to the ID token; without it every sign-in is refused. Add the optional <code>acct</code> claim too if the tenant has guest accounts.</li>
<li><b>Define app roles</b> if you want to map access, for example <code>Analysts</code>, and assign groups to them under the enterprise application. The ID token then carries them as <code>roles</code>.</li>
<li><b>Declare the provider for the launcher.</b> The issuer must name one tenant by its directory id. <code>common</code>, <code>organizations</code> and <code>consumers</code> name no single issuer and do not work.
<pre data-lang="toml" data-file="ragbits.toml"><code>[[server.console_auth.providers]]
name = "microsoft"
display_name = "Microsoft"
issuer = "https://login.microsoftonline.com/00000000-0000-0000-0000-000000000000/v2.0"
client_id = "${ENTRA_CLIENT_ID}"
client_secret = "${ENTRA_CLIENT_SECRET}"
subject_claim = "oid"                         # the person's stable object id
verified_email_domains = ["acme.example"]     # domains this tenant controls
forward_claims = ["tid", "oid", "roles", "acct"]</code></pre></li>
<li><b>Admit the tenant in the app.</b>
<pre data-lang="python" data-file="extensions/auth.py"><code>from rb2.auth import GroupRoleMapping, auth, entra_id_provider

extension = auth(
    providers=[
        entra_id_provider(
            tenant_id="00000000-0000-0000-0000-000000000000",
            verified_domains=["acme.example"],
            group_roles=GroupRoleMapping({"Analysts": ["analyst"]}),
        )
    ]
)</code></pre></li>
</ol>

- `subject_claim = "oid"` can be added to a provider people already use. At each person's next sign-in their identity moves from the old `sub` to the `oid` the same token names, and the account and its data stay.
- `verified_email_domains` is what lets a sign-in through: the launcher refuses an address nobody vouched for. A guest account, marked `acct = 1`, is never counted as verified, because its address belongs to another organisation.

### entra\_id\_provider

| Argument | Default | Meaning |
| --- | --- | --- |
| `tenant_id` | required | The directory (tenant) id, a GUID. A token from any other tenant is refused. |
| `name`, `display_name` | `"microsoft"`, `"Microsoft"` | `name` must equal the launcher entry's. |
| `group_claim` | `"roles"` | Which claim is mapped: app roles, or `"groups"` for group object ids. |
| `group_roles` | `None` | A `GroupRoleMapping`. Without one, a sign-in derives no roles. |
| `verified_domains` | `()` | The domains the tenant controls. Pass the same list as the launcher's `verified_email_domains`. |
| `tenant_from` | one tenant named after the provider | A function from the user to the tenant a new account is stamped with. |
| `user_factory` | the Entra factory | Builds the user from the verified claims. Replacing it also replaces the tenant check and the group rule. |
| `session_expiry_hours` | 24 | How long the app's session record lasts. |

### Map directory groups to roles {#groups-to-roles}

`GroupRoleMapping({"Analysts": ["analyst"]})` says which app role or group grants which project role. A group with no entry grants nothing. Every role it names must be declared in `AUTH_ROLES`, or `auth(...)` refuses to build. Mapped roles sit beside the roles an operator assigned and never replace them.

| Case | What happens |
| --- | --- |
| Each sign-in | The mapped roles are recomputed from that token and replace the ones the previous sign-in derived. |
| An assignment removed in Entra | Stops granting at the person's next sign-in, or when `max_age` passes since the last one, whichever comes first. `max_age` is a `timedelta`, 24 hours by default. Disable the account to stop it at once. |
| The token cannot state the groups | With `on_unknown="clear"` (the default) the person signs in with no mapped roles. With `on_unknown="refuse"` the sign-in is refused. Previous roles are never kept. |
| An operator sets the person's access in the console | That record, kept by the [permissions](ext-permissions.html) extension, replaces every role, mapped or not, and no sign-in overwrites it. |

App roles are the better claim to map. Entra replaces the `groups` claim with a pointer once someone belongs to too many groups, which counts as "cannot state the groups". To map groups anyway, pass `group_claim="groups"`, key the mapping by group object id, and forward `groups` and `_claim_names` from the launcher.

## How a person's tenant is derived {#tenants}

A tenant is the boundary data is kept within. The provider a person first signs in through decides theirs, and it is stamped on the account when the account is created. A request's tenant always comes from the authenticated account, never from the request itself.

| Signed in through | Tenant |
| --- | --- |
| No provider listed in the app | The app's default tenant: `RAGBITS_TENANT_ID`, or `demo-tenant` when unset. |
| Microsoft 365, or a generic issuer configured with `OIDC_*` | One tenant for everyone the issuer signs in, named after the provider. |
| Google | The verified Workspace domain. A personal account is a tenant of one. |
| GitHub | `github:<org>` when the launcher's entry names an `organization`, else a tenant of one. |
| Slack | `slack:<team id>`. |
| Developer sign-in | The address's domain. |

Pass `tenant_from=` to a provider to decide otherwise.

## One account, several providers {#identity-linking}

An account is reached by its linked identity, the pair of provider and subject. An address never joins two identities. When someone who already has an account signs in through a second provider under the same address, the sign-in is refused and nothing changes. Linking is a deliberate act, by the person or by an operator.

### The person links it

1. Signed in the way they already can, the person opens *Sign-in methods* from the account row in the chat. The entry appears when the deployment offers more than one way to sign in and at least one is an identity provider.
2. On the *Your sign-in methods* page they choose *Link* for a provider and verify themselves there.
3. They return to the same account, which now accepts both.

The launcher refuses the link when the session that started it changed or ended, when the address is not verified, or when the identity already belongs to another account. An identity is never moved. The developer sign-in cannot be linked.

### An operator links it

On **Access → Users**, expand the person's row. Two panels manage the two halves of the account:

| Panel | Controls | Permission to edit |
| --- | --- | --- |
| *Console sign-in identities* | *Link identity* by exact provider name and subject. *Unlink* ends every launcher session for the account, and is refused when it would remove the last way to sign in. | `admin:console:users:manage` |
| *Project sign-in identities* | *Link identity* by provider and subject. *Grant one-time link* names a provider and a verified address: the next verified sign-in through that provider with that address joins the account, once, before the grant expires. *Withdraw grant* cancels it. *Unlink* ends the sessions that identity opened. | `admin:auth:users:manage` |

Link by subject when you know the person's id at the provider, such as an Entra object id. Use the grant when you know only their address. An account an operator created before anyone signed in to it is claimed by the first verified sign-in with its address, with no link needed.

## What the developer sign-in changes {#developer-sign-in}

The developer sign-in, set up on the [auth extension](ext-auth.html) page, signs you in as a person you describe. It also writes to the account it resolves to:

- The roles you pick replace the account's project roles, and the scopes you pick replace its direct grants.
- A scope the project does not know refuses the sign-in. So do picked scopes on a project with no extension that records grants per user.
- The person has no tokens from a real provider, so tools that act with their Google or Slack credential do not work.

## API access without a browser {#api-access}

A program does not sign in. It sends a bearer credential that the auth extension resolves to an account on every request. A **service-account key** (`ragbits_sk_…`) is minted by an operator for a service account, an account that is not a person; it has no expiry and is revoked by deleting it. An **OAuth access token** is issued to a client a signed-in person approved, when the app is configured with `auth(authorization_server=True)`; it lasts an hour and is renewed with a refresh token. Either way, the account's current roles and scopes decide what the caller reaches, and disabling the account stops it. [MCP channel](channel-mcp.html) shows both in use, and [Operator access](operate-access.html) covers signing the `ragbits` CLI in to a remote launcher.

<div class="next">
  <a href="operate-access.html"><small>Previous</small>Operator access</a>
  <a class="fwd" href="retention.html"><small>Next</small>Retention and erasure →</a>
</div>
