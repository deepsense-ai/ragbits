---
title: permissions
head_title: permissions · ragbits v2 extensions
eyebrow: Extension
lede: Named scopes your routes and tools check, held through roles or granted and denied per person, and edited by an operator in the console.
meta:
  - Package <code>rb2-permissions</code>
  - Shows up in the console and the workspace menu
---

## Use case {#use-case}

**Only team leads export reports.** Any agent may chat, but exporting the weekly report is something the team lead grants.
{: .uc }

Acme Helpdesk is the support agent every extension page uses as its example. A scope is a named permission your code checks: an id such as `reports:export` and a description. With permissions configured, the app declares that scope, the `team-lead` role holds it by default, and an operator changes who holds what from the console, with no deploy.

## Set it up {#set-it-up}

```bash
uv add rb2-permissions
```

Permissions works as soon as it is installed, but with nothing declared its scope catalog (every scope a tenant may hold) contains only `permissions:admin`, held by the `admin` role. List it in `app.configure([...])` to declare the scopes your code checks and the roles that hold them by default:

```python title="server.py"
from rb2.permissions import permissions

app.configure(
    [
        permissions(
            scopes=[("reports:export", "Export support reports"), *conns.scopes()],
            roles={"team-lead": ["reports:export"]},
        )
    ]
)
```

`conns.scopes()` adds one scope for every connection declared with `restricted=True`, named `connections:<id>`, so that a role can hold it. Acme's order connection is not restricted, so here the call adds none; see [connections](ext-connections.html).

Declaring a scope enforces nothing by itself. Check it where the work happens. In a tool or the agent function, the person's scopes are on the user context:

```python title="server.py"
@agent.tool_plain
async def export_report(title: str) -> str:
    """Build this week's support summary as a CSV the user can download."""
    if "reports:export" not in rb2.current_context().scopes:
        return "Exporting reports needs the reports:export scope. Ask your team lead."
    ...
```

A route of your own takes one dependency. It answers 403, naming the scope, when the caller does not hold it:

```python title="server.py"
from fastapi import APIRouter, Depends
from rb2.permissions import require_scope

router = APIRouter()


@router.get("/api/reports", dependencies=[Depends(require_scope("reports:export"))])
async def reports(): ...
```

## What people see {#what-people-see}

<figure class="shot"><a href="assets/tour/permissions-console.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/permissions-console.webp" width="1600" height="950" loading="lazy" alt="The console's Roles and permissions page, showing the project's roles and the scopes each one grants."></a><figcaption>Console → <i>Roles &amp; permissions</i>: the project roles map onto the scopes the app declared.</figcaption></figure>

- **Console, Roles &amp; permissions:** what each project role confers, from the scopes the app declared. An operator edits a role's scopes here.
- **Console, Users:** one person's direct grants and denies, on their row.
- **Workspace menu:** an <i>Admin console</i> entry in the chat, shown to people who hold `permissions:admin` when the app publishes the console's address.
- **Developer sign-in:** the page offers the catalog's roles and scopes to tick, so you can sign in as a team lead. See [auth](ext-auth.html).

## Options {#options}

| Option | Default | What it does |
| --- | --- | --- |
| `scopes` | `()` | The scopes your code checks: `(id, description)` pairs, bare ids or `Scope` objects. `permissions:admin` is always added. |
| `roles` | `None` | The default role mappings: a role and the scopes it confers. `admin` holds `permissions:admin` unless you map it yourself. |
| `role_names` | `()` | Further roles the console should offer before anything maps them. |
| `tenants` | `()` | The tenants the console administers, the default first. Empty means the deployment's default tenant. |
| `workspace_entry` | `True` | `False` removes the <i>Admin console</i> entry, for an app that offers its own way there. |

The extension reads no environment variables of its own. A scope id is lower-case, optionally qualified with colons, and at most 64 characters. A malformed id, a scope declared twice or a role mapped to an undeclared scope fails at startup.

## How it works {#how-it-works}

- **The rule.** A person's effective scopes are the scopes of their roles, plus their direct grants, minus their direct denies, within the catalog. A deny wins.
- **Storage.** Kept per tenant in the app's own database: custom scopes added by an administrator, saved role mappings, each person's grants and denies, and the roles recorded for each account. Declared scopes live in code and cannot be deleted through the routes. A saved role mapping replaces the declared default for that role; clearing it restores the default.
- **Before the turn.** A hook reads the caller's effective scopes and publishes them to the turn, where they reach your code as `user_context.scopes`. If the read fails, or the extension is not in the agent's roster, the turn sees no scopes, so a check withholds.
- **Never cached.** Scopes are evaluated against the store on every request and every turn. A change saved in the console is in force from the next request.
- **Routes.** `GET /api/permissions/me` tells any signed-in caller their own scopes and roles. The rest of `/api/permissions` administers scopes, role mappings and per-person grants, and needs `permissions:admin`; a write that would take that scope from the caller is refused. `/api/console/permissions` answers the launcher only and is what the console uses.
- **Tools from other extensions.** A capability filters its tools with `permitted_tools(scopes_of(ctx), tools, {"hubspot__*": "tools:hubspot"})`. A restricted connection or skill checks a scope derived from its own id, and where no extension decides scopes nobody holds it.
- **Erasure.** Erasing a tenant removes all of its permissions rows. Nothing is stored per conversation.
- **No feature flag.** Permissions answers what a caller may reach, so `app.configure` refuses to put it behind a feature flag. Under `RAGBITS_AUTH_DISABLED=1` the synthetic developer account holds every scope in the catalog.

## Related {#related}

- [Operator access](operate-access.html): the console's own roles and `admin:` permissions, which are separate from application scopes.
- [auth](ext-auth.html): who the person is, and the roles an operator assigns them.
- [connections](ext-connections.html): a restricted connection offers its tools only to people who hold its scope.
- [skills](ext-skills.html): a restricted skill is gated the same way.
- [Setting up an agent](agents.html): reading `user_context.scopes` in the agent function.
- Source: [`extensions/rb2-permissions`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-permissions), used in [`examples/extension_tour`](https://github.com/deepsense-ai/ragbits/tree/main/examples/extension_tour).

<div class="next" data-ext-next></div>
