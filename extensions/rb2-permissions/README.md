# rb2-permissions

Customizable scopes and permissions for the ragbits serving layer. Installing this distribution
turns the feature on — it declares a `rb2.extensions` entry point, so the server discovers it,
applies its `permissions/*` tables, mounts the `/api/permissions/*` routes and the launcher-only
`/api/console/permissions/*` routes the launcher console administers them through, publishes the
caller's scopes to every turn, and announces itself under `/api/config`'s `features.permissions`.

An application declares its scope catalog and default role mappings:

```python
import rb2.permissions

rb2.permissions.register(
    app,
    scopes=[("reports:read", "Read the reporting dashboards"), ("tools:hubspot", "Use the HubSpot tools")],
    roles={"manager": ["reports:read"]},
    tenants=["acme"],  # what the console administers; the key your identity provider issues
)
```

Routes gate on a scope with `Depends(require_scope("reports:read"))`; a capability provider gates
its tools with `permitted_tools(scopes_of(ctx), tools, {"hubspot__search": "tools:hubspot"})`.
The `permissions:admin` scope is always declared and is what the `/api/permissions` admin routes
require. Role mappings and user assignments are edited from the launcher console's per-project
**Scopes & permissions** page (ADR 0107); the chat plugin renders nothing. See
`docs/features/authentication-and-isolation/scopes-and-permissions.md`.
