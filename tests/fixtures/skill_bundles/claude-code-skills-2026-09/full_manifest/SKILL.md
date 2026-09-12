---
name: full_manifest
description: Every documented field, for the format pin.
when_to_use: When a test needs a bundle that exercises the whole frontmatter table.
argument-hint: "[issue] [branch]"
arguments: [issue, branch]
disable-model-invocation: false
user-invocable: yes
allowed-tools: Read, Grep
disallowed-tools:
  - WebSearch
model: claude-sonnet-5
effort: high
context: fork
agent: Explore
background: false
hooks:
  PostToolUse:
    - matcher: "Write|Edit"
      hooks:
        - type: command
          command: "./scripts/lint.sh"
          once: true
paths:
  - "src/**/*.py"
shell: bash
metadata:
  team: platform
  ticket: 1234
license: Apache-2.0
compatibility: Needs a git checkout.
x-custom-field: kept verbatim
---

# Full manifest

Work on issue $issue on branch $branch. All: $ARGUMENTS. First: $0, second: $ARGUMENTS[1], third stays: $2.
Price: \$1.00. Session ${CLAUDE_SESSION_ID}, dir ${CLAUDE_SKILL_DIR}, project ${CLAUDE_PROJECT_DIR}.

See [the reference](references/api.md) and the [template](templates/report.md).
