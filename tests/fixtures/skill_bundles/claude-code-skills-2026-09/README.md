# Skill bundle fixtures — `claude-code-skills-2026-09`

The executable pin of `rb2.skills.bundle.FORMAT_VERSION`: every bundle here is parsed by the
format tests (`tests/test_skills_format.py`) and must round-trip byte-for-byte through import and
export. A parser change that alters what one of these produces is a format change: it gets a new
fixture directory named after the new version, and this one stays as it is.

- `full_manifest/` — every documented frontmatter field, one unknown one, named arguments, the
  three bundle directories.
- `executable/` — everything the format would *run* (shell injection inline and fenced, hooks,
  scripts, a Bash grant). Nothing in it may execute; the tests assert the sentinel it would write
  never appears.
- `plain_markdown/` — no frontmatter at all: the whole file is the body and the description is the
  first non-empty line, as the format's fallback says.
