# ragbits v2 website

The public-facing site: a landing page, docs and tutorials, in deepsense.ai branding with the
pixel rabbit from `extensions/rb2-pets` as its mascot. Each page is one Markdown file in `pages/`,
built into static HTML by `bin/build_website.py` (see [Editing a page](#editing-a-page)). The sidebar,
header and footer, the rabbit sprites, code-block chrome and the on-this-page list come from
`assets/site.js`, and the styles from `assets/site.css`. The site is dark by default; the header
toggle switches to light.

The site's name is set once in `assets/brand.js` (loaded synchronously on every page); text that
carries it is marked `data-brand-text`.

The quick start shows how to run an offline agent alongside a terminal animation. A gallery
of screenshots from `assets/tour/` follows it.

The landing page opens with a product tour: the rabbit walks through mock screens (chat, memory,
feedback, analytics, connections, Slack, the turn record), acting out the pets extension's moments
with their props. Each scene's beats and caption live in `SCENES` in `assets/site.js`; each screen's
own timeline is `data-on` / `data-type` / `data-count` attributes in `pages/index.html`.

The table names each page by the URL it is served at; its source is `pages/<name>.md`
(`pages/index.html` for the landing page).

| Page | What it covers |
| --- | --- |
| `index.html` | Landing page |
| `docs.html` | Overview: the pieces, a turn end to end, the two histories, the six integration kinds |
| `tutorial-first-agent.html` | Tutorial: scaffold, run, brand and extend a first agent |
| `migration.html` | Serve a v1 ChatInterface or Agent on v2, check compatibility and cut over |
| `agents.html` | Setting up an agent on every supported SDK |
| `app-hooks.html` | The `RagbitsApp` reference: routers, mounts, epilogue and after-reply, console tools, app config |
| `subagents.html` | Delegating part of a turn to another agent |
| `conversation-record.html` | Turn lifecycle, failure and cancellation, limits, `RUN_ERROR` codes |
| `context-limits.html` | Compaction and what each SDK does at the context window |
| `recipes.html` | The list of recipes. The build adds a card for each |
| `recipe-<id>.html` | One page per recipe, built from [`../recipes/<id>/`](../recipes/README.md) and not from `pages/`. `recipe-<id>.md` is the version for coding agents |
| `channels.html` | The channels overview: web chat, embedding, Slack, writing a channel |
| `channel-slack.html`, `channel-mcp.html`, `channel-desktop.html` | One page per non-web channel |
| `embed.html` | Hosting the chat in a React product: install, every prop, cross-origin rules |
| `extensions.html` | Extensions overview: the catalog, the example app, and how to configure them in one place |
| `ext-<id>.html` | One page per shipped extension (23), all with the same six sections: use case, set it up, what people see, options, how it works, related |
| `evaluation.html` | Annotations, evaluations and simulations |
| `insights.html` | The Insights area: quality datasets, conversation ratings and module readiness |
| `annotation-dimensions.html` | Defining annotation dimensions from the console |
| `analytics-datasets.html` | Showing an application's own data on the Analytics page |
| `tutorial-build-extension.html` | Tutorial: build and package an extension |
| `extension-reference.html` | Every extension part, hook and contract |
| `chat-plugins.html` | Chat plugins, wheel modules, static builds and troubleshooting |
| `themes.html` | What a theme is, choosing one, writing one |
| `write-an-adapter.html` | Connecting a new agent SDK |
| `operate.html` | The launcher end to end: `ragbits up`, the daemon, what it hands the server |
| `operate-configure.html` | `ragbits.toml`, storage backends, the server's environment |
| `operate-rollouts.html` | Revisions, rollouts and execution providers |
| `operate-backup.html` | Back up and restore redb, SQLite and PostgreSQL deployments, rehearse upgrades and recover |
| `operate-access.html` | Console roles, the remote CLI, service accounts, lock-out |
| `sign-in.html` | Password, Microsoft 365, generic OIDC, identity linking |
| `retention.html` | What is kept, deleting, erasing and the retention purge |
| `credential-screening.html` | Screening tool results and the event log, and what happens when the detector fails |
| `operate-health.html` | Probe and metrics routes |
| `cli.html` | Every `ragbits` command and the Python entry points |
| `skills.html` | The coding-agent skills in [`../skills`](../skills/README.md), and building an app from a description with `/init` |
| `samples/invoice-check/` | Three fictional documents (contract, invoice, amendment) and a walk-through for trying a built app |

The website also serves the installer. `bin/serve_website.py` serves `/init` with the request
origin written into the script. It installs the CLI, chat and uv, creates a project and
can open a coding agent. Pass `bash -s -- --install-only` for just the tools.
The server provides the files the installer and `ragbits init` fetch
(`/cli/`, `/chat/`, `/wheels/`, `/simple/`, `/extensions.json`) from `dist/site/public`. Fill that with
`mise run site:build` (`bin/build_site.py`): this host's `ragbits` binary, every wheel and the chat UI.
The pages write the installer's address as `<site>`, and `assets/site.js` replaces it with the origin
they were loaded from.

Serve it with `bin/serve_website.py`, which builds the pages into `dist/website` and serves them at `/`
(rebuilding when a file under `website/` changes, so an edit shows on reload), the repository's
`skills/` at `/skills/` and the installer as above:

```sh
mise run website            # then open http://localhost:8400/
mise run website:build      # only build, into dist/website (what CI runs)
```

## Public releases

The [deployment workflow](../deploy/site/README.md) serves the current version at `/version`.
The release installer reads it once per invocation, downloads the launcher and chat from GitHub
Releases, and points new projects at a versioned package index linking to PyPI wheels.
The local server and self-contained builds use the artifacts described above.

## Build a self-contained static release

For Cloud Storage with Cloud CDN or Cloud Run, follow the [deployment guide](../deploy/site/README.md). For other static hosts,
use the `site` artifact from the Packages workflow for the same revision as the pages.
Unpack it into a fresh staging directory with `cli/`, `chat/`, `wheels/`, `simple/` and
`extensions.json` at its root. If building those artifacts locally, run `bin/build_site.py --strict`
first because it clears its output directory.

Set `STAGE` to that directory, `PUBLISHED_SHA` to the commit available in the public GitHub
repository and `PUBLIC_HTTPS_ORIGIN` to the site's HTTPS origin without a path. Run from the
repository root.

```sh
uv run --group website python bin/build_website.py --out "${STAGE:?}" \
  --source-ref "${PUBLISHED_SHA:?}" --dist-url "${PUBLIC_HTTPS_ORIGIN:?}"
```

Serve the combined directory at the origin root. The build copies the coding-agent skills,
points GitHub links at the selected revision and writes the origin into `/init`.
Without these flags, links use `main` and the installer still needs the development server
to fill in its origin. Run `uv run --group website pytest tests/test_website.py` to check
the build and a local install using fixture artifacts.

Before deploying the combined site, check the host and a sample wheel in the staging directory.

```sh
tar -xOf "$STAGE/chat/chat.tar.gz" ragbits-ui.json
uv run python -m zipfile -l "$STAGE"/wheels/rb2_feedback-*.whl | grep '/ui/dist/runtime/'
```

The chat manifest should declare `"runtimeApi": 1`. The feedback wheel should contain
`manifest.json` and `index.js`. Install from staging in a test project and follow the
[feedback walkthrough](pages/extensions.md#install). Confirm that the chat requests the
advertised script and any stylesheet under the project prefix. To check the console as well,
use the [tutorial wheel](pages/tutorial-build-extension.md), which supplies a launcher panel.

## Editing a page

A page is `pages/<name>.md`: a front-matter block, then Markdown. `layouts/doc.html` wraps it in the
shared skeleton and `layouts/head.html` is the one `<head>` every page gets.

````markdown
---
title: memory
head_title: memory · ragbits v2 extensions
eyebrow: Extension
lede: Long-term memory per person, encrypted at rest.
meta:
  - Package <code>rb2-memory</code>
---

## Set it up {#set-it-up}

Install it, then give it a `cipher`. See [Configure in one place](extensions.html#configure-in-one-place).

```python title="server.py"
app.use(memory(cipher=...))
```

| Option | What it does |
| --- | --- |
| `policy` | What gets remembered |

A paragraph with a class.
{: .uc }
````

- **Front matter** is `key: value` lines, not YAML: a value runs to the end of its line and may hold
  inline HTML. `title` is the `<h1>`; the browser title is `head_title`, or `<title> · ragbits v2`
  without one. `meta` (a list) is the row of facts under the lede and may be left out.
- **Code** is a fenced block. The language and an optional `title="file"` become the label
  `assets/site.js` draws; nothing inside is escaped by hand.
- **Tables, lists, links, `code`, bold** are Markdown. `{#id}` after a heading fixes its anchor (a
  heading without one gets its id from its text in the browser), and `{: .class }` on the line after
  a paragraph gives it a class.
- **Anything Markdown has no word for** — cards, notes, figures, steps, Previous / Next — stays HTML,
  written in place with a blank line before and after. Add `markdown="1"` to a `<div>` to write
  Markdown inside it.
- **Links** between pages are the served names (`extensions.html#anchor`), not the source files.
- `pages/index.html` is the landing page: the same front matter with `layout: landing`, and an HTML body.

The screenshots on the extension pages, in `assets/tour/`, are taken from
[`examples/extension_tour`](../examples/extension_tour/README.md) by its `capture_screenshots.py`; rerun
it when the chat UI or the console changes.

Every snippet is checked against the code as it is. When an API a page shows changes, change the
page (and the matching skill) in the same pull request.

## Extension pages

The sidebar's *Extensions* category, the catalog's order and each page's Previous / Next come from
`EXT_GROUPS` in `assets/site.js`. Every other page's place in the sidebar is `NAV` in the same file, and its
Previous / Next links follow that order. To document a new extension, copy `pages/ext-memory.md` to
`pages/ext-<id>.md` (an underscore in the id becomes a hyphen), keep the six `<h2>` sections with their
ids (`use-case`, `set-it-up`, `what-people-see`, `options`, `how-it-works`, `related`), add the id to
`EXT_GROUPS`, and add a card to the catalog in `pages/extensions.md`. Whether an extension works as
installed or needs configuring is said in a sentence under *Set it up*, not with a label.
