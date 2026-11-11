---
name: ragbits-extensions
description: Turn on and configure the features that ship with ragbits v2 (package rb2) — feedback, bug reports, memory, connections and connected tools, skills, sign-in (auth with GitHub, Google, Slack providers), permissions, search, files, shares, settings, onboarding, breakdown, pets, otel, analytics, vector store, workflows — through app.configure([...]) with disabled, behind_feature_flag and in_debug. Use when adding a ragbits_* package to an app, wiring a feature in server.py, migrating app.use / app.declare / register(app, ...) code, or deciding why a feature is off.
---

# Use the shipped extensions

An **extension** is one installed feature under a durable id. Install the distribution
(`uv add rb2-feedback`) and configure it in **one place**, `app.configure([...])`.
(Python packages use the working name `ragbits`.)

## The two rules

- A **zero-config** extension is **on once installed**, with defaults. Listing its factory in
  `app.configure` replaces the default with your configuration.
- A feature that **needs configuration** (memory needs a cipher, simulations need targets) is
  **inert** until listed: no routes, no hooks, `features[id]` reads `{"enabled": false}`.

```python
import rb2
from rb2 import behind_feature_flag, disabled, in_debug
from rb2.feedback import feedback
from rb2.auth import auth
from rb2.memory import FernetMemoryCipher, memory

app = rb2.create_app()
app.configure(
    [
        feedback(sinks=[post_to_slack]),  # a typed factory
        behind_feature_flag(memory(cipher=FernetMemoryCipher(KEY))),  # operator can switch it in the console
        disabled("pets"),  # installed, but not in this app
        in_debug(auth(providers=[google]), debug=auth(providers=[developer])),  # one side or the other
    ],
    debug=settings.debug,
)
```

- `behind_feature_flag(entry, default=True)`: an operator flips it on the console's Plugins page at
  runtime. Policy slots (identity, access, scopes) cannot be flagged.
- `disabled(id)`: removes an installed extension from this app.
- `in_debug(normal, debug=...)`: picks `debug` when `app.configure(..., debug=True)`.
- `RAGBITS_DISABLE_EXTENSIONS=search,pets` removes extensions at deploy, whatever the code says.
- `app.configure` can be called several times; each call adds entries.

## Catalog

Factories are keyword-only unless shown. "installed" means on with defaults.

| Id | Install | Factory | What it adds |
| --- | --- | --- | --- |
| `feedback` | `rb2-feedback` | `rb2.feedback.feedback(sinks=(), config=None)` | thumbs and reasons on messages; sinks hear each rating |
| `bugreports` | `rb2-bugreports` | `rb2.bugreports.bugreports(deliveries=(), consent_label=..., policy=..., ...)` | user bug reports with consented transcript excerpts |
| `memory` | `rb2-memory` | `rb2.memory.memory(cipher=..., policy=None, consent_default=..., consent_allowed=None)` | encrypted long-term memory per user; **inert without a cipher** |
| `connections` | `rb2-connections` | `rb2.connections.connections(result_page=None, workspace_entry=True)` → `.add(...)`, `.tools(id)` | per-user/tenant credentials and the tools they unlock |
| `skills` | `rb2-skills` | `rb2.skills.skills(directory=None, files=None, commands=())` | procedures the model opens by name (`RAGBITS_SKILLS_DIR` fallback) |
| `auth` | `rb2-auth` | `rb2.auth.auth(providers=None, password_auth=None, user_model=User, on_login=None, ...)` | the app's half of sign-in, users, the identity chain |
| `permissions` | `rb2-permissions` | `rb2.permissions.permissions(scopes=(), roles=None, role_names=(), tenants=(), workspace_entry=True)` | scope catalog, roles and grants |
| `search` | `rb2-search` | `rb2.search.search(conversation_limit=None, result_limit=None)` | search across one's conversations |
| `files` | `rb2-files` | `rb2.files.files(storage=None, retention_days=None, ...)` | files an agent generates, with retention |
| `shares` | `rb2-shares` | `rb2.shares.shares(org_links=True, allow_reply_grants=False, notify=None, recipient_domains=None, ...)` | share conversations with people and links |
| `settings` | `rb2-settings` | `rb2.settings.settings(form=...)` | a per-user settings form (JSON schema) |
| `onboarding` | `rb2-onboarding` | `rb2.onboarding.onboarding(tour=False, release_notes=None)` | first-run tour and release notes |
| `breakdown` | `rb2-breakdown` | `rb2.breakdown.breakdown(free="both", templates=(), specialists=(), channels=("web",))` | a canvas of sections, each worked in a deep dive nested under its home in the sidebar |
| `pets` | `rb2-pets` | `rb2.pets.extension(achievements=None, pets=(), workspace_entry=True)` | the ragbits rabbit and friends, earned by using the chat |
| `otel` | `rb2-otel` | entry point only; set `OTEL_ENABLED` and the OTLP endpoint in the environment | an OpenTelemetry span per turn |
| `analytics` | `rb2-analytics` | installed | the console's cross-conversation read model |
| `annotations` | `rb2-annotations` | `rb2.annotations.serve.annotations(classify_inline=None, **annotators)` | write-time labels per turn (see `ragbits-evaluation`) |
| `evaluations` | `rb2-evaluations` | `rb2.evaluations.evaluations(*metrics, ...)` | operator-run evaluations (see `ragbits-evaluation`) |
| `simulations` | `rb2-simulations` | `rb2.simulations.simulations(*targets, ...)` | simulated users against targets; inert until configured |
| `vector_store` | `rb2-vector-store` | `rb2.vector_store.vector_store(store=None, embedding_strategy=None, tenants=None)` | vector indexes with a replaceable backend |
| `workflows` | `rb2-workflows` | `rb2.workflows.workflows(*registrations, configs=..., history=...)` | operator-triggered jobs on the console |

Adapters, channels and the `ragbits_chat` extension (shipped with `rb2-adapters-ragbits`) are
covered in `ragbits-agent-setup` and `ragbits-channels`.

## Recipes

**Memory** — the cipher is required by type; entries are never stored unencrypted.

```python
from rb2.memory import FernetMemoryCipher, memory

app.configure([memory(cipher=FernetMemoryCipher(os.environ["MEMORY_KEY"]))])
```

**Connections and connected tools** — every public `async def` method of the tool class becomes a
tool once the user connects. Parameters must be primitives, `list[...]` or `Literal[...]`; boot
refuses a broken tool class.

```python
from rb2.connections import GOOGLE, OAuth2Resolver, StaticApiKeyResolver, connections

conns = connections()
conns.add(
    "google-calendar",
    display_name="Google Calendar",
    description="Let the assistant read and create events.",
    resolver=OAuth2Resolver(
        provider=GOOGLE, scopes=["https://www.googleapis.com/auth/calendar.events"], scope_kind="user"
    ),
)
conns.tools("google-calendar")(GoogleCalendarTools)  # class taking the access token
conns.add("weather", display_name="Weather API", resolver=StaticApiKeyResolver(env_var="WEATHER_KEY"))
app.configure([conns])  # a feature object goes in the list as is
```

The model never sees the credential; tools receive it. `restricted=True` gates a connection on its
scope; `conns.scopes()` lists those scopes for the permissions catalog.

**Skills** — a directory of `<name>/SKILL.md` procedures. Only names and descriptions reach the
prompt; the model reads a body with `skills__read_skill` when it needs it.

```python
from rb2.skills import skills

procedures = skills(Path(__file__).parent / "skills")
app.configure([procedures])
```

**Permissions** — assemble the catalog from the catalogs that already name their scopes:

```python
from rb2.permissions import permissions

app.configure(
    [
        permissions(
            scopes=[*conns.scopes(), *procedures.scopes()], roles={"support": [scope for scope, _ in conns.scopes()]}
        )
    ]
)
```

**Sign-in** — the launcher signs browsers in by default (password form, owner setup link). Install
`rb2-auth` only when the app needs its own user model or login callbacks. Sign-in providers are
providers of `auth`: install `rb2-auth-github`, `rb2-auth-google` or `rb2-auth-slack` (each
exposes `provider_from_env()`, discovered under `rb2.auth.providers`) or pass providers in code:

```python
from rb2.auth import auth

app.configure([auth(providers=[...], on_login=record_login)])
```

**Feedback sinks** — a sink is `async (request, principal) -> None`, called best-effort after the
rating is stored:

```python
async def post_to_slack(request, principal) -> None: ...


app.configure([feedback(sinks=[post_to_slack])])
```

## Migrating deprecated configuration

`app.use(x)`, `app.declare(id, ...)` and the `register(app, ...)` helpers still work and warn.

| Was | Now |
| --- | --- |
| `app.use(x)` | an entry in `app.configure([x])` |
| `app.disable("search")` | `disabled("search")` in `app.configure` |
| `rb2.settings.register(app, form=schema)` | `settings(form=schema)` |
| `rb2.permissions.register(app, scopes=..., roles=...)` | `permissions(scopes=..., roles=...)` |
| `rb2.onboarding.register(app, tour=True, release_notes=path)` | `onboarding(tour=True, release_notes=path)` |
| `rb2.feedback.register(app, sink=s, config=c)` | `feedback(sinks=[s], config=c)` |
| `app.declare(id, **opts)` | the extension's factory with typed keywords |
| sign-in providers under `rb2.auth.providers` | the `rb2.auth.providers` entry-point group |

## Reading a feature's state from your own code

An extension's runtime object is its **state**, yielded by its lifespan. In a route use
`ExtensionState("vector_store")` from `rb2.ext.http`; in a channel or background task use
`runtime.extension_state("vector_store")`. Do not read `app.state.<x>`; those aliases are deprecated.

## Why is my feature off?

1. Not installed in this environment (`uv pip list | grep ragbits-`).
2. It needs configuration and is not listed in `app.configure`.
3. `disabled(id)` in the code or `RAGBITS_DISABLE_EXTENSIONS` at deploy.
4. Behind a feature flag an operator turned off.
5. The agent's roster uses `rest="skip"` and does not name it (hooks and tools only; routes stay).
6. UI missing: the chat image was built before the package was installed. Rebuild (`ragbits-ui build`).
