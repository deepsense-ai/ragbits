---
name: ragbits-install-extension
description: Find and install a ragbits v2 extension (package rb2-*) into an existing project — list the hosted catalog, uv add the package, configure it in app.configure, restart the server and check it loaded. Use when the user asks to add a feature (feedback, memory, sign-in, search, voice, a theme, a channel, an SDK adapter), asks what extensions exist, or when a ragbits_* import fails because the package is not installed.
---

# Install an extension

Ragbits v2 discovers installed `rb2-*` extensions at server startup. Their factories supply
defaults. Some need configuration or can be switched off by an operator. The packages are served by the
ragbits website the `ragbits` CLI was installed from, which `ragbits init` already named as the
project's package index.

## 1. Find the site

Open `pyproject.toml` and find the uv index named `ragbits`:

```toml
[[tool.uv.index]]
name = "ragbits"
url = "http://<website>/simple/"
```

The site is that `url` without `/simple/`. A project made inside a ragbits checkout has a
`[tool.uv.sources]` table instead, with a path entry per package: every package is already
resolvable, so skip to step 3 and list them with `ls "$RAGBITS_REPO"/extensions`.

No index and no sources (a project not made with `ragbits init`)? Use the site the CLI was installed
from, `cat ~/.local/share/ragbits/dist-url` (or `$RAGBITS_DIST_URL`), and add the index above with it.

## 2. Find the extension in the catalog

```sh
curl -fsSL <site>/extensions.json
```

Each entry has `name` (the distribution), `module` (what you import), `kind` (`extension`,
`adapter`, `channel`, `provider` or `core`), `version` and a one-line `description`. Pick by
description; when two fit, ask the user which they want.

## 3. Install

```sh
uv add rb2-feedback            # one feature
uv add rb2-auth rb2-auth-google   # a feature and its provider together
```

Never `pip install` into the project, and never copy an extension's source into it.

## 4. Configure — only if it needs it

- A **zero-config** extension (feedback, bugreports, search, pets, a theme…) is on once installed.
  Nothing to write.
- One that **needs configuration** (memory needs a cipher, connections need connections, auth needs
  providers) is inert until listed in `app.configure([...])`. In a project `ragbits init` made, that is
  a file `extensions/<id>.py` binding `extension = <factory>(...)`; `server.py` loads every file in
  `extensions/` with `rb2.load_extensions(extensions)`. Elsewhere it is the `app.configure([...])`
  list in the main file (usually `server.py`).

The `ragbits-extensions` skill has each extension's factory and arguments; load it for step 4.
An adapter is not configured here: register the agent as `ragbits-agent-setup` shows. A channel
is added with `app.add_channel(...)` (`ragbits-channels`).

Settings an extension reads from the environment (API keys, OAuth client ids) go in `.env`, with a
commented line in `.env.example` so the next person knows they exist. Never commit `.env`.

## 5. Restart and verify

Under a running launcher, run `ragbits stop && ragbits start` from the project directory.
For a standalone server, restart its process. Reload the chat and inspect `GET /api/config` in
the browser's Network tab, keeping the project's URL prefix and authenticated session.

For a web surface, check `ui.plugins` for the ID. An entry in `ui.modules` tells the stock chat to
load the script and any CSS from the same origin. A compatible wheel and stock chat need no
frontend rebuild. If the ID has no module, check for a static registration or missing wheel
assets. A host that supports wheel modules declares `"runtimeApi": 1` in `ragbits-ui.json`.

For an extension with `Console(panel=...)`, reload **Configuration → Plugins** in the launcher
with `admin:features:read`. A panel is optional and independent of the chat plugin.

The extension's id is a key under `features` when it is on. Missing means it is not installed in
this environment or was removed with `disabled("<id>")` / `RAGBITS_DISABLE_EXTENSIONS`;
`{"enabled": false}` means it is installed but inert (step 4) or switched off by an operator. A boot error naming the extension is a configuration error: read
`ragbits logs` and fix the factory call.

## Removing one

`uv remove rb2-<name>`, delete its `extensions/<id>.py` (or its entry in `app.configure([...])`),
restart. To keep it installed but off in this app, bind `extension = rb2.disabled("<id>")` (or list
`disabled("<id>")`) instead.
