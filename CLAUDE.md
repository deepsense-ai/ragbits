# CLAUDE.md

## Storage (rb2-db)

Storage is an embedded redb database behind the `rb2-db` wheel (`crates/rb2-db`: PyO3
native module + pure-Python layer). After editing the crate's Rust, run `mise run db:dev`
(= `uv sync --reinstall-package rb2-db`) — a plain `uv sync` can leave a stale native module
in the venv. Rules that bite: a `WriteView` must never be held across an `await`, and a method
that opens its own write transaction must never be called inside `Database.awrite` (nested
`begin_write` deadlocks — factor a `_body_in(txn, ...)` helper instead). See @nb/adr/0025.

## Git commits

Commit messages follow [Conventional Commits 1.0.0](https://www.conventionalcommits.org/en/v1.0.0/):

```text
<type>[optional scope][optional !]: <description>

[optional body]

[optional footer(s)]
```

- **Type** — one of `feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`, `build`, `ci`,
  `chore`, `revert`. `feat` and `fix` are the only types with defined SemVer meaning (minor / patch).
- **Scope** — an optional noun in parentheses naming the affected area, using this repo's existing
  scopes: `serve`, `history`, `frontend`, `examples`, `noboard`. E.g. `fix(serve): ...`.
- **Breaking changes** — append `!` before the colon (`refactor!:` / `feat(frontend)!:`) and/or add
  a `BREAKING CHANGE:` footer describing what breaks.
- **Description** — imperative mood, lower-case, no trailing period, concise.

Examples from this repo: `feat(serve): ragbits.create_app() with server-driven UI config`,
`fix(serve): OpenAI adapter never derives agent memory from the event log`,
`docs(noboard): seed the ragbits-chat domain glossary`,
`refactor!: single ragbits package + adapter packages`.

## noboard reference notation

Dev documentation lives in `noboard/` (ADRs, devlogs, tasks, domain, stories), managed by the
`noboard` CLI. When referencing noboard entities in document bodies, use the `@nb/<type>/<id>`
identity notation — not relative markdown links:

```text
@nb/adr/0004
@nb/task/0011
@nb/story/0008
@nb/domain/0001
@nb/devlog/0001
@nb/constitution
```

- Type token is singular (`adr`, `task`, `story`, `domain`, `devlog`); the constitution has no id.
- Canonical display is zero-padded (`@nb/adr/0004`, not `@nb/adr/4`).
- The `@nb/` sigil is required in document bodies; it names identity, so references survive slug
  renames and status changes.
- Document title headings (`# ADR 0001: ...`) keep the plain form — only inline references use
  `@nb/...`.
- Fenced code blocks are skipped by reference scanning, so examples don't create graph edges.

<!-- noboard:begin -->
## Working with noboard

Development documentation for this repo — architecture decisions (ADRs), devlogs, tasks, stories,
and domain glossaries — lives in the `noboard/` tree next to the code, managed by the `noboard`
CLI. The `.claude/skills/noboard*` skills teach the house style; let them drive doc authoring.

Mechanical rules the CLI owns — never do these by hand:

- **Create docs with `noboard new <adr|devlog|task|domain|story> "<title>"`** — it computes the
  next id, writes the skeleton, and prints the path. Never hand-number a file.
  `noboard new constitution` takes no title (there is exactly one, at the tree root).
- **Task/story status is front matter**, flowing `drafts → backlog → todo → current → done`.
  Set it with `noboard move <id> <status>`; the file does not move between directories.
- **Reference docs by identity** with `@nb/<type>/<id>` notation (e.g. `@nb/adr/0004`,
  `@nb/constitution`) — stable across renames and status moves. Resolve with
  `noboard read <ref>` / `noboard path <ref>`.
- **Published ADRs are never rewritten** — amend or supersede with a new ADR. Before review,
  `noboard upkeep squash` collapses unpublished amend-chains; `noboard upkeep check-refs`
  validates every reference; `noboard upkeep renumber` defuses id collisions before a merge.
- `noboard list [type]` indexes the tree; `noboard browse` (or bare `noboard`) opens the TUI.
- **`/nb-validate <diff spec>`** (installed in `.claude/workflows/`) validates a diff against
  the constitution, every ADR, and the tied devlog, and fills glossary gaps — run it before
  publishing a review batch.

Read `noboard/constitution.md` before making structural or design decisions — it is the frame
the rest of the tree is written under.
<!-- noboard:end -->
