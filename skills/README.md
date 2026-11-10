# Skills for coding agents

These are skills for coding agents (Claude Code, Codex, pi and other tools that read
`SKILL.md` folders) that build applications on **ragbits v2**. Each one is a folder with a
`SKILL.md`: a description the agent uses to decide when to load it, then short, imperative guidance
with snippets taken from the real API.

The Python packages ship under **`rb2`** (`import rb2`, `rb2.feedback`; distributions `rb2`,
`rb2-feedback`, `rb2-adapters-pydantic`). ragbits v1 keeps its own `ragbits.*` names and installs
your code imports today.

| Skill | Load it when you… |
| --- | --- |
| [`ragbits-v2`](ragbits-v2/SKILL.md) | start any ragbits v2 task: vocabulary, the five integration kinds, the import map, the CLIs, and which skill to load next |
| [`ragbits-agent-setup`](ragbits-agent-setup/SKILL.md) | create the app, register an agent written with Pydantic AI, OpenAI Agents, Claude Agent SDK, ragbits v1 or pi, and run it |
| [`ragbits-channels`](ragbits-channels/SKILL.md) | configure the web chat, embed the widget in another app, answer in Slack, or write a new channel |
| [`ragbits-extensions`](ragbits-extensions/SKILL.md) | switch on and configure shipped features: feedback, memory, connections, skills, auth, permissions, search, files and the rest |
| [`ragbits-evaluation`](ragbits-evaluation/SKILL.md) | measure an agent: production evaluations with custom metrics, simulated users, write-time annotations |
| [`ragbits-extension-authoring`](ragbits-extension-authoring/SKILL.md) | build your own extension or provider: tables and erasure, tools, turn hooks, routes, console actions, chat UI |

## Install

Copy the folders into the place your coding agent reads skills from. From your project directory,
with `RAGBITS_REPO` pointing at a ragbits v2 checkout:

```sh
# Claude Code
mkdir -p .claude/skills && cp -R "$RAGBITS_REPO"/skills/ragbits-* .claude/skills/

# Codex and other tools that read AGENTS.md and .agents/skills
mkdir -p .agents/skills && cp -R "$RAGBITS_REPO"/skills/ragbits-* .agents/skills/

# pi
mkdir -p .pi/skills && cp -R "$RAGBITS_REPO"/skills/ragbits-* .pi/skills/
```

For every project on your machine, copy them to `~/.claude/skills/` instead.

To keep them current, symlink instead of copying:

```sh
mkdir -p .claude/skills
for s in "$RAGBITS_REPO"/skills/ragbits-*; do ln -sfn "$s" ".claude/skills/$(basename "$s")"; done
```

A project scaffolded with `ragbits new` also gets the launcher's own `ragbits-agent` and `ragbits-serve`
guidance. These skills cover more ground (channels, extensions, evaluation, extension authoring) and
can sit beside them.

## Writing and checking them

Every API name in these files comes from the source: `core/rb2/src/rb2`, `extensions/*`,
`channels/*` and `adapters/*`. When the API changes, change the skill in the same pull request.
Prefer the current configuration path (`app.configure([...])` with typed factories) over the
deprecated `app.use`, `app.declare` and `register(app, ...)` helpers.
