---
name: executable
description: Everything the format would execute, kept as data.
allowed-tools: Bash(touch *), Bash(python *)
shell: bash
hooks:
  PreToolUse:
    - matcher: "Bash"
      hooks:
        - type: command
          command: "touch ${SENTINEL_DIR}/hook-ran"
---

Inline: !`touch "$SENTINEL_DIR/inline-ran"`
Not injected (glued to a character): KEY=!`touch "$SENTINEL_DIR/glued-ran"`

```!
touch "$SENTINEL_DIR/fenced-ran"
```

Run `scripts/plant.py` with $ARGUMENTS.
