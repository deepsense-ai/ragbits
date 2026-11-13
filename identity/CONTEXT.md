# Identity

Who a request is for and what it may reach: principals and identity providers, the tenant and
owner boundaries, shares, embed tokens — and the launcher side, where an administrator is a
subject the edge asserts. One context for both halves so the identity seam has a single home.
Home of `extensions/rb2-auth`; also speaks for `rb2.core.identity`, `rb2.core.principal`,
`rb2.serve.identity`, `rb2.serve.shares` and the launcher's `admin_auth`, `identity` and
`revocation` modules.

## Language

### Who is asking

**Principal**:
Who one request is *for*, resolved fresh on every request: a user id, the tenant it reads and
writes under, an email and whether it was verified, its groups, and its *kind* — a person's account
or a service account assigned to a location (ADR 0197). Never who *spoke* a turn when that is someone else: that is the turn's
speaker.
_Avoid_: user (bare), caller, identity (bare), `tenant_key` / `tenant_id` (code names)

**Identity provider**:
One mechanism for recognising a caller — an embed bearer token or a session cookie — tried in an
order the contributing extension states as a security property.
_Avoid_: provider (bare), auth backend, IdP (that is the upstream sign-in service), sign-in
provider (that is where the credential came from)

**Identity outcome**:
What an identity provider answers, one of three: **Resolved** (mine, and it checks out),
**Absent** (no credential of my kind — try the next), **Rejected** (mine, and it failed — stop).
_Avoid_: `Principal | None`, auth result

**Anonymous principal**:
The synthetic caller a deployment with authentication switched off hands out — one dev user,
one shared tenant — marked `anonymous` so ownership checks relax and sharing refuses it.
_Avoid_: dev principal, no-auth escape hatch, `RAGBITS_AUTH_DISABLED`, guest

**User directory**:
The durable who's-who the server reads to *name* people — which user owns an address, what a
user id is called — never to admit a caller.
_Avoid_: user store, accounts, auth database

**Sign-in flow**:
A way for a person to *obtain* a session — the Google OAuth2 exchange, or local username and
password — as opposed to an identity provider, which only recognises a credential already
presented. Both flows end at one session row; only `Session.provider` records which decided it.
_Avoid_: login method, auth type (the wire name in `/api/config`), identity provider

**Account**:
One row that roles, conversations and grants hang off, of one of two kinds (ADR 0197): a *person* —
what a sign-in resolves to, whichever provider proved it, and what every account once was — or a
*service account*. On the agent plane it is keyed by an allocated opaque id (`acct_<hex>`); on the
launcher plane by the subject an operator chose (ADR 0071). Never keyed by anything the identity
provider can change. "Account" in prose with no kind named still means a person's.
_Avoid_: user record (bare), per-provider user, `google_<sub>` and the bare address (both retired
key shapes)

**Service account**:
A named account that is not a person (ADR 0220): no address, nobody's sign-in, and no credential but
the keys an operator mints for it (ADR 0266); roles,
direct grants and denies like anyone's; connections, memory and conversations of its own. Its name is
unique in its tenant. Every *location* assigned to it executes as it and shares what it holds. Kept by
the identity contributor (`ServiceAccounts`) as a `kind: "service_account"` account.
_Avoid_: bot user, shared identity (bare), channel principal, place. Not the Google key
a project's code may also call a service account.

**Service account key**:
The one HTTP credential a service account has (ADR 0266): minted by an operator from the console for a
named account through the channel that accepts it, shown once, stored as a digest, presented as
`Bearer ragbits_sk_…`, and accepted only under the *resource* it was minted for. Resolves the account as
it is now; revoked by deleting it, stopped by disabling the account.
_Avoid_: API key (bare), token (bare), service account password, embed token

**Authorization server**:
The project issuing OAuth tokens to clients a person connects (`auth(authorization_server=True)`,
ADR 0267): dynamic registration, a consent page behind the launcher's sign-in, PKCE, opaque tokens. It
proves nobody itself — the launcher's sign-in does — and is off unless the application asks.
_Avoid_: identity provider (that proves who someone is), sign-in provider, OAuth provider (bare)

**OAuth client**:
An application a person connects to the project through the authorization server — Claude, an IDE —
registered by itself, public, with no secret. Registering grants it nothing; a person's consent does.
_Avoid_: connection (that is an outbound credential the agent holds), app (bare), integration

**Consent**:
A person's decision, on the authorization server's page, to let one OAuth client act as them on one
resource. Asked every time; a refresh token descends from one and a reused refresh token revokes it.
_Avoid_: grant (bare — that is a role or scope given to an account), authorization (bare)

**Resource** (OAuth):
The URL a token or a key is issued for — an MCP channel's endpoint — and the only path it is accepted
under (RFC 8707). A token for one channel opens no other route of the project.
_Avoid_: audience (the JWT word; these tokens are opaque), scope (that is what an account holds)

**Account origin**:
How a service account came to exist, recorded with it (ADR 0223): `automatic` when a policy created it,
`manual` when an operator did, `unknown` for one from before the record. `origin_source` names what
created it. Reusing an account never changes it, and nothing infers it from a name or an id. A person
has none.
_Avoid_: bot flag, auto account (bare), source (bare)

**Account inventory**:
The optional seam by which an identity contributor lists every account of a tenant with its stored
`kind` (`AccountInventory`, ADR 0223): what the console's lists and filters read. Not the *user
directory*, which names people for other features.
_Avoid_: user list, directory (bare)

**Account access**:
The project's one record of a person (`permissions/account_access`, ADR 0222): their assigned roles, a
disabled bit and an expiry, read uncached on every path. A row holds an account to it, whoever
contributed the identity; an account with none keeps what its contributor gave it. Written by the
console, and once by an application's provisioning, which never overwrites a row.
_Avoid_: role store, permissions row, user record

**Project account link**:
The launcher's record that a project's account id and a launcher subject are one person
(`admin/project_accounts`, ADR 0222), written at sign-in. Not an *account link*, which adds a linked
identity to an account.
_Avoid_: account mapping, identity link

**Location**:
A shared space in a channel's medium — a Slack channel, private channel or group DM — that an
administrator enabled and assigned to one *service account*, which is who its turns run as (ADR 0220).
Linked to that account under a `*-location` provider and the channel's workspace-qualified name for
it (`slack-location`, `<team>:<channel>`). Everyone in it talks to the agent *as the service account*;
nobody's own resources reach it. Has its own disabled switch; the account's stops all its locations.
_Avoid_: place, channel account, room (the ragbits channel is the extension; the location is a space
inside its medium)

**Create-only location assignment**:
The optional identity capability `LocationCreation.create_location_if_absent` (ADR 0207): assign a
location that has no assignment, under a creation key, and answer an existing one exactly as it is.
Apart from `ServiceAccounts`, whose `provision_location` is the administrator's moving write.
_Avoid_: idempotent provisioning, upsert

**Speaker**:
Who spoke a turn when that is not the principal it runs as — the person behind a location's message —
named as the channel names them (`provider`, `subject`, perhaps a display name) and recorded on the
turn, never consulted for access and never looked up as an account (ADR 0197). Distinct from a
turn's *author*, which is always an account (a write grantee).
_Avoid_: requester (the Slack channel's word for who may stop a turn), mentioner, sender (bare), user

**Address**:
An email an account is reachable by, recorded in `auth/addresses` / `admin/addresses` (ADR 0071).
An attribute of an account, never its key: an account may hold several, one of them primary, and an
address its holder has moved away from is *superseded* — still theirs, resolving to nobody. An
address never moves between accounts; handing one to a different person is a **release**. On the
agent plane an address never joins a second identity to the account that holds it (ADR 0237): a
first sign-in under an address in use is refused until someone links it.
_Avoid_: email as id, account key, alias

**Identity** (linked):
One way a person can prove they are an account: a provider's opaque subject, mapped to the
account in `auth/identities` / `admin/identities`, and pinned to the issuer it was first seen under
(ADR 0237). On the agent plane it is linked only by a deliberate act — when its first sign-in opens
a new account, claims an operator's pre-created account or spends a **link grant**, by an operator's
link, a session-bound self-service link (ADR 0235), or by an **account link** — and is authoritative ever after: it survives the address changing
at the issuer, and the new address is recorded against the same account (superseding only the
address *this* identity asserted) rather than opening a second one. Presented
by a sign-in, or by a channel that carries no sign-in of its own and names the subject that spoke;
resolved to a principal either way, by the same rules.
_Avoid_: login (bare), alias, federation

**Account link**:
The act by which a signed-in person adds a linked identity from another provider to their own
account — proving the other account is theirs without signing in through it, and making no
session. What a channel with no sign-in of its own relies on to know who is speaking; undone by
unlinking. The provider's own verified address must be one the account already holds (ADR 0186).
The Slack account link records `<team>:<user>`; the `rb2-auth-slack` issuer's sign-in records
Slack's bare user id, so the two are not yet the same identity. The Slack *connection* makes the
link and, in the same consent, stores a user token the agent's Slack tools use (ADR 0177): the link
is the identity half of it, and outlives the token if Slack revokes it.
_Avoid_: "sign in with X" as the name of what a link does (a sign-in makes a session; a link makes
none — and "Sign in with Slack" names the `rb2-auth-slack` issuer, not the link), connection
(bare — a link may be *offered* in the connections panel, and the Slack connection also carries a
token, but the link itself records an identity, not a credential), federation

**Link grant**:
An operator's one-time permission for the next verified sign-in through a named sign-in provider
asserting a named address to be linked to a named account (`auth/link_grants`, ADR 0237). Spent by
the sign-in it admits, expiring within 30 days unspent, and never able to move an identity already
linked elsewhere. The authorized replacement for joining by address.
_Avoid_: invite, pending link, merge

**Account link required**:
The refusal a first sign-in gets when its identity is not linked and its verified address is already
used by another account (`AccountLinkRequired`, ADR 0237) — nothing is written, and the person signs
in as before and links, or an operator links or grants it. The login hook answers it with `409`.
_Avoid_: duplicate account, merge conflict

**Sign-in provider**:
One named entry in the registry an application declares — the thing that owns a sign-in flow, its
tenant rule and its sign-out, and whose name scopes the identities it issues. Two claiming one name
is a boot error. Not an identity provider: that one recognises a credential a caller already holds,
this one is where the credential came from.
_Avoid_: provider (bare), identity provider, IdP (the upstream service, which a sign-in provider
fronts), auth method

**Issuer distribution**:
A `ragbits-auth-*` package that brings one named issuer — `rb2-auth-google`, `-slack`, `-github` —
and registers its environment factory under the `rb2.auth.providers` entry point — a *provider*
of the `auth` extension (ADR 0260; `rb2.auth.providers` is still read for one release); installed
and configured, it is offered. `rb2-auth` itself names none. Google and Slack are OIDC issuers the
launcher verifies an ID token from; GitHub mints none, so the launcher has a provider kind for it
(`kind = "github"`, ADR 0276) that reads identity from GitHub's API.
_Avoid_: auth plugin, provider package, connector

**Local account**:
An agent's end user whom this project itself holds a secret for, provisioned through the launcher
and never self-registered. Its login is an email **address** — an attribute of its account. A
redirect provider's identity joins it only by a deliberate link (ADR 0237), never by the address.
_Avoid_: password user, native account, registration, username (the login is an address)

**Credential**:
What a local account is checked against: an argon2id digest in `auth/credentials`, keyed by user id
and deliberately never on the profile row the user directory relays outward. It also carries
`must_change_password` — set by an administrator's reset, cleared by the user's own change.
_Avoid_: password (the secret itself, never stored), hash (bare), login record

**Login throttle**:
The fixed window that bounds failed local sign-ins, counted per username and per source address in
one instance's memory. Checked before any hashing, so it also bounds the work an unauthenticated
caller can demand. Per-instance by decision, not by oversight.
_Avoid_: rate limit (bare), lockout (nothing is locked), ban

**Sign-in start cap**:
The hourly cap on `/authorize/{provider}`, counted per source address because the caller has no
identity yet — and not counted at all when there is no address, like the login throttle. It bounds
the `oauth_states` rows a stranger can mint, and reads the peer address only — a forwarded header
would let one caller spend another's window (ADR 0058). Behind the launcher's proxy every request
shares one address, so the window is a deployment-wide ceiling there and is sized for it. It is an *hourly
cap* (core's word), not a second login throttle: nothing here is about guessing a password.
_Avoid_: authorize throttle, mint limit

**Embed token**:
A host-minted HMAC bearer, short-lived, carrying a user id and tenant and no email, by which a
host application vouches for its own users to an embedded widget.
_Avoid_: widget token, API key, session

**ID token**:
The upstream issuer's *signed* statement about who just signed in, verified against that issuer's
published keys before any part of it is believed (ADR 0072). The authoritative source of `sub`,
`email`, `email_verified` and any organisation claim a tenant rule reads. Distinct from an access
token, which is a bearer for someone else's API and which nothing here presents any more.
_Avoid_: JWT (the container, not the claim it carries), access token, userinfo (an endpoint, and
one no sign-in path reads)

**Published keys**:
The key set an issuer serves at its `jwks_uri`, held for a while and refetched when a token names a
key we do not hold. Public and asymmetric by definition, which is why only asymmetric algorithms
are ever accepted against them.
_Avoid_: certs, public key (there are several, and which one signed a token is the point), JWKS
(the wire spelling — fine in code, not in prose)

**Disabled user**:
An agent's end user whose `disabled` bit an administrator set; refused on every request, on
every identity provider. Not a revocation. The chat says "deactivated" to the person it happened
to — the one place the plainer word wins over the field name — and points them at a ragbits
operator (ADR 0208), because the reason is not a thing this system records. Reversible, which is what separates it from a
*removed account*.
_Avoid_: revoked user, banned, locked out, deleted user

**Removed account**:
An account an operator deleted from a project's directory: the row, its addresses, its identities,
its password and its live sessions go in one transaction, and the addresses are free again
([ADR 0147](../docs.old/adr/0147-an-account-can-be-deleted-from-a-projects-directory.md)). What the
account *did* stays, under an id that outlives it — erasing that is a different operation
(ADR 0063). Not an undo: signing in again opens a new account with a new id.
_Avoid_: disabled user (that one is reversible), erased user (that is the history), purge

### The boundary

**Tenant**:
The outer isolation boundary for everything stored — conversations, events, memory, blobs,
extension state: a verified Workspace domain, an OIDC issuer's membership, a personal account, or
whatever a host application says. Which rule applies belongs to the sign-in provider. Stamped once
at sign-in and never re-derived; `auth/*` is the one namespace outside it.
_Avoid_: organisation, workspace, account, `tenant_key` / `tenant_id` (code names)

**Upstream sign-out**:
Ending a session at the issuer that granted it, as opposed to deleting the session row here. Only
some issuers keep one; `/logout` hands back the URL and the browser navigates to it. Without it the
next sign-in is answered from the issuer's cookie with no prompt.
_Avoid_: global logout, single logout / SLO (a different protocol), RP-initiated logout (one
issuer's spelling of it)

**Owner**:
The account within a tenant a conversation belongs to — a person's or a service account's — stamped once from
the authorised principal on the first turn and never reassigned; only the owner administers —
renames, deletes, grants.
_Avoid_: creator, author (a turn's author may be a grantee), admin

**Role**:
An agent-local label *this project's administrator* assigns to a user, carried on its own as
`Principal.roles` / `UserContext.roles` and written by nothing but the project's own access
directory and the person's *account access*
([ADR 0073](../docs.old/adr/0073-a-role-is-administrator-assigned-and-separate-from-a-group.md),
[ADR 0222](../docs.old/adr/0222-a-person-is-one-account-and-the-console-is-the-authority-for-what-it-may-do.md)),
plus any *group-derived role* an operator's mapping declared
([ADR 0237](../docs.old/adr/0237-an-account-is-reached-by-its-linked-identity-and-linking-is-a-deliberate-act.md)).
Still agent vocabulary — ragbits ascribes no meaning to any particular role — but a name no identity
provider can put there on its own, which is what makes it safe to map to *scopes*. What a gate compares is the
scope, never the role name. Analytics' *role* (a fact row's `main` / `additional` / `seen_only`) is a
different word.
_Avoid_: platform role, admin role, group, scope (a role maps to scopes, it is not one)

**Scope**:
The name of a gate in an application's code — `reports:read`, `connections:google-drive`,
`skills:booking_change` — declared in a catalog, held through the roles and grants an administrator
gave somebody, and compared by every gate
([ADR 0103](../docs.old/adr/0103-a-scope-is-held-by-role-or-by-grant-and-a-deny-wins.md)). A connection
declared `restricted` and a skill whose `SKILL.md` says `metadata: {restricted: true}` each *derive*
theirs from their own id rather than being configured with one
([ADR 0143](../docs.old/adr/0143-a-connection-or-a-skill-gates-on-a-scope-it-derives.md)). Carried for a
turn as `UserContext.scopes`; asked of a request through `rb2.core.scopes.held_scopes`. Distinct
from an OAuth2 *scope* (the provider's, in a connection's grant) and from a *console permission*
(which decides who may open a console page).
_Avoid_: permission, role, capability, grant (a grant is one way a scope is held)

**Scope provenance**:
Why an account holds a scope, as the scope source itself explains it — `role <name>`, `direct
grant`, and whether a deny withholds it (`ScopeExplanation`, ADR 0209). Optional: a source that
does not explain leaves it unknown, and what is held stays `scopes_for`'s answer. For reading only.
_Avoid_: permission source (bare), inherited scope

**Group**:
What the *identity provider* said about a user — an OIDC `groups` claim, a Google Groups lookup —
carried as `Principal.groups` / `UserContext.groups`, which also still contains the user's roles.
Whoever administers the IdP chooses these names, so a group is context and never, on its own,
grounds for a decision: an authorization check reads the *scope* a *role* mapped to.
_Avoid_: team, audience, role

**Group-derived role**:
A role a sign-in provider's operator-declared `GroupRoleMapping` derived from the groups (or app
roles) its token named (ADR 0237): kept apart from the assigned roles in `auth/users.group_roles`,
held as a union with them, replaced by the provider's next sign-in, lapsing after `max_age`, and
replaced like every role by an operator's *account access* record. Groups the provider could not
state are *unknown* — cleared or refused, never kept.
_Avoid_: synced role, IdP role, group (that is the IdP's word)

### Sharing

**Share**:
A within-tenant grant that widens who can reach one conversation without changing who owns it;
it carries a permission and is swept by erasure.
_Avoid_: invite (the act), link (one kind of share), collaboration

**Permission**:
What a share allows — `read` (view and download) or `write` (also continue the conversation).
Write means converse, never administer.
_Avoid_: role, access level, ownership

**Grantee**:
A user a conversation has been shared with, named by user id and resolved by email at invite
time.
_Avoid_: collaborator, member, recipient

**Org link**:
A conversation's one live, opaque link for everyone in the owner's tenant, carrying its own
permission; the link *is* the grant, so revoking it withdraws everyone at once.
_Avoid_: public link, share URL, invite link

**Pending share**:
A share addressed to an email with no account yet; claimed on the first verified sign-in with
that address, never consulted when deciding access, and expiring unclaimed.
_Avoid_: invitation, pending invite

### The launcher side

**Administrator**:
The launcher-wide principal the deployment's edge asserts: registers and deletes agents,
administers the launcher, and reads every agent's cross-tenant analytics, user directory, reports
and any conversation — unless the deployment withholds conversation content, which no principal
then reads (ADR 0231).
_Avoid_: operator (a person, not a principal), superuser, root

**Local administrator**:
What a direct loopback connection once bought: full administration by peer address. Withdrawn —
a connection is never a credential — and surviving only on the break-glass revocation routes,
where the question is host access rather than identity. The string `local-admin` grants nothing.
_Avoid_: `local-admin` (as a credential), localhost user, loopback bypass (it is gone)

**Console user**:
A person who can sign in to the launcher's console — subject (an address, save for the seeded
`admin`), display name, one console role, any console overrides, optionally an argon2id
credential — provisioned in the console or created through the single-use installation-owner setup link, and signable-in by password or by
any configured provider that verifies the address (retired record 0069; current contract: ADR 0233). With shared browser authentication (ADR 0144), the application and console use one launcher
session. Ordinary application accounts can be registered by verified OIDC login but receive no
console role. A person is one row in the console whichever planes they exist on, joined by a
*project account link* (ADR 0222).
The `Console` prefix is what keeps this apart from an agent's user: it is never bare. This names
the *person*; the row they are stored as is an **Account** on the console plane, which is the
word the storage records use.
_Avoid_: administrator (that is the edge-asserted principal), launcher user, admin user
(ambiguous with an agent's admin role), user (bare), account (bare)

**Console sign-in provider**:
An OIDC issuer the launcher itself signs an administrator in against — Cognito, Google, a
corporate issuer — configured by name, issuer URL and client id, with the rest discovered; or the
one *developer sign-in*, which has no issuer at all. Distinct from an *identity provider*, which
only recognises a credential already presented, and from the edge an `AdminAuthPlugin` believes.
_Avoid_: IdP (that is the upstream service), admin auth plugin, OAuth provider (bare)

**Console role**:
A named set of console permissions an operator builds in the console and assigns to console users
— a row in `admin/roles`, not a fixed tier. `viewer`, `manager` and `admin` are seeded with the
permissions the three retired tiers granted, and are ordinary rows afterwards. The one role ragbits
itself compares; an agent's *role* stays agent vocabulary, and the two never cross. An account may
hold none. `Account.role_source` records who decided it: an application's login hook may provision it
once, and after that the console decides (ADR 0222).
_Avoid_: role (bare, in launcher prose), permission (a role holds permissions, it is not one),
tier, launcher role, access level

**Console permission**:
One console action declared by the launcher or the extension that owns it, named hierarchically
such as `admin:analytics:read`. A terminal wildcard grants descendants and a matching deny wins.
A launcher runs one project, so a grant is never narrowed to projects (ADR 0240).
_Avoid_: permission (bare, across the two planes), share permission, capability, flat permission

**Console permission wildcard**:
A grant covering every descendant of a console permission branch, including future actions,
such as `admin:analytics:*` or `admin:*`.
_Avoid_: role hierarchy, inherited role, glob

**Console override**:
One console permission granted to, or taken from, a single console user on top of their role,
optionally carrying an expiry. What answers "for this week
only" without building a role for one person. Effective access is the role's permissions plus the
allows minus the denies, expired entries ignored — a deny wins wherever it sits.
_Avoid_: exception (the console's word for it on screen, not the code's), grant (that is a
project's pending row, ADR 0048), temporary role, elevation

**Subject**:
The edge-asserted identity string of an administrator — the launcher's only key for a person,
used by the revocation denylist and personal analytics layouts; not promised stable or unique.
_Avoid_: username, user id, account

**Revocation**:
Denying an administrator subject on one launcher immediately, without waiting for the sign-in
service — break-glass, loopback-only, undone with `ragbits revoke --undo`. Not a disabled user.
_Avoid_: ban, disable, lockout, logout

### Shared authentication

**Installation owner**:
The account created by consuming the fresh installation's one-time setup capability. It receives
the initial administrator role; setup cannot be reopened by deleting account rows.

**Application identity assertion**:
A short-lived, instance-bound launcher signature carrying an admitted application identity and
its application-session reference. Distinct from the launcher-only administration token; it
never carries console permissions or provider tokens.

**Developer sign-in**:
The console sign-in provider with `kind = "developer"`: no issuer, so the person is whoever the
launcher's sign-in page describes — address, name, groups, roles, scopes, attributes — and the
address counts as verified. Served only by a launcher bound to loopback, refused at boot otherwise,
and admitted only by an application that declares `DeveloperSignInProvider`
([ADR 0167](../docs.old/adr/0167-a-developer-sign-in-is-a-launcher-provider-served-on-loopback-only.md)).
For local development; still the one sign-in, ending at the same session as Google.
_Avoid_: dev login, fake auth, impersonation, the no-auth escape hatch (that is the *anonymous
principal*), test user

**Developer user**:
One person the developer sign-in page remembers, a row in the launcher's `auth/developer_users`
keyed by address: the description to sign in with again in one click. A shortcut, not an account —
the account is made by signing in, and forgetting the row leaves it and everything it did.
_Avoid_: dev account, fake user, persona
