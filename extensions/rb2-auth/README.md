# rb2-auth

The application's identity and login hook under launcher-owned browser authentication.
The launcher signs users in once for both the application and the admin console, resolves their
current console grants on every request, and forwards an instance-bound signed assertion.
The application does not host a separate browser login, callback, logout or embed-token endpoint.
See [ADR 0195](../../docs.old/adr/0195-console-permissions-are-hierarchical-and-browser-authentication-is-always-launcher-owned.md).

## Default authentication

Installing `rb2-auth` supplies `auth()`. It requires a launcher assertion and exposes the
launcher's user id, console role, permissions and denies on the application's `Principal`.
The agent receives them on `UserContext` too:

```python
if user.has_console_permission("admin:analytics:read"):
    ...
```

The default admin role holds `admin:*`. Roles and per-user overrides may grant an entire branch
such as `admin:analytics:*`; a matching deny always wins. A grant names a permission, never a
project: the launcher runs one project, so a grant it holds is a grant on that project
([ADR 0240](../../docs.old/adr/0240-a-launchers-configuration-models-one-project.md)). Raw application cookies and embed bearer tokens do not authenticate requests.

There is no `[server.console_auth.shared]`, `python_hook` or `roles_from_hook` configuration.
Configure sign-in providers and session lifetime in the launcher. If a domain allowlist is needed,
use `server.console_auth.allowed_domains`.

## Application login hook

Declare providers when the application needs to build its own user model, accept a developer
identity, decide a console role or retain integration credentials:

```python
from rb2.auth import LauncherSignInProvider, auth
from rb2.auth_google import GoogleOAuth2Provider

app.use(
    auth(
        providers=[LauncherSignInProvider(GoogleOAuth2Provider, user_factory=build_user)],
        console_role=lambda user: "admin" if user.metadata.get("is_operator") else "",
        on_login=keep_integration_credentials,
    )
)
```

The launcher discovers the hook from the application's signed feature-config surface. The hook
runs the named provider's factory, writes the application session and returns the profile. A
provider the application did not declare is refused. `SignInRefused` stops the login;
a failed callback takes the new session back. The last discovered hook policy survives a stopped
project, so an unavailable hook is not treated as absent. An application with a hook rejects an
assertion without its application session.

A returned `console_role` is always applied. `None` leaves the account's role unchanged, `""`
clears it, and a governing role may establish the first owner. Unknown roles are refused.
Console permissions are resolved by the launcher; a hook cannot supply its own permission set.

`user_model=MyUser` restores a `User` subclass from the hook session. Additional fields need
defaults. `credential_status=callback` answers whether the application-retained credential for a
provider is still usable. `contribute_identity=False` is for applications that resolve the signed
assertion through their own identity extension; the signed hook and private directory remain.

## Extension permissions

`Extension.console_permissions` declares the console actions an extension contributes, under
`admin:<extension-id>:`. Its routes use `require_console_permission` over the authenticated
principal. The launcher publishes both literal actions and wildcard branches in its Roles and
Users permission editors. See the [permissions API](../../docs.old/api_reference/extensions/permissions.md).

## Storage and administration

This extension owns `auth/*`: application accounts, linked identities, access assignments and hook
sessions. These tables are global because identity precedes tenancy. Launcher-only directory
routes under `/api/auth/admin/` remain signed and independently gated; application roles and
scopes remain separate from console permissions.
