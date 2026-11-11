# rb2-skills

**Skills** for a served agent — a serve extension
([ADR 0075](../../docs.old/adr/0075-a-skill-is-a-file-on-disk-the-model-opens-by-name.md),
[ADR 0118](../../docs.old/adr/0118-a-personal-skill-is-an-imported-bundle-revision.md),
[ADR 0119](../../docs.old/adr/0119-a-skill-runs-with-the-agents-tools-only.md),
[ADR 0110](../../docs.old/adr/0110-a-personal-skill-is-edited-as-its-skill-md-text.md)).

A skill is a **bundle** in the Claude Code `SKILL.md` format — frontmatter, a body, and the files
beside it — in one of two namespaces:

```text
skills/                      # shipped: on disk next to the app, loaded at boot
  refund_policy/
    SKILL.md
    references/policy.md
                             # personal: written or imported by a user, stored per (tenant, user, name)
```

```markdown
---
description: How to handle a refund request — the checks, the wording, and when to escalate.
argument-hint: "[order id]"
---

## When the user asks for a refund

1. Confirm order $0 ...
```

## What the model sees, what the user sees

The **menu** — every model-invocable skill's name and description — rides the system prompt; a body
is returned by `skills__read_skill(name, arguments)` and a bundled file by
`skills__read_skill_file(name, path)`. The **user** picks a skill from the slash pick — above the
composer, or in its bar next to the text box — or from the composer's `/` menu, and sends `/name args`; the server renders it, arguments substituted, as a turn block
ahead of the message. `user-invocable` and `disable-model-invocation` decide who may do which.

## Turning it on

```python
from pathlib import Path
from rb2.skills import skills

app.use(skills(Path(__file__).parent / "skills"))  # shipped skills; personal always on
app.use(skills(Path(...) / "skills", files=my_file_storage))  # where personal bundles' bytes go
```

or `RAGBITS_SKILLS_DIR` for the shipped directory and `RAGBITS_SKILLS_FILES_DIR` for a directory-backed
file storage (default: the database).

Where the chat shows the slash pick is `picker` (or `RAGBITS_SKILLS_PICKER`):

```python
app.use(skills(..., picker="composer"))  # in the composer's bar, beside Attach and Send
app.use(skills(..., picker="above"))  # a strip above the composer (the default)
app.use(skills(..., picker="off"))  # none; the composer's `/` menu still offers every skill
```

## Runtime: the agent's tools only

A bundle's shell commands, hooks, scripts and shell grants are kept, reported — in
`GET /api/skills`, in the panel, and at the top of what the model reads — and never run. See the
feature page for the full list of what is not applied.

## Where the rest is

- [Skills](../../docs.old/how-to/extensions/add_skills.md) — the feature page: the format, invocation
  modes, the API, converting saved questions.
- [File storage](../../docs.old/how-to/files/store_a_features_bytes.md) — where bundle bytes go.
- `python -m rb2.skills.saved_questions --help` — the saved-question converter
  ([ADR 0106](../../docs.old/adr/0106-a-saved-question-becomes-a-user-only-skill.md)).
