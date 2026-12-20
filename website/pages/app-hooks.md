---
title: App hooks
eyebrow: Guide
lede: What you can do from your main file with the object <code>rb2.create_app()</code> returns: your own routes, a service mounted beside the agents, events after the reply, background work, your tools in the console and the project's values.
---

## When an app hook is the right kind

An **app hook** is code in your main file (`server.py` in a scaffolded project) that calls a method of the app object, a `RagbitsApp`. Nothing is installed and nothing is discovered: the hook exists because the main file declares it.

Use one for anything specific to this deployment: a route your product calls, your MCP server, the wording of a follow-up. When a second application wants the same thing, move it into an [extension](tutorial-build-extension.html), which carries its own id, tables and console pages.

## The app object

Start with `app = rb2.create_app()`. Pass `discover_extensions=False` to build only the extensions, channels and themes the app declares, instead of every installed extension (see [Declare every extension yourself](extensions.html#declared-only)). Most configuration methods return the app so you can chain them. A decorator returns your function, `subagent()` returns its declaration, and a lookup such as `channel("web")` returns the object you asked for.

| Method | What it does |
| --- | --- |
| `add_agent(agent, name=...)` | Registers an SDK object. Use `factory=` for a fresh object each turn or `handler=` for a function. A shared object's framework is inferred from the installed adapters. Pydantic AI is the default otherwise, with `framework=` selecting another SDK. |
| `agent(...)` | Use `@app.agent` to keep the function or `app.agent(handler=fn)` to continue chaining. See [Setting up an agent](agents.html). |
| `add_adapter(adapter)` | Registers a class adapter alongside agent functions. The adapter’s `sdk` is the agent name, and its `stream` must be callable. |
| `subagent(...)` | Registers an agent another agent can call. Returns the declaration. See [Sub-agents](subagents.html). |
| `add_channel(channel)`<br>`channel(channel_id)` | Serves a channel, and reads one back to configure it. See [Channels](channels.html). |
| `configure([...])` | Applies a batch of feature declarations together. An entry is a factory's result, `rb2.disabled(id)`, `rb2.behind_feature_flag(ext)` or `rb2.in_debug(normal, debug=...)`. See [Extensions](extensions.html). |
| `use(extension)`<br>`disable(extension_id)` | Replace one extension by ID or remove it from the build. |
| `set_app_config(config)` | Serves the project's values to the console. [Below](#app-config). |
| `set_uploads(...)` | Accepts attachments on every channel, with optional `max_bytes`, `max_count`, `max_total_bytes` and `allowed_mime_types`. Uploads start off. Omitted limits keep their previous values. |
| `reset_upload_limits()` | Restores all default limits and leaves the upload switch unchanged. |
| `set_console_url(url)` | Where the chat's *Admin console* link points. Defaults to `/admin/`; `None` hides the link. |
| `withhold_conversations()` | Stops serving conversation content to the console. It takes no argument and cannot be undone at run time. |
| `add_theme(theme)`<br>`set_console_theme(name)` | Adds a look, and picks the one the console wears. See [Themes](themes.html). |
| `use_router(router)` | Serves your own FastAPI router. |
| `mount(path, app)`<br>`mount_static(path, directory)` | Serves a whole ASGI application, or a directory of built files, under a path. |
| `set_epilogue(...)`<br>`set_after_reply(...)` | Adds events to a turn's response after the reply. |
| `background(name, work)`<br>`task(name)` | `background` declares work and returns the app. `task` returns the handle. |
| `inspect_features()` | Resolves and validates the extension set without starting the server. |
| `fastapi(...)`<br>`run(...)` | Builds the HTTP application, or builds it and serves it. |

Read back declarations with `agents()`, `subagents()`, `channels()`, `routers()`, `mounts()`, `tasks()`, `themes()`, `feature_flags()` and `app_config()`.

Every type these methods take or return can be imported, so you can annotate your own helpers and `typing.get_type_hints` resolves each method. From `rb2`: `FeatureEntry` (one `configure` entry) and the `Disabled`, `FeatureFlagged` and `InDebug` entries `disabled`, `behind_feature_flag` and `in_debug` return; `Registration` (a value of `agents()`), `ExtensionRoster` and `RestPlacement`; `TaskWork`; and the `fastapi()` policies `PersistencePolicy`, `TurnRecord` and `PayloadCipher`. From `rb2.serve`: `Mount`, `StaticSite` and `LifespanFactory`.

Use `app.inspect_features().explain("settings")` to see why a feature appears. `installed` reports package discovery, `enabled` means the feature is included in this build, and `available_by_default` also checks the feature payload and the flag default. An installed feature can be inactive until configured. The running server applies live flag changes to `/api/config`. Inspection checks policy conflicts, reserved agent names, agent rosters, feature payloads, flags and any explicitly configured frontend manifest before opening the database. It also checks that an installed adapter distribution declares each agent function's `framework`, reading package metadata only: no adapter module is imported and no SDK agent or factory is built, so a misspelled framework fails here with the same `ImportError` a build would raise.

## Add your own routes

`app.use_router(router, prefix="")` serves a FastAPI `APIRouter` beside the routes ragbits v2 already serves.

```python title="server.py"
from fastapi import APIRouter, Depends
from rb2.ext import Principal
from rb2.ext.http import get_principal

router = APIRouter(prefix="/api/acme")


@router.get("/bookmarks")
async def bookmarks(principal: Principal = Depends(get_principal)) -> list[dict]:
    return await load_bookmarks(principal.tenant_key, principal.user_id)


app.use_router(router)
```

- Your routers are included after every route the server and its extensions serve, and before the channels.
- A method and path the server already serves, or that two of your routers both declare, is refused when the app is built. The error lists every conflict at once. Pass `prefix=` to move a router out of the way.
- Extension routers undergo the same collision check even when the application has no channels.
- For cross-origin clients, `app.run(options=rb2.ServeOptions(cors_origins=["https://app.example"]))` (or the same `cors_origins=` on `app.fastapi()`) permits credentialed requests from the listed origin using GET, POST, PUT, PATCH, DELETE and OPTIONS.
- The server adds no authentication to your routes. Depend on `get_principal` to require a recognised caller: it returns the same `Principal` the built-in routes use and answers `401` when no caller is recognised.
- A `Principal` carries `user_id`, `tenant_key`, `email`, `email_verified`, `roles`, `groups`, `anonymous` and `kind`. Decide on `roles`, which your project's administrator assigns. `groups` holds the identity provider's names.

## Mount a service or a static site next to the agents

A mount is a whole ASGI application under a path, with its own startup and shutdown. Two common ones are an MCP server of your own and a built documentation site:

```python title="server.py"
from fastmcp import FastMCP

tools = FastMCP("tools")
app.mount("/mcp/tools", tools.http_app(path="/"))  # any ASGI application

app.mount_static("/manual", "site", required=False)  # a built MkDocs or Sphinx site
```

This serves an MCP server you wrote. To offer the agents themselves over MCP, add the [MCP channel](channel-mcp.html) instead.

| Argument | Meaning |
| --- | --- |
| `path` | One or more `/segment` parts of letters, digits, `.`, `_`, `~` and `-`. No parameters. `/` is refused: the root belongs to the web chat. |
| `name=None` | Used in logs. Defaults to the path with dots, such as `mcp.tools`. Unique per app, as is the path. |
| `lifespan=True` | `mount` only. `True` enters the mounted Starlette or FastAPI application's own lifespan. `False` enters none. A callable `lifespan(app)` returning an async context manager replaces it. |
| `html=True` | `mount_static` only. Serves `index.html` for a directory request. |
| `required=True` | `mount_static` only. A missing directory fails the boot, naming the path. With `False` it logs a warning and the path stays unclaimed. |

The server decides where a mount lands and keeps it alive:

- **Order.** Mounts come after every HTTP route (the server's, your routers', the channels') and before the web chat's catch-all. Among mounts the most specific path is registered first, so `/mcp` and `/mcp/tools` are both reachable in whichever order you declare them.
- **No shadowing.** A mount whose path equals a served route, or is a prefix of one, is refused when the app is built, naming the route. That covers `/api`, `/agui`, `/blobs`, `/health` and `/docs`, which is FastAPI's own API page. Put a documentation site under another path.
- **Bare path.** A request to `/manual` is redirected to `/manual/` with a 307, for every method and with the query kept, so a client that POSTs to the bare path re-POSTs to the root.
- **Lifespan.** Each mounted application's lifespan is entered once the database and every extension are up, in declaration order, and left in reverse at shutdown. A mount that fails to start stops the boot and unwinds what started before it.

<div class="note warn"><span class="glyph">!</span><p>The server does not authenticate, rate-limit or otherwise wrap a mounted application. An MCP server brings its own authentication.</p></div>

## Add something after the reply

Two hooks add AG-UI events to a turn's response stream once the agent has finished. They differ in when they start and what they can read.

|  | After-reply producer | Epilogue producer |
| --- | --- | --- |
| Registered with | `app.set_after_reply(...)` | `app.set_epilogue(...)` |
| Starts | when the run ends cleanly, while the turn is being saved | after the turn is saved and the extensions' after-commit hooks ran |
| Receives | `rb2.AfterReply`: the question and the reply | `rb2.Epilogue`: also the turn index and this turn's labels |
| Runs | all at once | one after another, in the order registered |
| Stopped by | the client leaving, or the conversation's next turn | the client leaving (the producers are skipped) |
| Use for | what needs only the question and the reply, such as suggested replies | what needs the saved turn, such as a card of its labels |

Both are async callables that return a list of events or `None`. Both are best-effort: a producer that raises is logged and skipped, and the turn is unaffected. Neither runs for a turn that was cancelled or failed.

<div class="note"><span class="pet" data-pet="head"></span><p>Events from either hook go to the live stream only. They are not stored with the conversation, so reloading it does not show them again. Keep anything durable somewhere else.</p></div>

### The turn epilogue

```python title="server.py"
import rb2
from rb2 import Epilogue, annotations_card


async def billing_handoff(epilogue: Epilogue):
    now = (epilogue.annotations.get("topic") or [None])[0]
    before = ((epilogue.previous_annotations or {}).get("topic") or [None])[0]
    if now == "billing" and before != "billing":
        return rb2.text_message("Billing questions can also go to billing@acme.example.")
    return None


app.set_epilogue(annotations_card, billing_handoff, classify_inline=True)
```

An `Epilogue` holds `tenant_id`, `conversation_id`, `turn_index`, `user_text`, `assistant_text`, `annotations`, `previous_annotations` and `status`, which is always `"active"` today. Labels are `{dimension: [label, ...]}`, and `previous_annotations` is what the conversation held before this turn.

- `classify_inline` (default `False`) says where the [annotations](ext-annotations.html) extension classifies the turn. Left off, it classifies in the background and `annotations` is `{}`. Set it when a producer reads this turn's labels: the response then stays open for the classifier.
- `budget_s` (default 15 seconds) bounds the whole follow-up: the after-commit hooks, any inline classification and every producer. What is unfinished when it elapses is dropped and the stream closes.
- A client that leaves after the reply skips the producers. The turn is still saved and the after-commit hooks still run.
- `annotations_card` is the built-in producer: the turn's labels as a card under the reply.

### After-reply producers

Suggested replies read nothing the save produces, so they do not wait for it:

```python title="server.py"
from ag_ui.core import BaseEvent, CustomEvent
from rb2 import AfterReply


async def suggest_replies(reply: AfterReply) -> list[BaseEvent] | None:
    if not reply.assistant_text:
        return None
    suggestions = await my_suggester(reply.user_text or "", reply.assistant_text)  # your own model call
    return [CustomEvent(name="ragbits.followup_messages", value={"messages": suggestions})]


app.set_after_reply(suggest_replies)
```

The web chat shows `ragbits.followup_messages` as clickable suggestions. An `AfterReply` holds `tenant_id`, `conversation_id`, `user_text`, `assistant_text` and `extras`, a read-only view of the values extensions left on the turn. It has no turn index, because the turn is not saved yet.

- The producers are cancelled when the client leaves after the reply, and when the conversation's next turn is admitted. Compute and return events only; write no state.
- Together they run under a budget of the same length as the epilogue's, on a clock that starts when the run ends.
- Model calls a producer reports with `rb2.record_llm_calls` are billed to the turn once it is saved.

## Run background work

`app.background(name, work)` starts a coroutine with the server without holding up its startup: requests are answered while the work is still running.

```python title="server.py"
import asyncio

import rb2


async def fill_index(task: rb2.TaskContext) -> None:
    await index.load()
    task.ready()  # what the work promised is usable from here on
    while True:  # a task may keep running after it is ready
        await asyncio.sleep(3600)
        await index.refresh()


app.background("search_index", fill_index)
index_task = app.task("search_index")


# in a tool, a route or a hook that cannot answer before the first load:
await index_task.wait(timeout=30)
```

- The name matches `[a-z][a-z0-9_]*` and is unique per app.
- The work starts once every extension and mount is up, and is cancelled at shutdown before they stop. It receives a `TaskContext` with the live `runtime` and `ready()`. Returning also makes the task ready.
- The handle has `state` (`pending`, `running`, `finished`, `failed`, `cancelled`), `is_ready`, `error` and `wait(timeout=None)`. `wait` raises `rb2.BackgroundTaskFailed` when the task ends before becoming ready, and `asyncio.TimeoutError` when the timeout passes first.
- A failure is logged and kept on the handle. It never stops the server.

## Declare your tools for the console

The console's **Tools** page lists the tools you declare and lets an operator call one with chosen arguments, outside any conversation. Describe each tool, then hand the console a catalog:

```python title="server.py"
from functools import partial

import rb2


@rb2.annotate_tool(title="Find an order", group="Orders", read_only=True)
async def find_order(order_id: str, *, user: str) -> dict:
    """Look an order up by its id.

    Args:
        order_id: The order number, such as A-1042.
        user: Trusted: who is asking.
    """
    ...


find = rb2.declare_tool(find_order, name="find_order", hidden_parameters={"user"})
refund = rb2.declare_tool(refund_order, name="refund_order", hidden_parameters={"user"})  # a second tool of yours

HANDLERS = {"find_order": find_order, "refund_order": refund_order}
catalog = rb2.DeclaredToolCatalog(
    [find, rb2.ConsoleTool(refund, title="Refund an order", group="Orders", confirm=True)],
    lambda declared, operator: partial(HANDLERS[declared.name], user=operator or "console"),
)

app.use(rb2.tool_console(catalog))
```

- `declare_tool` reads the schemas from the type annotations and the descriptions from the docstring's `Args:` section, without calling the function. Without `name=`, the tool takes the function's own name, so `rb2.declare_tool(find_order, ...)` declares `find_order`. Pass `name=` for an alias, and for a lambda or `functools.partial`, which have no name to take.
- `hidden_parameters` are the ones your application supplies itself, such as a client or the caller. They never become arguments. The catalog's second argument returns the handler for one call with those filled in, or `None` to refuse. `operator` is the console user's sign-in subject, set by the launcher.
- Annotations are `title`, `group`, `read_only`, `destructive`, `idempotent`, `open_world` and `scope`, set with `rb2.annotate_tool` or `annotations=rb2.ToolAnnotations(...)`. They are claims: nothing checks that a `read_only` tool writes nothing.
- The console asks for a second click before calling a tool that claims `destructive`. `rb2.ConsoleTool(declaration, confirm=True)` asks for one without that claim, and can override `title` and `group` for the console alone.
- At server start every listed tool's input schema is checked against what all adapters can serve. A parameter outside that set, such as an open `dict`, a `set` or a tuple, stops the start and is named.
- For tools that need nothing from your application to run, `rb2.DeclaredToolCatalog.from_handlers([lookup_rate, convert])` declares each under its function name and runs it as is for any operator. Pass a dict such as `{"rates__lookup": lookup_rate}` for aliases. Every parameter becomes an argument for the operator to fill, so a handler that takes a client, the caller or `self` belongs in the full form above. Only the handlers you list are served.
- Tools that extensions contribute are listed after yours, and a name you list stays yours. `rb2.tool_console()` with no catalog lists only theirs, and `include_extensions=False` only yours.

Listing needs the console permission `admin:tools:read` and calling needs `admin:tools:run`. Of the built-in roles only Administrator holds them, because a call reaches the tool's live integrations. The operator fills a form drawn from the input schema, or JSON. Invalid arguments are refused before the tool runs, and a tool that raises shows its exception type and message, screened for credentials.

## Keep the project's values in one class {#app-config}

The [first tutorial](tutorial-first-agent.html) introduces `config.py`. The scaffold keeps `model` and `house_style` on `Config` and groups related settings under `welcome`, `limits`, `server` and `secrets`. In `server.py`, `app.set_app_config(config)` exposes these sections on the console’s **App config** page.

Define each section as a subclass of `rb2.ConfigGroup` before declaring `Config`. Add it as an annotation without a default, such as `limits: Limits`. The app creates the group for you. This shortened example keeps two sections.

```python title="config.py"
from typing import Annotated

import rb2
from pydantic import Field


class Limits(rb2.ConfigGroup):
    turns_per_hour: Annotated[int, Field(ge=0), rb2.Env("RAGBITS_TURNS_PER_HOUR"), rb2.Editable()] = 120
    """Turns one user may start per hour; 0 lifts the cap."""


class Secrets(rb2.ConfigGroup):
    openai_api_key: Annotated[str | None, rb2.Env("OPENAI_API_KEY"), rb2.Secret()] = None


class Config(rb2.AppConfig):
    model: Annotated[str, rb2.Env("PYDANTIC_AI_MODEL")] = "openai:gpt-4o-mini"
    limits: Limits
    secrets: Secrets


config = Config()
```

Read `config.model` directly and use `config.limits.turns_per_hour` or `config.secrets.openai_api_key` for grouped fields. The console shows only whether a secret is set.

- **Resolution order.** A field's value is the first of: the console's value (an `Editable` field, while the server runs), the environment variable its `Env` names, its default. A field without `Env` reads nothing from the environment. An empty variable counts as unset.
- **Validation.** Pydantic checks every value against the annotation: the default when the class is defined, the environment's value when `Config()` is built, the console's when it is written. A malformed variable, or a field with neither a default nor a value, fails the boot. Fields are read as attributes; assigning one raises.
- **What editable means.** Code that reads the field when it needs it sees a console change at once on the instance that took the edit, and within about five seconds on another instance sharing the database. A value handed to something built at boot, such as the welcome copy or an extension's factory, keeps what it was given until a restart. Mark editable only what is read per request or per turn. A `Secret` cannot be editable.
- **Server settings.** A field bound to one of the server's own variables, as `turns_per_hour` is above, is what the server enforces while it runs. An operator can change an editable cap without a restart. Each FastAPI app uses its own settings during requests and lifespan tasks, even when several apps share a process.
- **On the console.** The string under a field is its description, and the page shows where each value came from and who last changed it.

Reading the page needs `admin:config:read`, which the built-in Viewer role holds. Changing or resetting a value needs `admin:config:manage`, held from Manager up.

## Run or build: app.run() and app.fastapi()

| Call | What it does |
| --- | --- |
| `app.run()` | Builds the application and serves it with uvicorn. It binds `AGUI_HOST` (default `127.0.0.1`) and `AGUI_PORT` (default `8100`), or the unix socket in `AGUI_UDS` when the launcher passes one. `host=`, `port=` and `uds=` win over the environment. |
| `app.fastapi()` | Returns the FastAPI application without serving it, for your own server process or a test client. |

### Serving options {#serving-options}

`rb2.ServeOptions` holds the server settings that are not declarations on the app. Both calls take it as `options=`:

```python title="server.py"
import rb2

options = rb2.ServeOptions(erase_usage="delete", cors_origins=["https://app.example"])
app.run(options=options)        # or: api = app.fastapi(options=options)
```

| Field | Default when unset | Effect |
| --- | --- | --- |
| `erase_usage` | `"tombstone"` | Whether deleting a conversation anonymises its usage rows or removes them. See [Retention and erasure](retention.html). |
| `cors_origins` | `AGUI_ALLOWED_ORIGINS` | The origins allowed to make credentialed cross-origin requests. An empty list allows none. |
| `persistence_policy` | none | Prepares each turn's buffered content before it is written. See [The conversation record](conversation-record.html). |
| `defer_title` | the server default | Whether a new conversation's title is written with its first turn instead of on first contact. |
| `memory_cipher` | none | Encrypts the agent's memory payloads at rest. |

- Every field defaults to `None`, meaning unset. An unset field keeps the server default, including a default that changes in a later release.
- `app.fastapi()` also accepts each field as a direct keyword, as before. A direct keyword wins over the same field in `options`. A direct keyword left at `None` defers to `options`.
- An unknown `erase_usage` raises `ValueError` and a bare string for `cors_origins` raises `TypeError` when the options are created, before the server binds a port.

### Override a build in tests

Omit an argument to keep the app's declarations. Empty collections have explicit meanings.

| Call | Effect on this build |
| --- | --- |
| `app.fastapi(adapters={"helpdesk": adapter})` | Replace or add one agent. Its key must match `adapter.sdk`. A replacement keeps the agent's roster. |
| `app.fastapi(adapters={})` | Leave out every registered agent. |
| `app.fastapi(extensions={"search": search()})` | Use exactly this set of extensions. Include any channels, themes and extensions required by your agent rosters. |
| `app.fastapi(extensions={})` | Skip discovery and all app extensions, including the web channel. |

Registration checks individual declarations. Building the HTTP app checks how they fit together, including route conflicts, shadowed mounts and missing static files. The database opens when the server starts. To supply your own database, pass either an open handle with `db=` or a function that opens one with `db_factory=`.

<div class="next">
  <a href="agents.html"><small>Previous</small>Setting up an agent</a>
  <a class="fwd" href="subagents.html"><small>Next</small>Sub-agents →</a>
</div>
