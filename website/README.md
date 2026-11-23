# ragbits v2 website

The public-facing site: a landing page, docs and tutorials, in deepsense.ai branding with the
pixel rabbit from `extensions/rb2-pets` as its mascot. Plain static HTML with no build step:
shared chrome, the rabbit sprites, code blocks and the on-this-page list come from
`assets/site.js`, and the styles from `assets/site.css`. The site is dark by default; the header
toggle switches to light.

The site wears one of two names, set in `assets/brand.js` (loaded synchronously on every page): `hostapp`
(the default for now, with the rabbit dressed as a sensei: headband, beard and black belt) or `ragbits`.
Append `?brand=ragbits` or `?brand=hostapp` to any URL to switch (it is remembered), or use the switch in
the footer. Text that carries the name is marked `data-brand-text`; blocks only one brand shows are
`.b-hostapp` / `.b-ragbits`.

After the hero come a quick start (the `install.sh` one-liner and `ragbits init`, beside a
video placeholder) and a gallery of the real screenshots in `assets/tour/`.

The landing page opens with a product tour: the rabbit walks through mock screens (chat, memory,
feedback, analytics, connections, Slack, the turn record), acting out the pets extension's moments
with their props. Each scene's beats and caption live in `SCENES` in `assets/site.js`; each screen's
own timeline is `data-on` / `data-type` / `data-count` attributes in `index.html`.

| Page | What it covers |
| --- | --- |
| `index.html` | Landing page |
| `docs.html` | Overview: the pieces, a turn end to end, the two histories, the six integration kinds |
| `tutorial-first-agent.html` | Tutorial: scaffold, run, brand and extend a first agent |
| `agents.html` | Setting up an agent on every supported SDK |
| `app-hooks.html` | The `RagbitsApp` reference: routers, mounts, epilogue and after-reply, console tools, app config |
| `subagents.html` | Delegating part of a turn to another agent |
| `conversation-record.html` | Turn lifecycle, failure and cancellation, limits, `RUN_ERROR` codes |
| `context-limits.html` | Compaction and what each SDK does at the context window |
| `channels.html` | The channels overview: web chat, embedding, Slack, writing a channel |
| `channel-slack.html`, `channel-mcp.html`, `channel-desktop.html` | One page per non-web channel |
| `embed.html` | Hosting the chat in a React product: install, every prop, cross-origin rules |
| `extensions.html` | Extensions overview: the catalog, the example app, and how to configure them in one place |
| `ext-<id>.html` | One page per shipped extension (23), all with the same six sections: use case, set it up, what people see, options, how it works, related |
| `evaluation.html` | Annotations, evaluations and simulations |
| `annotation-dimensions.html` | Defining annotation dimensions from the console |
| `analytics-datasets.html` | Showing an application's own data on the Analytics page |
| `tutorial-build-extension.html` | Tutorial: build and package an extension |
| `extension-reference.html` | Every extension part, hook and contract |
| `chat-plugins.html` | Chat plugins, the extension UI shell and the frontend build |
| `themes.html` | What a theme is, choosing one, writing one |
| `write-an-adapter.html` | Connecting a new agent SDK |
| `operate.html` | The launcher end to end: `ragbits up`, the daemon, what it hands the server |
| `operate-configure.html` | `ragbits.toml`, storage backends, the server's environment |
| `operate-rollouts.html` | Revisions, rollouts and execution providers |
| `operate-access.html` | Console roles, the remote CLI, service accounts, lock-out |
| `sign-in.html` | Password, Microsoft 365, generic OIDC, identity linking |
| `retention.html` | What is kept, deleting, erasing and the retention purge |
| `credential-screening.html` | Screening tool results and the event log, and what happens when the detector fails |
| `operate-health.html` | Probe and metrics routes |
| `cli.html` | Every `ragbits` command and the Python entry points |
| `skills.html` | The coding-agent skills in [`../skills`](../skills/README.md), and building an app from a description with `/init` |
| `samples/invoice-check/` | Three fictional documents (contract, invoice, amendment) and a walk-through for trying a built app |

The website also serves the installer (ADR 0277). `bin/serve_website.py` answers `/install.sh` with
`install.sh` here and `/init` with `init` (install, create a project, open Claude Code: ADR 0286),
its own origin written into each, and serves what the installer and `ragbits init` fetch
(`/cli/`, `/chat/`, `/wheels/`, `/simple/`, `/extensions.json`) from `dist/site/public`. Fill that with
`mise run site:build` (`bin/build_site.py`): this host's `ragbits` binary, every wheel and the chat UI.
The pages write the installer's address as `<site>`, and `assets/site.js` replaces it with the origin
they were loaded from.

Serve it with `bin/serve_website.py`, which serves `website/` at `/`, the repository's `skills/` at `/skills/` and the installer as above:

```sh
mise run website            # then open http://localhost:8400/
```

The screenshots on the extension pages, in `assets/tour/`, are taken from
[`examples/extension_tour`](../examples/extension_tour/README.md) by its `capture_screenshots.py`; rerun
it when the chat UI or the console changes.

Every snippet is checked against the code as it is. When an API a page shows changes, change the
page (and the matching skill) in the same pull request.

## Extension pages

The sidebar's *Extensions* category, the catalog's order and each page's Previous / Next come from
`EXT_GROUPS` in `assets/site.js`. Every other page's place in the sidebar is `NAV` in the same file, and its
Previous / Next links follow that order. To document a new extension, copy `ext-memory.html` to
`ext-<id>.html` (an underscore in the id becomes a hyphen), keep the six `<h2>` sections with their
ids (`use-case`, `set-it-up`, `what-people-see`, `options`, `how-it-works`, `related`), add the id to
`EXT_GROUPS`, and add a card to the catalog in `extensions.html`. Whether an extension works as
installed or needs configuring is said in a sentence under *Set it up*, not with a label.
