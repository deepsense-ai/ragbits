# Serve extensions

A serve extension is one installable feature of the server: a Python distribution that plugs into
the ragbits core at boot. Feedback thumbs, bug reports, per-user connections, OpenTelemetry spans,
and write-time annotations all ship this way — the core knows the *seam*, never the features.
Everything an extension contributes is declarative (routers, SQL, config, UI source) except
[turn hooks](turn-hooks.md), the one deep seam into the turn lifecycle.

The whole contract lives in `packages/ragbits/src/rb2/core/extension.py`.

## Installation is activation

An extension declares one entry point in the `rb2.extensions` group:

```toml
[project.entry-points."rb2.extensions"]
feedback = "rb2.feedback:extension"
```

The value is a **zero-argument factory** returning an `Extension`. `pip install` (or adding the
distribution to the workspace) is what turns the feature on: the server discovers every declared
entry point at boot. Discovery validates hard — a factory that raises, a non-`Extension` return,
an entry-point name that disagrees with `Extension.id`, or a duplicate id all **fail boot**,
naming the culprit. A broken installed feature must fail loudly, not be silently skipped.

Per-deployment opt-out, without uninstalling:

| Knob | Where |
| --- | --- |
| `app.disable("feedback")` | code, per app |
| `RAGBITS_DISABLE_EXTENSIONS=feedback,otel` | environment (the launcher's knob) |
| `app.use(ext)` | code — add or *replace by id*, for parameterized extensions |

Parameterized features (the connections catalog, annotations with your annotators) skip
auto-discovery semantics by being registered explicitly: `app.use(connections())` beats the
entry-point default with the same id.

## The id is the only name

An extension id matches `[a-z][a-z0-9_]*` and is used, unchanged, everywhere the feature has a
name:

- the entry-point name (validated equal at discovery),
- the `features[id]` key on `GET /api/config`,
- the `ui.plugins` entry that enables its [frontend plugin](plugin-ui.md),
- its `CUSTOM` event namespace prefix (`feedback.*`),
- the `disable()` / `RAGBITS_DISABLE_EXTENSIONS` key.

There is no second vocabulary to keep in sync. Ordering is by id (stable, alphabetical)
everywhere contributions are applied — an extension must not depend on running before another.

## What an extension contributes

| Field | What it does |
| --- | --- |
| `id` | The feature's one name (above). |
| `schema` | The extension's `rb2.db.Schema`: its tables, created at boot under the `<id>/...` namespace. Extension code may read core tables — never the reverse. |
| `on_erase` | Called inside core's erase transaction to delete what the extension keeps about a conversation. |
| `routers` | FastAPI routers included before requests are served. |
| `hooks` | One [`TurnHooks`](turn-hooks.md) object. |
| `ui_dir` | The extension's frontend plugin **source**, shipped inside the wheel — see [Plugin UI](plugin-ui.md). |
| `config` | Payload served under `features[id]`; `{}` when absent. Key presence is the feature flag. |
| `configure` | Boot-time validation with the `RagbitsApp` — only called when built through `RagbitsApp.fastapi()`. |
| `lifespan` | Async context entered inside FastAPI startup in id order, exited in reverse. |
| `identity` | How this extension recognizes callers: its ordered identity providers, and optionally the user directory sharing reads (see [Browser authentication](../authentication-and-isolation/browser-authentication.md)). **At most one installed extension may set this** — provider precedence decides which credential authenticates a request, and the alphabetical ordering every other part uses is the wrong tiebreak for that, so two contributors is a boot error naming both. |

## Feature config is public

`GET /api/config` is unauthenticated — it is what the widget boots from before anyone signs in.
Each extension's `config()` is therefore evaluated **once at app build** and served from that
snapshot: only static capability data (enabled flags, vocabularies the server validates) belongs
there, never credentials or per-user state. An extension whose `config()` raises fails the boot
that can fix it, not every client's config request afterward.

## A read-only analytics extension

`rb2-analytics` declares no schema or turn hooks. It reads the core history tables in one bounded
snapshot, exposes one launcher-only router and announces that endpoint through `config()`.
A feature that only reads should keep writes out of its extension namespace; modules may read every
namespace but write only their own (@nb/adr/0025).

## Schema ownership

`sql_dir` files are idempotent declarations (`CREATE TABLE IF NOT EXISTS ...`), not migrations —
same convention as the core schema. The extension owns its tables for life, including
[retention and erasure](../conversation-history/retention-and-erasure.md) behavior for rows that
reference a deleted conversation.
