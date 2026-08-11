# Scaffolding a new agent

`ragbits new` creates a working agent project from embedded templates, registers it, and — if you
want — hands you straight to a coding agent to develop it. Scaffolding is deterministic on
purpose: the templates are compiled into the launcher binary; the coding agent is for the
creative part afterwards, not for generating boilerplate.

## The wizard

Bare `ragbits new` runs an interactive wizard with two paths:

- **Create a new agent** — asks for a name (`[a-z0-9-]+`, it becomes the URL segment), a project
  directory (default `./<name>`), a framework, and which coding agent to open afterwards
  (`claude` / `codex` / `pi`, or "none — just scaffold").
- **Register an existing agent** — asks for the directory, a name (defaulting to the directory
  name, lowercased, `_`→`-`), sniffs the framework (asking only when sniffing fails), and a start
  command (default `uv run server.py`). This is `ragbits add` with prompts.

`ragbits new --name <n> --framework <f> [--dir <d>]` is the same create path, scripted — no
prompts, no coding-agent hand-off.

## What gets scaffolded

Per framework (`pydantic_ai`, `claude_agent`, `openai_agents`), the rendered project is:

| File | What it is |
| --- | --- |
| `pyproject.toml` | Depends on `ragbits` + the framework's adapter distribution; until the packages release, its uv sources point at a ragbits checkout (`$RAGBITS_REPO`, or found by walking up from the launcher binary / cwd) |
| `server.py` | A runnable `rb2.create_app()` server for the framework |
| `agent.py` | The agent function to edit (`pydantic_ai` and `openai_agents` templates; the Claude template is single-file) |
| `.env.example`, `.gitignore` | Copy `.env.example` to `.env` and add your model key — the wizard reminds you |

After rendering, the wizard runs `uv sync` (refusing to continue if it fails), allocates a port,
and registers the agent with `autostart: true` and `env_file: ".env"`. It also builds the shared
chat UI (`frontend/apps/chat/dist`) if the checkout has none yet — on a fresh checkout a new
agent would otherwise come up API-only with a dead chat link. Scaffolding refuses a directory
that already contains a `pyproject.toml` or `server.py` — it never renders over an existing
project.

## Coding-agent skills

The scaffold installs framework guidance for coding agents into the project — same content,
tool-appropriate placement:

- **claude** reads `CLAUDE.md` plus `.claude/skills/ragbits-agent/SKILL.md` and
  `.claude/skills/ragbits-serve/SKILL.md`;
- **codex** and **pi** read `AGENTS.md`.

Installation is idempotent and edit-safe: ragbits-owned skill files are overwritten, but a
user-edited `CLAUDE.md`/`AGENTS.md` only ever has its fenced managed block
(`<!-- ragbits:begin … --> … <!-- ragbits:end -->`) replaced — your own additions outside the fence
survive. Guidance is installed for every tool found on `PATH` (plus the one you chose), so a
later switch of tools just works.

Two related commands exist outside the wizard:

- `ragbits skills [--path <dir>] [--tool claude|codex|pi|all]` — (re)install the guidance into any
  project directory, sniffing the framework (defaulting to `pydantic_ai` when it can't).
- `ragbits dev <name> [--tool …]` — refresh the skills in a registered agent's directory and open
  the coding agent there interactively, with a framework-appropriate kickoff prompt. Without
  `--tool`, the first coding agent found on `PATH` wins.

## After scaffolding

`ragbits up` serves the new agent at `http://127.0.0.1:<server-port>/<name>/` (see
[serving](serve-proxy-and-admin.md)); the wizard prints the exact URL. The registered record is
ordinary — everything on [the registry page](registry-and-config.md) applies to it.
