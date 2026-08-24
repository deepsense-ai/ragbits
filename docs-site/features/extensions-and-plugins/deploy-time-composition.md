# Deploy-time composition

The frontend bundle is **built from the installed extensions**, so the bundle and the server can
never disagree about which plugin UI exists. No JavaScript crosses the wire at runtime; the
build step is what crosses the language boundary — matching the trust model of
[serve extensions](serve-extensions.md), where installation is activation.

## `ragbits-ui`

The `rb2` distribution installs a `ragbits-ui` console script
(`packages/ragbits/src/rb2/ui_build.py`):

| Command | What it does |
| --- | --- |
| `ragbits-ui manifest` | Prints `{id: ui_dir}` for every installed extension that ships UI — the same entry-point discovery the server boots with, so the two cannot disagree. |
| `ragbits-ui build` | Composes and builds: generates the three files below in the host app, runs `npm run build`, and verifies the dist manifest. The app is the one the installed channel declares as its host app (`Channel.app_dir` — the web channel declares the copy its wheel carries, or a checkout's `frontend/apps/chat` found by walking up; `RAGBITS_UI_APP` overrides). `--app-dir` overrides the channel, `--channel` picks between several; a workspace without `node_modules` is staged to a writable copy and installed first; `--compose-only` writes the files without building. |

Generated into `frontend/apps/chat` (committed for the in-repo extension set, so a plain
`npm run build` produces the stock bundle):

- `ragbits-ui.plugins.json` — the composed set, `{id, path}` per extension;
- `src/plugins.gen.ts` — imports each extension's `ChatPlugin` and registers it;
- `src/plugins.gen.css` — Tailwind `@source` lines so extension UI classes reach the stylesheet.

The Vite build bakes **`ragbits-ui.json`** into the dist: the ids this bundle was composed with.

## The boot check

A server serving a built frontend (`set_frontend(...)` or `RAGBITS_FRONTEND_DIST`) verifies that
manifest against its resolved extensions at boot (`verify_ui_manifest`):

| Situation | Outcome |
| --- | --- |
| An enabled extension ships UI the dist doesn't bundle | **boot failure**, naming the fix (`ragbits-ui build`) |
| The dist bundles UI for extensions this server doesn't enable | fine — `ui.plugins` simply won't name them |
| The dist has no `ragbits-ui.json` at all | legacy dist — a warning, not a refusal |

This moves the old failure mode — a console warning in some user's browser, long after deploy —
to the one moment it is actionable. The browser keeps a last-resort once-per-name warning for an
unknown enabled name, but the manifest check makes that a should-never-happen.

## The bundle is a superset by design

`ragbits-ui build` composes every **installed** UI-shipping extension; each server enables only its
**resolved** set (`ui.plugins` is derived from the extensions in force, after `disable()` /
`RAGBITS_DISABLE_EXTENSIONS`). Consequences:

- disabling or re-enabling an extension never requires a rebuild;
- one bundle serves every deployment of an environment;
- a rebuild is needed only when the *installed* set gains a UI-shipping extension.

The [launcher](../launcher/serve-proxy-and-admin.md) hands the built dist down to each agent via
`RAGBITS_FRONTEND_DIST`; it does not run `ragbits-ui build` itself — the boot check is what makes a
stale dist loud.
