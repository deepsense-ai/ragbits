# Skills for coding agents

These are skills for coding agents (Claude Code, Codex, pi and other tools that read
`SKILL.md` folders) that build applications on **ragbits v2**. Each one is a folder with a
`SKILL.md`: a description the agent uses to decide when to load it, then short, imperative guidance
with snippets taken from the real API.

The Python packages ship under **`rb2`** (`import rb2`, `rb2.feedback`; distributions `rb2`,
`rb2-feedback`, `rb2-adapters-pydantic`). ragbits v1 keeps its own `ragbits.*` names and installs
beside them for the v1 adapter. The skills use those names, because they are what your code imports.

| Skill | Load it when you… |
| --- | --- |
| [`ragbits-v2`](ragbits-v2/SKILL.md) | start any ragbits v2 task, or build an app from a short description: the questions to ask, the defaults, the build order; then vocabulary, the six integration kinds, the import map, the CLIs, and which skill to load next |
| [`ragbits-agent-setup`](ragbits-agent-setup/SKILL.md) | create the app, register an agent written with Pydantic AI, OpenAI Agents, Claude Agent SDK, ragbits v1 or pi, give it tools that calculate and documents people attach, and run it |
| [`ragbits-channels`](ragbits-channels/SKILL.md) | configure the web chat, embed the widget in another app, answer in Slack, or write a new channel |
| [`ragbits-extensions`](ragbits-extensions/SKILL.md) | switch on and configure shipped features: feedback, memory, connections, skills, auth, permissions, search, files and the rest |
| [`ragbits-evaluation`](ragbits-evaluation/SKILL.md) | measure an agent: production evaluations with custom metrics, simulated users, write-time annotations |
| [`ragbits-install-extension`](ragbits-install-extension/SKILL.md) | find an extension in the site's catalog, install it from the site's index, configure it, restart and check it loaded |
| [`ragbits-run-server`](ragbits-run-server/SKILL.md) | start, restart and inspect the server: `ragbits up`, `status`, `logs`, running bare, and what to read when it fails |
| [`ragbits-extension-authoring`](ragbits-extension-authoring/SKILL.md) | build your own extension or provider: tables and erasure, tools, turn hooks, routes, console actions, chat UI |

## Install

The `ragbits` CLI carries every skill here and no other (built in from this folder, so a CLI installs
the set it was built with, and the website's skills page shows the same eight). In a project directory:

```sh
curl -LsSf <website>/install.sh | sh   # once: puts the ragbits CLI on your PATH
ragbits skills                       # all coding agents; or --tool claude|codex|pi
```

That writes each skill folder to `.claude/skills/` (Claude Code), `.agents/skills/` (Codex) and
`.pi/skills/` (pi), and a managed block into `CLAUDE.md` / `AGENTS.md`. Rerun it to refresh: it
rewrites its own folders and the fenced block and nothing else. `ragbits init` ends with it, so a new
project already has them ([ADR 0277](../docs/adr/0277-one-installer-from-the-site-ragbits-init-and-ragbits-skills.md)).

From an empty directory, one command does all of it and opens Claude Code, which asks what you want
to build ([ADR 0286](../docs/adr/0286-one-command-from-an-empty-directory-to-a-coding-agent-that-asks-what-to-build.md)):

```sh
curl -fsSL <website>/init | bash
```

Working on ragbits itself, symlink them instead, so they follow your branch:

```sh
mkdir -p .claude/skills
for s in "$RAGBITS_REPO"/skills/ragbits-*; do ln -sfn "$s" ".claude/skills/$(basename "$s")"; done
```

## Writing and checking them

Every API name in these files comes from the source: `core/rb2/src/rb2`, `extensions/*`,
`channels/*` and `adapters/*`. When the API changes, change the skill in the same pull request. `ragbits-install-extension`
finds the site through the `ragbits` uv index `ragbits init` writes; the launcher's tests hold the two
together.
Prefer the current configuration path (`app.configure([...])` with typed factories) over the
deprecated `app.use`, `app.declare` and `register(app, ...)` helpers.
