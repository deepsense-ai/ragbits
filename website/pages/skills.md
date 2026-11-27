---
title: Agent skills
eyebrow: Coding agents
lede: Eight skills that teach Claude Code, Codex, Pi and other coding agents how to build on ragbits v2: the API as it is today, the rules that are easy to break, and a checklist for each job.
meta:
  - Source: <a href="https://github.com/deepsense-ai/ragbits/tree/main/skills" target="_blank" rel="noopener"><code>skills/</code> in the repository</a>
---

## Install

Each skill is a folder with a `SKILL.md`. The `ragbits` CLI carries all of them. In a project directory, it writes them where each coding agent reads skills from (`.claude/skills/`, `.agents/skills/`, `.pi/skills/`), along with a guidance block in `CLAUDE.md` and `AGENTS.md`:

```bash
curl -LsSf <site>/install.sh | sh   # once: installs the ragbits CLI
cd your-project && ragbits skills                # or: ragbits skills --tool claude|codex|pi
```

These eight are all the CLI installs: the page and the binary are built from the same `skills/` folder, and a test in the launcher holds them together.

Run it again after updating the CLI to refresh them. It rewrites only its own skill folders and the fenced block in the guidance files, and leaves everything else alone. A project made with `ragbits init` already has them all.

In a ragbits v2 checkout, copy or symlink the folders instead, so they follow the branch you are on:

```bash
mkdir -p .claude/skills
for s in "$RAGBITS_REPO"/skills/ragbits-*; do ln -sfn "$s" ".claude/skills/$(basename "$s")"; done
```

## From a description to a running app {#build}

One command, from an empty directory, installs the CLI, creates a project with the skills and opens Claude Code in it:

```bash
mkdir invoice-check && cd invoice-check
curl -fsSL <site>/init | bash
```

In a terminal the script draws its progress: the pixel rabbit, the steps beside it, and a menu for each choice: where the project goes (this directory or a new one you name), and which model the app calls. Arrow keys move, Enter chooses, and the defaults are already selected. Piped elsewhere, or with `RAGBITS_INIT_PLAIN=1`, it prints plain lines and asks nothing.

Claude Code asks one open question, *What do you want to build?* You answer in your own words. If the answer says what goes in, what the agent works out and what you want to see, it builds straight away. Otherwise it asks for what is missing, one question at a time, and never about technology: the SDK, the model and the rest are defaults. Then it writes the tools and the instructions, starts the app and gives you two links: the app's address, and a one-time link that creates your admin account for the console at `/admin/` (you choose the email address and password; the link works once, for 30 minutes). The rules it follows are the section *Build an app from a description* of `ragbits-v2`, below.

Before you run it: Claude Code installed and signed in (`claude` once, then `claude auth status`). That sign-in is also what the app's own agent answers through, so no API key is typed or stored. The model menu also offers Pydantic AI and the OpenAI Agents SDK on OpenAI, and opens on Pydantic AI when `OPENAI_API_KEY` is in the environment; `RAGBITS_INIT_FRAMEWORK` chooses without a menu. With Codex or pi installed as well, a first menu asks which coding agent to open (`RAGBITS_INIT_TOOL`). Claude Code asks once whether you trust the new folder: it lists the commands the project allows without asking (`uv run`, `uv sync`, `uv add`, `ragbits`, and `curl` to localhost).

To try it on documents, [the invoice-check sample](samples/invoice-check/README.md) has a contract, an invoice and a signed amendment, and the questions to ask.

## The skills

Open a skill to read its full `SKILL.md`.

<details class="skill" data-skill="skills/ragbits-v2/SKILL.md">
  <summary><span class="n">ragbits-v2</span><span class="d">Start here: how to build an app from a short description, then the vocabulary, the six integration kinds, the import map, the CLIs, and which skill to load next.</span><span class="chev" aria-hidden="true">›</span></summary>
  <div class="body"><pre data-lang="text" data-file="skills/ragbits-v2/SKILL.md"><code>Loading…</code></pre></div>
</details>

<details class="skill" data-skill="skills/ragbits-agent-setup/SKILL.md">
  <summary><span class="n">ragbits-agent-setup</span><span class="d">Create the app, register an agent on Pydantic AI, OpenAI Agents, Claude Agent SDK, Ragbits v1 or Pi, give it tools that calculate and documents people attach, and run it with uv or <code>ragbits up</code>.</span><span class="chev" aria-hidden="true">›</span></summary>
  <div class="body"><pre data-lang="text" data-file="skills/ragbits-agent-setup/SKILL.md"><code>Loading…</code></pre></div>
</details>

<details class="skill" data-skill="skills/ragbits-channels/SKILL.md">
  <summary><span class="n">ragbits-channels</span><span class="d">Brand the web chat, embed <code>ChatWidget</code> or <code>ChatPopup</code>, answer in Slack, or write a new channel.</span><span class="chev" aria-hidden="true">›</span></summary>
  <div class="body"><pre data-lang="text" data-file="skills/ragbits-channels/SKILL.md"><code>Loading…</code></pre></div>
</details>

<details class="skill" data-skill="skills/ragbits-extensions/SKILL.md">
  <summary><span class="n">ragbits-extensions</span><span class="d">Configure every shipped feature in one <code>app.configure([...])</code> call.</span><span class="chev" aria-hidden="true">›</span></summary>
  <div class="body"><pre data-lang="text" data-file="skills/ragbits-extensions/SKILL.md"><code>Loading…</code></pre></div>
</details>

<details class="skill" data-skill="skills/ragbits-evaluation/SKILL.md">
  <summary><span class="n">ragbits-evaluation</span><span class="d">Score real conversations with custom metrics and an LLM judge, test agents with simulated users, and label turns with annotations.</span><span class="chev" aria-hidden="true">›</span></summary>
  <div class="body"><pre data-lang="text" data-file="skills/ragbits-evaluation/SKILL.md"><code>Loading…</code></pre></div>
</details>

<details class="skill" data-skill="skills/ragbits-install-extension/SKILL.md">
  <summary><span class="n">ragbits-install-extension</span><span class="d">Find an extension in the site's catalog, <code>uv add</code> it from the site's index, configure it if it needs it, restart and check it loaded.</span><span class="chev" aria-hidden="true">›</span></summary>
  <div class="body"><pre data-lang="text" data-file="skills/ragbits-install-extension/SKILL.md"><code>Loading…</code></pre></div>
</details>

<details class="skill" data-skill="skills/ragbits-run-server/SKILL.md">
  <summary><span class="n">ragbits-run-server</span><span class="d">Start, restart and inspect the server: <code>ragbits up</code>, <code>status</code>, <code>logs</code>, running bare, one turn from the shell, and what to read when it will not come up.</span><span class="chev" aria-hidden="true">›</span></summary>
  <div class="body"><pre data-lang="text" data-file="skills/ragbits-run-server/SKILL.md"><code>Loading…</code></pre></div>
</details>

<details class="skill" data-skill="skills/ragbits-extension-authoring/SKILL.md">
  <summary><span class="n">ragbits-extension-authoring</span><span class="d">Build an extension or provider on <code>rb2.ext</code>: tables with erasure, model tools, turn hooks, routes, console actions and chat UI, checked by <code>conformance</code>. Ships a full parts reference.</span><span class="chev" aria-hidden="true">›</span></summary>
  <div class="body"><pre data-lang="text" data-file="skills/ragbits-extension-authoring/SKILL.md"><code>Loading…</code></pre></div>
</details>

## Prompts that use them

With the skills installed you can ask in plain words. The agent loads `ragbits-v2` first, then the skill for the job.

| Ask | Skill it loads |
| --- | --- |
| "Build a tool for accounting. I want to upload an invoice and a contract, then see whether the rates match and where any difference comes from." | `ragbits-v2`, `ragbits-agent-setup`, `ragbits-channels`, `ragbits-run-server` |
| "Serve this OpenAI Agents SDK agent from a ragbits app with the web chat titled Acme." | `ragbits-agent-setup`, `ragbits-channels` |
| "Answer in our Slack workspace too, and only enable channels an admin approves." | `ragbits-channels` |
| "Turn on encrypted memory behind a feature flag and add a Google Calendar connection." | `ragbits-extensions` |
| "Add an LLM judge for helpfulness and a topic annotation we can filter evaluations on." | `ragbits-evaluation` |
| "Promote our pinned-notes code into a reusable extension with a sidebar entry." | `ragbits-extension-authoring` |

## Keeping them true

Every API name in the skills was checked against the source in `core/rb2`, `extensions/`, `channels/` and `adapters/`. When the API changes, change the skill in the same pull request, and prefer the current configuration path (`app.configure([...])` with typed factories).

<div class="next">
  <a href="cli.html"><small>Previous</small>CLI reference</a>
</div>
