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
curl -fsSL <site>/init | bash -s -- --install-only   # once: installs the ragbits CLI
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

One command, from an empty directory, installs the CLI, creates a project with the skills and can open a coding agent in it:

```bash
mkdir invoice-check && cd invoice-check
curl -fsSL <site>/init | bash
```

Use the arrow keys and Enter to choose the directory, coding agent, app framework and model. The coding agent helps you write the app. The model answers messages in your app. You can build with Codex and use an Anthropic model, for example.

- **Coding agent** offers installed tools (Claude Code when signed in, Codex and pi) and **Skip for now**. Without an available tool the installer sets up the project and stops. Run `ragbits dev` later to open one.
- **Framework** chooses Pydantic AI, OpenAI Agents SDK or Claude Agent SDK. Claude Agent SDK needs a signed-in Claude Code installation even if you develop with another tool.
- **Model** offers compatible presets and a custom ID. Pydantic AI can use OpenAI, Anthropic or an offline test model. OpenAI Agents SDK takes an OpenAI model ID. Claude Agent SDK accepts Claude IDs and aliases. The installer writes the choice to the new project's `.env` and leaves an existing `.env` untouched. Supply provider keys in your shell or `.env`. The installer never copies keys.

**Extensions** is optional. Press Enter on **Continue** to leave the app minimal. You can ask your coding agent to add features later. To set them up now, open a group, make your choices, then use **Back** and **Continue**.

- **Conversations** lets you enable search with 10, 30 or 50 results and choose invitation-only sharing or organization links. Shared conversations are read-only.
- **Feedback & reports** lets you turn on ratings and decide whether the bug report form starts with the conversation excerpt checked. Users can change it before sending.
- **Guided tour** toggles onboarding for first-time visitors.

Each selection adds a dependency and an editable file in `extensions/`. See [installing extensions](extensions.html#install) for the full catalog.

For an offline first run, choose **Skip for now**, **Pydantic AI**, **Offline test** and **Continue**, then run `ragbits up`. For unattended setup see the [installer settings](cli.html#installer).

If you open a coding agent, it asks *What do you want to build?* Describe the inputs, the work and the result. The agent can add tools, start the app and give you the chat and owner setup links. See *Build an app from a description* in the `ragbits-v2` skill below.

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
