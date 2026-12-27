---
title: CLI reference
eyebrow: Reference
lede: Every <code>ragbits</code> command and flag, grouped by what you use it for, followed by the Python-side commands an operator runs.
---

## How a command finds its deployment

`ragbits` is the launcher binary, installed with `curl -fsSL <site>/init | bash -s -- --install-only`. The [installer](operate.html#install) supports Linux and macOS on x86_64 and arm64. On Windows, run it inside WSL. Each launcher serves one project. Commands act on the project in the working directory or its nearest ancestor that holds `.ragbits/`, `ragbits.toml`, `pyproject.toml`, `server.py`, `Cargo.toml` or `.git`, and keep their state in `.ragbits/` there. [Run a project](operate.html) is the walkthrough, and [Configure a deployment](operate-configure.html) lists the settings.

`ragbits` with no command is `ragbits up`. `ragbits --help` and `ragbits <command> --help` print usage, and `ragbits --version` prints the version.

## Project

| Command | Flags | What it does |
| --- | --- | --- |
| `ragbits init`<br>alias `ragbits new` | `--name <NAME>`<br>`--framework <ID>`<br>`--dir <DIR>`<br>`--extensions <LIST>`<br>`--recipes <LIST>` | Creates a sample project: files from templates, the coding-agent skills, `uv sync` and a `.ragbits/config.toml`. With no flags it asks its questions interactively. With `--name` and `--framework` (`pydantic_ai`, `claude_agent` or `openai_agents`) it runs without prompts; both are required together. `--dir` defaults to `./<NAME>`. `--extensions` is a comma-separated list from `feedback`, `search`, `shares`, `bugreports`, `onboarding`. `--recipes` is a comma-separated list of [recipes](#recipes). |
| `ragbits dev` | `--tool <TOOL>` | Refreshes the skills in the project directory and opens a coding agent there with a starting prompt. `--tool` is `claude`, `codex` or `pi`. The default is the first one found on `PATH`. |
| `ragbits skills` | `--path <DIR>`<br>`--tool <TOOL>` | Adds the [agent skills](skills.html) and the guidance block in `CLAUDE.md` or `AGENTS.md` to an existing project. `--path` defaults to the working directory. `--tool` is `claude`, `codex`, `pi` or `all` (the default). |

```bash
ragbits init                                                   # the wizard
ragbits init --name helpdesk --framework pydantic_ai --extensions feedback,shares
cd helpdesk && ragbits dev --tool claude
ragbits skills --path ../another-project --tool codex
```

### Site installer {#installer}

Run `curl -fsSL <site>/init | bash` for [guided setup](skills.html#build). To install or update just the CLI, chat and uv, use `curl -fsSL <site>/init | bash -s -- --install-only`. In an existing project, guided setup refreshes skills and preserves the framework, model and project files.

| Setting | Effect |
| --- | --- |
| `RAGBITS_INIT_DIR`, `RAGBITS_INIT_NAME` | Choose the project directory and name. The name defaults to the directory name. |
| `RAGBITS_INIT_TOOL` | Open `claude`, `codex` or `pi` after setup. Use `none` or `RAGBITS_INIT_NO_AGENT=1` to skip. |
| `RAGBITS_INIT_FRAMEWORK` | Choose `pydantic_ai`, `openai_agents` or `claude_agent`. |
| `RAGBITS_INIT_MODEL` | Set the app model in a new `.env`. Pydantic AI takes `openai:<id>`, `anthropic:<id>` or `test`. The other SDKs take a bare model ID or supported alias. |
| `RAGBITS_INIT_RECIPES` | Skip the recipe screen and start from a comma-separated list of recipes. Each must support the chosen framework. Set an empty value for none. No screen is shown when the site offers no recipe for the release. |
| `RAGBITS_INIT_EXTENSIONS` | Skip the optional screen with a comma-separated list such as `search,feedback`. Choose from `search`, `shares`, `feedback`, `bugreports` and `onboarding`. This uses the launcher templates' defaults. Set an empty value to skip all five. |
| `RAGBITS_INIT_PLAIN=1` | Skip menus. The SDK defaults to Pydantic AI unless Claude Code is signed in and neither a model nor a provider key is set. An omitted model uses the project's framework default. |
| `RAGBITS_INSTALL_DIR`, `XDG_DATA_HOME`, `RAGBITS_NO_UV=1` | Set the binary directory, change the data root or skip installing uv. Project creation requires uv. |

For a scripted offline project in an empty directory, pass the settings to Bash.

```bash
curl -fsSL <site>/init | RAGBITS_INIT_PLAIN=1 RAGBITS_INIT_NO_AGENT=1 \
  RAGBITS_INIT_FRAMEWORK=pydantic_ai RAGBITS_INIT_MODEL=test bash
ragbits up
```

`ragbits init` writes the project's `.env` from `.env.example`, and for Claude Code a `.claude/settings.json` that accepts edits and allows `uv` and `ragbits` commands; an existing file of either name is kept. For a first Pydantic AI turn, add `PYDANTIC_AI_MODEL=test` to `.env` for an offline reply or set `OPENAI_API_KEY` for the default model. Remove the generated `RAGBITS_AUTH_DISABLED=1` before exposing the app to others.

`ragbits init` refuses a directory that already has a `pyproject.toml` or a `server.py`. It takes its Python packages from the site the installer came from; `RAGBITS_DIST_URL` names another site. [Tutorial: your first agent](tutorial-first-agent.html) walks through what it creates.

### Recipes {#recipes}

A recipe adds one ability to a new project, such as reading attached PDFs or answering from an FAQ. Pick them in the installer, in the wizard or with `--recipes`, which needs `--name` and `--framework`:

```bash
ragbits init --name helpdesk --framework pydantic_ai --recipes chat-with-pdfs,help-centre
```

Each recipe becomes a module in the project's `recipes/`, which you can edit like the rest of your code. An unknown id prints the recipes on offer. A recipe that does not support the framework or needs a newer Ragbits is refused, and then no project is written. [Recipes](recipes.html) lists them, with a page for each.

Recipes are published between releases, so `ragbits init` downloads them from `<site>/recipes/v1` and [checks them](operate.html#checksums). `RAGBITS_RECIPES_URL` replaces that whole address: use HTTPS, or HTTP on this machine. Redirects are not followed. In a ragbits source checkout they come from its `recipes/` directory instead. With `--name` and `--framework` but no `--recipes`, nothing is downloaded for recipes.

## Running

| Command | Flags | What it does |
| --- | --- | --- |
| `ragbits up` | `-d`, `--daemon`<br>`--wait`<br>`--timeout <SECONDS>` | Starts the launcher and its project. Foreground mode echoes project logs. With `-d`, starts in the background or reports the existing daemon. Add `--wait` to require a healthy project. |
| `ragbits down` |  | Stops the background launcher and its local processes. Succeeds if already stopped. Stop a foreground launcher with Ctrl-C. |
| `ragbits restart` | `--wait`<br>`--timeout <SECONDS>` | Stops the background launcher and starts it with the current configuration. Starts it if absent. |
| `ragbits status` | `--json`<br><code>--remote [NAME&#124;URL]</code> | Prints the launcher state and the project's name, framework, port, state, URL and path. Local status works without signing in. |
| `ragbits start`<br>`ragbits stop` | <code>--remote [NAME&#124;URL]</code> | Starts or stops the project's server through the running launcher. The launcher and the console stay up. |
| `ragbits logs` | `-f`, `--follow`<br>`--tail <N>`<br><code>--remote [NAME&#124;URL]</code> | Prints the last lines of the project's log, 200 by default, and keeps printing new ones with `-f`. Locally it reads the log file, so it works with the launcher stopped. |

```bash
ragbits up -d --wait --timeout 60
ragbits status --json
ragbits logs --tail 50
ragbits restart --wait            # reload launcher configuration and project
ragbits login --local             # for the project controls below
ragbits stop && ragbits start      # restart the server, keep the launcher
ragbits down
```

- `--wait` requires `up -d` or `restart`. Its timeout is a positive number of seconds and defaults to the provider's startup budget plus 15 seconds (45 seconds locally). A failed wait stops the daemon started by this invocation. An existing daemon stays up. Remote workloads have their own lifetime.
- Local `status --json` returns `launcher` (`starting`, `running` or `stopped`), `pid`, `port` and `project`. The latter contains `name`, `framework`, `port`, `path`, `chat_url` and `state` (`healthy`, `starting`, `degraded`, `stopped` or `unknown`). The PID and project can be null. Remote JSON follows the authenticated `GET /api/agents` response.
- With the local provider, `--wait` checks every configured instance, including revisions with zero traffic. If one exits while another still runs, `status` reports `degraded` and the wait fails. Plain `up -d` reports a failed autostart and leaves the console running for diagnosis.
- Local `status` and `down` follow the running launcher even while you edit the configuration file. If you change the launcher port, `restart` checks whether it can bind the new port before stopping the old daemon. A later startup failure can still leave the project offline.
- Shutdown gives active HTTP requests up to five seconds to finish. After a launcher crash, `down` and the next `up` can reclaim a local process group when the recorded launcher and group leader match the process information held by the operating system. If the leader has gone, inspect any surviving workers before stopping them manually.
- `start`, `stop`, `schema` and `users` call the running launcher and need a console session. Without one they fail with a message that names the fix: `ragbits login --local`.
- `ragbits logs` reads `.ragbits/state/agents/<name>.log`. A project with revisions writes one log per instance, `<name>--<revision>-<replica>.log` in the same directory, and `ragbits logs` does not read those. Open the files directly.

## Access

| Command | Flags | What it does |
| --- | --- | --- |
| `ragbits login [REMOTE]` | `--local`<br>`--subject <SUBJECT>` | With `--local`, signs in to the launcher on this machine with a console account. `--subject` names the account, otherwise it is prompted. The password comes from `RAGBITS_CONSOLE_PASSWORD` or a prompt, never from a flag. Without `--local`, signs in to a remote launcher with an OAuth device code; `REMOTE` defaults to `RAGBITS_REMOTE`, then `default_remote`. Either way the session lands in `.ragbits/credentials.toml`. |
| `ragbits logout [REMOTE]` | `--local` | With `--local`, ends this machine's console session on the launcher and forgets it. Otherwise forgets the stored tokens of a remote. |
| `ragbits users` |  | Interactive: pick a console account by fuzzy search and change its console role. It needs a terminal. With the launcher stopped it edits the store directly. |
| `ragbits revoke [SUBJECT]` | `--undo`<br>`--list` | Locks an operator out of the launcher on this machine at once: every session the subject holds stops working. `--undo` lets a revoked subject back in, and `--list` prints who is revoked. It works through the running launcher, or on its store when the launcher is stopped. |

```bash
ragbits login --local --subject jan@acme.dev
RAGBITS_CONSOLE_PASSWORD=... ragbits login --local --subject ci@acme.dev   # no prompt, for a script
ragbits revoke jan@acme.dev
ragbits revoke --list
ragbits revoke --undo jan@acme.dev
```

### Acting on a remote launcher

`status`, `start`, `stop` and `logs` take `--remote` to act on a launcher elsewhere. A remote is a `[remotes.<name>]` entry in the configuration file, or a URL.

| You write | The command acts on |
| --- | --- |
| no flag | The local launcher, unless `RAGBITS_REMOTE` is set. |
| `--remote` | `RAGBITS_REMOTE`, else `default_remote` from the configuration file. |
| `--remote staging` | The `[remotes.staging]` entry. |
| `--remote https://helpdesk.acme.dev` | That URL. |

```bash
ragbits login staging
ragbits status --remote staging
ragbits logs -f --remote staging
```

A remote must be `https://` unless its entry says `insecure = true`. With `--remote`, `logs -f` re-reads the log tail every two seconds. [Operator access](operate-access.html) covers what the remote launcher has to configure.

## Inspection

| Command | What it does |
| --- | --- |
| `ragbits schema` | Prints, as JSON Schema, the settings the active execution provider accepts in `[project] config`. It asks the running launcher, and prints the local provider's schema when none is running. See [Revisions, rollouts and execution providers](operate-rollouts.html). |

## Environment the CLI reads

| Variable | Meaning |
| --- | --- |
| `RAGBITS_HOME`, `RAGBITS_CONFIG`, `RAGBITS_PORT`, `RAGBITS_PROJECT_PORT` | Where the deployment's state and configuration are, and its ports. See [Configure a deployment](operate-configure.html). |
| `RAGBITS_REMOTE` | The remote a command acts on when it carries no `--remote` value. |
| `RAGBITS_CONSOLE_PASSWORD` | The password for `ragbits login --local`, for a script with no terminal. |
| `RAGBITS_DIST_URL` | The site `ragbits init` takes packages from, instead of the one the installer recorded. |
| `RAGBITS_RECIPES_URL` | The address `ragbits init` downloads [recipes](#recipes) from, instead of `<site>/recipes/v1`. |

## Python entry points

These come with the `rb2` Python package, so run them in the project's environment, for example with `uv run`.

### python -m rb2.history

Maintenance commands for the project's database file.

| Command | What it does |
| --- | --- |
| `init-db` | Creates or upgrades the core schema. |
| `stats` | Prints the size on disk, the row count of each table, and each module's format version and owner. |
| `dump <TABLE>` | Prints rows of one table, such as `core/conversations`. `--prefix <PART>` (repeatable) narrows by leading key parts, `--limit <N>` defaults to 20, `--reverse` starts from the highest keys, and `--full` prints whole values. |
| `compact` | Returns the file's free space to the filesystem. Deleted rows keep their bytes until this runs. |
| `report` | Prints the token-usage report for a tenant. `--tenant <ID>` picks it. |
| `purge` | Applies a retention policy. Nothing expires unless you pass at least one of `--replay-ttl-days`, `--memory-idle-days` or `--journal-idle-days`. Also takes `--journal-keep-checkpoints`, `--tenant` and `--dry-run`. See [Retention and erasure](retention.html). |
| `reprice` | Stamps a cost on recorded model calls that have none, from the current price table. `--all` re-stamps priced rows too, and `--tenant` picks the tenant. |
| `restamp-owner <MODULE_ID>` | Accepts the installed distribution as the owner of one module's rows, when a boot error names that module. |
| `backfill` | Rebuilds the replication envelopes of recorded turns, for a deployment that replicates its record to an aggregate store. Pass exactly one of `--out <BUNDLE.jsonl>` or `--to-outbox`. Also takes `--tenant` and `--dry-run`. |

```bash
ragbits stop
RAGBITS_DB_PATH=.ragbits/state/ragbits.redb uv run python -m rb2.history stats
RAGBITS_DB_PATH=.ragbits/state/ragbits.redb uv run python -m rb2.history purge --replay-ttl-days 90 --dry-run
ragbits start
```

- The commands work on a file backend only. They open `RAGBITS_DB_PATH`, else `$RAGBITS_STATE_DIR/ragbits.redb`, else `./.ragbits/ragbits.redb`. A launcher deployment keeps the file at `.ragbits/state/ragbits.redb`, so name it as above. For a SQLite record, set `RAGBITS_DB_BACKEND=sqlite` as well.
- The file admits one process. Stop the project's server first (`ragbits stop` is enough), or the command exits with an error that another process owns the file.

### ragbits-ui

Use this command for **static composition**. A compatible stock chat can [load web surfaces from installed wheels](chat-plugins.html#runtime) after a server restart and page refresh. The launcher reads its panels separately.

| Command | What it does |
| --- | --- |
| `ragbits-ui manifest` | Prints, as JSON, the id and UI directory of every installed extension that ships a chat UI. |
| `ragbits-ui build` | Composes the UI of every installed extension into the chat app and builds the bundle. `--out <DIR>` copies the bundle there, which is what an image build uses. Also takes `--app-dir`, `--channel`, `--work-dir`, `--npm` and `--compose-only`. See [Extend the chat UI](chat-plugins.html). |

### ragbits-conform

Checks a container image of your project against the agent-image contract an execution provider relies on. Run it as a gate in the image's build pipeline.

```bash
ragbits-conform --image helpdesk:1.4.2            # starts the image, checks it, removes it
eval "$(ragbits-conform keygen --export)"         # a key pair, for a container the pipeline starts itself
ragbits-conform --url http://127.0.0.1:8100 --seed "$RAGBITS_CONFORM_SEED"
```

Pass exactly one of `--image` or `--url`. `--url` needs `--seed`, and `--instance` when the container was given an instance id other than `conform-0`. Under `--url` the checks that need the image itself are reported as skipped. `--docker <CLI>` names another container CLI, and `--json` also prints the results as JSON.

### ragbits-extension

```bash
ragbits-extension new notes --dir extensions --ui
ragbits-extension new okta --provider-of auth
```

`ragbits-extension new <ID>` writes a working extension package into `--dir` (default `extensions`). `--ui` generates a chat plugin and a self-contained `ui/console.html` launcher panel. [Build the runtime files](chat-plugins.html#package-ui) before packaging the wheel. `--provider-of <EXTENSION>` writes a provider for an existing extension instead. [Tutorial: build an extension](tutorial-build-extension.html) starts from it.

<div class="next">
  <a href="operate-health.html"><small>Previous</small>Health and metrics</a>
  <a class="fwd" href="skills.html"><small>Next</small>Agent skills →</a>
</div>
