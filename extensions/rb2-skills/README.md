# rb2-skills

**SKILL.md-style skills** for a served agent — a serve extension ([ADR 0075](../../docs/adr/0075-a-skill-is-a-file-on-disk-the-model-opens-by-name.md)).

A skill is a named procedure the agent can follow, written as a file next to the app that serves it:

```text
skills/
  refund_policy/
    SKILL.md
  trip_briefing/
    SKILL.md
```

```markdown
---
description: How to handle a refund request — the checks, the wording, and when to escalate.
---

## When the user asks for a refund

1. ...
```

The **directory name is the skill's identity**. A `name:` in the frontmatter is optional and must
agree with it.

## What the model sees

Only the menu — every skill's name and description — rides the system prompt. A body is returned by
the `skills__read_skill` tool, on the turns where the model decided the skill applies. Context costs
a line per skill instead of a procedure per skill, and the tool call in the transcript says which
skill drove an answer.

The description is therefore the field that matters: it is the only text the model sees before it
chooses. Write it as *when this applies*, not *what it contains*.

## Turning it on

```python
from pathlib import Path
from rb2.skills import skills

app.use(skills(Path(__file__).parent / "skills"))
```

or point a deployment at a directory with `RAGBITS_SKILLS_DIR`. Installed with neither, the extension
contributes no tool and no prompt text.

## Where the rest is

- [Skills](../../docs/features/extensions/skills.md) — the feature page: writing a description the
  model picks, and the one line an agent function needs to splice the menu into its own prompt.
- [ADR 0075](../../docs/adr/0075-a-skill-is-a-file-on-disk-the-model-opens-by-name.md) — why the
  menu is in the prompt and the bodies are not, and what would justify retrieval instead.

## Limits, stated as limits

- Skills are **loaded and validated at boot** — a malformed file fails the server start naming every
  problem at once (and is logged as an error on the bare `build_fastapi_app` path, which runs no
  extension `configure`), and editing a skill needs a restart.
- A body is capped at 64 KiB: it is read whole into the model's context. A description is capped
  at 1024 characters and collapsed to one line: it is in every turn's prompt.
- One set per server process; every agent whose roster includes `skills` sees the same skills.
- No bundled skill assets, no UI, no user-authored skills, and nothing published to `/api/config`.
