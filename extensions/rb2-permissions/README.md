# rb2-permissions

Customizable scopes and permissions for the ragbits serving layer. Installing this distribution
turns the feature on — it declares a `rb2.extensions` entry point, so the server discovers it,
applies its `permissions/*` tables, mounts the `/api/permissions/*` routes and the launcher-only
`/api/console/permissions/*` routes the launcher console administers them through, publishes the
caller's scopes to every turn, and announces itself under `/api/config`'s `features.permissions`.

An application declares its scope catalog and default role mappings in its `app.configure([...])`
call ([ADR 0258](../../docs/adr/0258-an-application-configures-its-features-in-one-place.md)):

```python
from rb2.permissions import permissions

app.configure(
    [
        permissions(
            scopes=[("reports:read", "Read the reporting dashboards"), ("tools:hubspot", "Use the HubSpot tools")],
            roles={"manager": ["reports:read"]},
            tenants=["acme"],  # what the console administers; the key your identity provider issues
        )
    ]
)
```

`rb2.permissions.register(app, ...)` takes the same keywords and still works, with a
`DeprecationWarning`.

Routes gate on a scope with `Depends(require_scope("reports:read"))`; a capability provider gates
its tools with `permitted_tools(scopes_of(ctx), tools, {"hubspot__search": "tools:hubspot"})`.
The `permissions:admin` scope is always declared and is what the `/api/permissions` admin routes
require. Role mappings are edited on the launcher console's **Roles & permissions** page and one
account's direct grants and denies on its row under **Users**
([ADR 0107](../../docs.old/adr/0107-project-scopes-are-administered-from-the-launcher-console.md),
[ADR 0222](../../docs.old/adr/0222-a-person-is-one-account-and-the-console-is-the-authority-for-what-it-may-do.md)).
The chat plugin draws one thing: an *Admin console* entry in the workspace menu, for a caller who
holds `permissions:admin` when the application publishes the console's address;
`permissions(workspace_entry=False)` drops it. See
[Gate routes and tools on scopes](../../docs.old/how-to/auth/gate_routes_and_tools_on_scopes.md).
