---
title: Run a project
eyebrow: Operate
lede: Install the <code>ragbits</code> launcher, start a project behind it, open the chat and the operator console, and keep it running in the background.
---

## What the launcher is

The launcher is the `ragbits` CLI, one Rust binary. It runs one **project** (the directory that holds your `server.py`) per deployment. It starts the project's Python server as a child process, proxies it at the root of one port, and serves the operator console at `/admin/` on the same port. A second project is a second deployment, started from its own directory.

Everything the launcher writes lands in the **deployment home**: `.ragbits/` in the project directory, or the directory `RAGBITS_HOME` names. It holds logs, pid files, the database and your CLI sessions. It is state, not configuration, so keep it out of version control.

## Install {#install}

For guided project creation, use `curl -fsSL <site>/init | bash` and choose the coding agent, framework and app model separately. For an upgrade or a manual project setup, install just the tools with the same script.

```bash
curl -fsSL <site>/init | bash -s -- --install-only
```

The installer puts the `ragbits` binary in `~/.local/bin` (`RAGBITS_INSTALL_DIR` names another directory), unpacks the prebuilt chat UI into `~/.local/share/ragbits/chat`, and installs `uv` when it is missing. It supports Linux and macOS on x86_64 and arm64. On Windows, run the commands inside WSL. The installer needs `curl`, `tar` and `uname`. If it reports that the install directory is missing from your PATH, run the export it prints. For the default location, use `export PATH="$HOME/.local/bin:$PATH"`.

The CLI and Python packages are installed separately. To create a new project with `rb2` and `rb2-adapters-pydantic`, run `ragbits init --name helpdesk --framework pydantic_ai`. For an offline first turn, add `PYDANTIC_AI_MODEL=test` to `helpdesk/.env`. To use the default OpenAI model instead, set `OPENAI_API_KEY` there and leave the model override commented out.

### What the installer does {#installer}

To read the script before you run it, save it first. The steps are all in this one file, except what uv's own installer and the downloaded `ragbits` binary do.

```bash
curl -fsSL <site>/init -o ragbits-init.sh
less ragbits-init.sh
bash ragbits-init.sh --install-only
```

It never calls `sudo`, and it lists what it will install before it writes anything. With `--install-only` it installs the tools and stops. Without the flag it also creates a project in the current directory, or in the one you choose, and downloads the project's Python packages. At a terminal it then opens a coding agent. The drawn menu asks which one. With `RAGBITS_INIT_PLAIN=1`, or in a terminal that cannot show the menu, it opens the first it finds of Claude Code (if signed in), Codex and pi, without asking. `RAGBITS_INIT_NO_AGENT=1` prevents that.

| Path | Written when |
| --- | --- |
| `~/.local/bin/ragbits` | Always, replacing an earlier one. `RAGBITS_INSTALL_DIR` names another directory. |
| `~/.local/share/ragbits/` | Always. `chat/` is the chat UI, replaced on each run, and `dist-url` records the release site. `XDG_DATA_HOME` replaces `~/.local/share`. |
| `~/.local/bin/uv`, `~/.local/bin/uvx`, `~/.config/uv/uv-receipt.json` | `uv` is missing. The script downloads and runs [uv's installer](https://docs.astral.sh/uv/reference/installer/), which picks these paths. It uses `XDG_BIN_HOME`, then `$XDG_DATA_HOME/../bin`, for the programs and `XDG_CONFIG_HOME` for the receipt when they are set. |
| `.profile`, `.bashrc`, `.bash_profile`, `.bash_login`, `.zshrc` or `.zshenv`, `~/.config/fish/conf.d/uv.env.fish`, and `env` and `env.fish` beside `uv` | uv's installer ran and its directory was not on your PATH. It adds a line that loads `env` to the shell files you have, and creates `.profile`, `.zshrc` and the fish file if they are missing. The script puts `~/.local/bin` on its own PATH first, so this normally happens only when `XDG_BIN_HOME` or `XDG_DATA_HOME` is set. |
| The project directory | Without `--install-only`. A new project gets its source files, `.env`, `.ragbits/`, `.venv/`, `uv.lock`, `CLAUDE.md`, `AGENTS.md`, and skills under `.claude/`, `.agents/` and `.pi/`. In an existing project only the guidance, the skills and a missing `.claude/settings.json` are written. That settings file lets Claude Code edit files and run `uv` and `ragbits` commands in the project without asking. |
| `~/.cache/uv`, `~/.local/share/uv` | A project was created. uv caches the packages, and downloads Python if you have no suitable version. |

The script downloads to a temporary directory and deletes it. Two variables limit what happens with uv:

- `UV_NO_MODIFY_PATH=1` stops uv's installer from editing shell files.
- `RAGBITS_NO_UV=1` skips uv's installer. Creating a project then needs a `uv` you installed yourself.

Set them for `bash`, not for `curl`: `curl -fsSL <site>/init | UV_NO_MODIFY_PATH=1 bash -s -- --install-only`.

### How downloads are checked {#checksums}

The script asks `<site>/version` for the current release, downloads the CLI and the chat UI from [GitHub Releases](https://github.com/deepsense-ai/ragbits/releases), and compares their SHA-256 with `<site>/versions/v<version>/SHA256SUMS`. On a mismatch it stops before it replaces anything. A new project's lockfile pins the SHA-256 of every Python package.

[Recipes](cli.html#recipes) are downloaded too, from `<site>/recipes/v1/`, because they are published between releases. The script shows the ones in `recipes.txt` that fit the release. `ragbits init --recipes` reads `index.json`, downloads each recipe you picked and compares its SHA-256 with the one in the index. A recipe is code that becomes part of your project, so read `recipes/` before you run it.

These checksums find a damaged or incomplete download, and a recipe file changed without its index. They do not protect you from someone who controls the site: the index, the checksums and the script come from the same place, over HTTPS. Existing projects are not touched when a recipe is changed or withdrawn, so a fix does not reach them either.

This catches a corrupted download, and a release file changed on GitHub after the site published its checksum. It does not protect you if this site is compromised, because the script and the checksums both come from there, or if a release was malicious when it was published. The files carry no publisher signature, and the macOS binaries are not notarized. uv's installer is outside this check: it is fetched from `astral.sh` over HTTPS, and verifies its own download only where `sha256sum` exists.

### Install by hand {#manual-install}

This does the same as `--install-only` without running the script. Install [uv](https://docs.astral.sh/uv/getting-started/installation/) yourself first. Set `platform` to `macos-aarch64`, `macos-x86_64`, `linux-aarch64` or `linux-x86_64`, then run this in an empty directory. On Linux, use `sha256sum` in place of `shasum -a 256`.

```bash
version=$(curl -fsSL <site>/version)
platform=macos-aarch64
release="https://github.com/deepsense-ai/ragbits/releases/download/v$version"
curl -fsSLO "$release/ragbits-$platform"
curl -fsSLO "$release/chat.tar.gz"
curl -fsSLO "$release/SHA256SUMS"
grep -E " (ragbits-$platform|chat.tar.gz)$" SHA256SUMS | shasum -a 256 -c -
```

Continue only if both files report `OK`. For a second source, compare the hashes with `<site>/versions/v<version>/SHA256SUMS`.

```bash
mkdir -p ~/.local/bin ~/.local/share/ragbits
install -m 755 "ragbits-$platform" ~/.local/bin/ragbits
rm -rf ~/.local/share/ragbits/chat
mkdir ~/.local/share/ragbits/chat
tar -xzf chat.tar.gz -C ~/.local/share/ragbits/chat
echo "<site>/versions/v$version" > ~/.local/share/ragbits/dist-url
```

The last file tells `ragbits init` where to find the matching Python packages. If `ragbits` is not found, add `~/.local/bin` to your PATH.

### Uninstall {#uninstall}

Run `ragbits down` in each project that runs in the background, then remove the CLI and the chat UI. If you set `RAGBITS_INSTALL_DIR` or the `XDG_` variables above, adjust the paths here and below.

```bash
rm -f ~/.local/bin/ragbits
rm -rf ~/.local/share/ragbits
```

Your projects stay. Each one, with its conversations and accounts in `.ragbits/`, goes when you delete its directory.

Other tools may use uv, so remove it only if nothing else needs it. The first line empties its cache, and the second deletes the Python versions and tools it installed, including those that other projects use.

```bash
uv cache clean
rm -rf "$(uv python dir)" "$(uv tool dir)"
rm -f ~/.local/bin/uv ~/.local/bin/uvx ~/.config/uv/uv-receipt.json
```

If uv's installer edited your shell files, also delete the line ending in `/env"` from each, and `~/.config/fish/conf.d/uv.env.fish`. Then delete `env` and `env.fish` beside `uv`, unless another tool's installer uses them.

### Upgrade an existing deployment for extension UIs {#extension-upgrades}

The project’s Python server, the chat files and the launcher binary can come from different releases. Update all three once to versions that support runtime loading.

1. For a local install, stop the foreground launcher with Ctrl+C or the daemon with `ragbits down`. Rerun the [installer](#install) from your release site to replace the CLI and stock chat. Start a new launcher process after upgrading. Restarting only the Python server leaves the old console running.
2. Update the project’s `rb2` dependency and extension wheels to compatible versions from the same release. Check the project’s version pins and lockfile. Run `uv sync` after updating them.
3. Check the chat directory the project actually serves. The launcher checks `RAGBITS_FRONTEND_DIST` first, then a built checkout at `channels/web/apps/chat/dist`, then the installed chat under `${XDG_DATA_HOME:-$HOME/.local/share}/ragbits/chat`. A custom path must contain a working build. Look for `"runtimeApi": 1` in its `ragbits-ui.json`. Replace an old build with one that includes the loader. Editing the manifest alone cannot add it.
4. Run `ragbits up` and reload the chat and console. In **Configuration → Plugins**, an operator with `admin:features:read` can expand panels supplied by enabled extensions. Switching a feature flag requires `admin:features:manage`.

For subsequent [wheel installations](extensions.html#install), restart the project server and reload the pages. If the project runs in an immutable image, redeploy the image with the new wheel. You can reuse the compatible chat build and launcher binary.

## Start a project

```bash
cd helpdesk
ragbits up
```

`ragbits` with no subcommand does the same. This is what happens, in order:

1. **It finds the project.** The project directory is the working directory or its nearest ancestor that holds `.ragbits/`, `ragbits.toml`, `pyproject.toml`, `server.py`, `Cargo.toml` or `.git`, so every command works from a subdirectory.
2. **It reads the configuration.** A directory with a `server.py` needs none: every setting has a default. An unnamed project is named after `pyproject.toml`'s `[project] name`, else after the directory, folded into lowercase letters, digits and hyphens (`internal_rag` becomes `internal-rag`). See [Configure a deployment](operate-configure.html).
3. **It claims its port.** The launcher binds `127.0.0.1:8000` before it starts anything, so a port clash fails with no process left behind.
4. **It starts the server.** It runs `uv run server.py` in the project directory, in a process group of its own, with stdout and stderr appended to `.ragbits/state/agents/<name>.log`. The server is told to listen on port 8101.
5. **It waits for an answer.** It polls the server's `/health` for up to 30 seconds. A server that exits or never answers is reported with the path of its log. The launcher keeps running either way, so the console stays reachable.
6. **It prints the links** and echoes the project's log into the terminal from then on.

```text
  chat      http://localhost:8000/
  console   http://localhost:8000/admin/
  log       /home/you/helpdesk/.ragbits/state/agents/helpdesk.log
```

In a directory with no `server.py` and no `[project]` configuration there is nothing to start, and `ragbits up` refuses with a message that says so.

### The project's .env

When the project directory has a `.env`, the launcher reads it on every start and adds each `KEY=VALUE` line to the server's environment. Blank lines and `#` comments are skipped, surrounding quotes are removed, and nothing is interpolated. Three names are refused in the file because the launcher decides where the server listens: `PORT`, `AGUI_PORT` and `AGUI_UDS`.

`ragbits init` creates `.env` from `.env.example` unless one already exists. Edit `.env` directly and restart the server after changes. The generated configuration names this file explicitly, so if you delete it, restore it from `.env.example` before starting. The template sets `RAGBITS_AUTH_DISABLED=1` for local development only. Remove it before deploying to other users.

### Ports

| Port | What listens | Change it with |
| --- | --- | --- |
| `8000` | The launcher: the chat, the console and every API. The only port a browser uses. | `[server] port`, or `RAGBITS_PORT` in the shell |
| `8101` | The project's server, reached only through the proxy. | `[project] port`, or `RAGBITS_PROJECT_PORT` in the shell |

Give each deployment on a shared machine its own pair. On loopback the launcher publishes `http://localhost:8000`; a browser that opens `127.0.0.1` is redirected there, so its cookies live under one host name.

## First run: create the owner

A fresh deployment has no console account. Until the first one is created, every start logs a one-time link:

```text
Create the application owner (expires in 30 minutes): http://localhost:8000/ragbits/setup?token=...
```

Open it to create the first account, the owner. Each start issues a new link and invalidates the previous unused one. A link that expired or was already used answers `410`. Under `ragbits up -d` the line is in `.ragbits/state/server.log`. Accounts, roles and other ways to sign in are on [Operator access](operate-access.html).

## The console

The console at `/admin/` is this one project's console. Its sidebar lists a page when the project has the extension behind it turned on and your console role holds the page's permission.

| Group | Pages |
| --- | --- |
| **Project** | Overview, Conversations, Reports, Vector store, Workflows, Tools, Sub-agents |
| **Insights** | Analytics, Evaluations, Experiments, Simulations |
| **Configuration** | Channels, Annotation dimensions, Pets, App config, Plugins |
| **Access** | Users, Service accounts, Roles &amp; permissions |

## Operate it from a second terminal

Run these commands in the project directory. Local status and logs work without signing in. Starting or stopping the project through the console API requires a session.

```bash
ragbits status --json     # launcher and project states, including the live ports
ragbits login --local     # sign in with a console account for start and stop
ragbits logs -f           # the project's log, read from the file; works with the launcher stopped
ragbits stop              # stop the server, keep the launcher and the console up
ragbits start
```

The state is `healthy` (the process the launcher started answers `/health`), `starting` (running, not answering yet) or `stopped`. With no launcher running, `ragbits status` prints `unknown`. A server that somebody else started on the same port is never adopted and reads as `stopped`. Every command and flag is in the [CLI reference](cli.html).

<div class="note warn"><span class="glyph">!</span><p>The launcher does not restart a crashed server. It shows as <code>stopped</code>, and its log says why. Bring it back with <code>ragbits start</code>.</p></div>

## Stop it

Press ctrl-c in the terminal that runs `ragbits up`. The launcher shuts its listener down, sends SIGTERM to the server's process group, and sends SIGKILL to whatever is still alive after 5 seconds. The same teardown runs when the launcher receives SIGTERM, so a service manager can run plain `ragbits up` and stop it the usual way.

## Run it in the background

```bash
ragbits up -d      # or --daemon
ragbits status
ragbits down
```

`ragbits up -d` starts the launcher in the background and prints its PID, address, log path and project state. Repeating it keeps the same daemon. If the project exits during startup, the command fails and leaves the console running for diagnosis. Use `ragbits logs` to see the project's output.

For a script that needs a healthy project, run `ragbits up -d --wait --timeout 60`. If startup fails or times out, the command stops the daemon it just started. A daemon already running when the command began stays up. Use `ragbits restart --wait` to apply a configuration edit, including a change to the launcher's port. A deployment with `autostart = false` should use plain `ragbits up -d` to start only its console.

| File under `.ragbits/` | What it holds |
| --- | --- |
| `state/server.json` | Private launcher record, including the process start time, bound port and startup state. |
| `state/server.pid` | The daemon's numeric PID for compatibility with local tools. |
| `state/server.lock`, `state/command.lock` | Ownership and command locks. The operating system releases each lock when its holder exits. |
| `state/server.log` | The launcher's own output when it runs as a daemon. |
| `state/agents/<name>.log` | The project server's stdout and stderr, appended across restarts. |
| `state/agents/<name>.pid` | The server's process group leader and the launcher that started it, each with the start time the kernel reports for it. Removed on a clean stop. |
| `credentials.toml` | Your CLI sessions, readable by the owner only. |

`ragbits down` requests shutdown of this particular daemon, even during startup, and waits up to 30 seconds for exit. It succeeds if already stopped and reports incomplete shutdown as an error. Local project process groups receive SIGTERM and then SIGKILL if needed. A remote execution provider owns its workloads and can keep them running after the launcher exits.

The next `ragbits up`, on Linux and macOS alike, finds the leftover process group through its pid file and stops it before checking the project's port and starting a new one. It does so only when the launcher that started the group is gone and the group's leader is still the process it recorded. A group it cannot verify is left running, and the warning says how to stop it.

## What the server process receives

The server inherits the launcher's environment, then receives these, later rows over earlier ones:

| Order | Variables | Meaning |
| --- | --- | --- |
| 1 | `PORT`, `AGUI_PORT`, or `AGUI_UDS` for a socket | Where to listen. Neither `.env` nor `[project] env` may set them. |
| 1 | `BASE_URL` | The address a browser reaches the project at: `[server] public_url`, else `http://localhost:8000`. |
| 1 | `RAGBITS_CONSOLE_URL` | The console's address, for the chat's *Admin console* link. |
| 1 | `RAGBITS_STATE_DIR` | A private directory for this instance, `.ragbits/state/agents/<name>/`. |
| 1 | `RAGBITS_FRONTEND_DIST` | The built chat UI, when one is installed. The server does not read it by itself: a scaffolded `server.py` reads it through `config.server.frontend_dist` and passes it to `WebChannel().set_frontend(...)`. |
| 1 | `AGUI_ALLOWED_ORIGINS` | Set to the launcher's own origin, and only when the project is reached at a non-local address. |
| 1 | `RAGBITS_DB_BACKEND` and the other storage variables | Which database the server opens. See [storage](operate-configure.html#storage). |
| 2 | The lines of `.env` | Your overrides and secrets. They may replace any row above except the first. |
| 3 | `[project] env` | Variables the deployment declares in its configuration. |
| 4 | `RAGBITS_LAUNCHER`, `RAGBITS_INSTANCE_ID`, `RAGBITS_REVISION`, `RAGBITS_REPLICA`, `RAGBITS_LAUNCHER_PUBLIC_KEY`, `RAGBITS_LAUNCHER_URL`, `RAGBITS_PROJECT_TOKEN` | Facts about the deployment, set last so nothing can replace them: a launcher supervises this process, which instance it is, the key it verifies launcher calls against, and where it reads its own configuration from the launcher. |

## What the proxy guarantees

- Every path the launcher does not own reaches the project at the same path. The launcher keeps `/admin/`, `/ragbits/*` and its own console API paths under `/api/` (such as `/api/agents`, `/api/login` and `/api/session`). Those never fall through to the project.
- Request and response bodies stream in both directions and are never buffered. Server-sent events arrive as the server writes them, and a file download does not pass through the launcher's memory.
- A client that disconnects cancels the turn: the proxy drops the upstream connection and the server's cancellation runs.
- Hop-by-hop headers are removed and the rest pass through. The console's cookies are stripped from requests to the project, and a project response cannot set them.
- Browser sign-in is the launcher's. It attaches a signed statement of who is signed in to each proxied request and removes any copy the client sent. See [Sign-in providers](sign-in.html).
- Every proxied response carries `x-ragbits-revision` and `x-ragbits-instance`, naming what served it. While the server is stopped, project paths answer `404`. A running server that cannot be reached answers `502`.

## Loopback and public binds {#loopback-and-public-binds}

The launcher binds `127.0.0.1` by default. Even there a connection is not a credential: the console and the CLI sign in with an account. To bind any other address, the configuration must state the following, and the launcher refuses to start until it does:

```toml title="ragbits.toml"
[server]
bind = "0.0.0.0"
public_url = "https://helpdesk.acme.dev"   # the address browsers use

[server.admin_auth]                         # the authenticating proxy in front of the launcher
plugin = "proxy_headers"
trusted_proxies = ["10.0.0.0/8"]

[execution]                                 # budgets, required off loopback
max_runtimes = 4
max_active_turns = 8
```

- `public_url` becomes the project's `BASE_URL`, so links and OAuth callbacks stop pointing at loopback.
- `[server.admin_auth]` names the proxy whose identity headers the launcher accepts. [Operator access](operate-access.html) covers it.
- `max_runtimes` and `max_active_turns` bound how much runs at once. [Revisions, rollouts and execution providers](operate-rollouts.html) covers the `[execution]` table.
- With PostgreSQL storage, `[storage] pool_size` must be stated too.

The launcher speaks plain HTTP. Terminate TLS at the proxy in front of it.

<div class="note warn"><span class="glyph">!</span><p>A scaffolded <code>.env.example</code> sets <code>RAGBITS_AUTH_DISABLED=1</code>, which answers every request as one synthetic user. Remove the line before a public deployment. With a non-localhost <code>http://</code> <code>BASE_URL</code> the server refuses to boot while it is set.</p></div>

## Without the launcher

```bash
uv run server.py
```

`app.run()` serves the same app on `AGUI_HOST` and `AGUI_PORT` (`127.0.0.1:8100` by default), with its database in `./.ragbits/ragbits.redb`, created on first run. This is enough to develop an agent or call `POST /agui` from a script. What it leaves out is what the launcher adds:

- There is no console and no supervision.
- Nothing signs a browser in. Protected routes answer `401` unless you set `RAGBITS_AUTH_DISABLED=1` for local development, or the app installs an identity extension such as [auth](ext-auth.html).
- The chat UI is served only when `RAGBITS_FRONTEND_DIST` points at a built one and the main file passes it to the web channel. Otherwise the server is headless.

Every variable the server reads is listed in [Configure a deployment](operate-configure.html#server-environment).

<div class="next">
  <a href="write-an-adapter.html"><small>Previous</small>Write an adapter</a>
  <a class="fwd" href="operate-configure.html"><small>Next</small>Configure a deployment →</a>
</div>
