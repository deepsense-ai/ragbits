# AGENTS.md

## Storage (rb2-db)

Storage is an embedded redb database behind the `rb2-db` wheel (`core/rb2-db`: PyO3
native module + pure-Python layer). After editing the crate's Rust, run `mise run db:dev`
(= `uv sync --reinstall-package rb2-db`) — a plain `uv sync` can leave a stale native module
in the venv. Rules that bite: a `WriteView` must never be held across an `await`, and a method
that opens its own write transaction must never be called inside `Database.awrite` (nested
`begin_write` deadlocks — factor a `_body_in(txn, ...)` helper instead).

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
  scopes: `serve`, `history`, `launcher`, `frontend`, `examples`, `concepts`, `features`,
  `site`. E.g. `fix(serve): ...`.
- **Breaking changes** — append `!` before the colon (`refactor!:` / `feat(frontend)!:`) and/or add
  a `BREAKING CHANGE:` footer describing what breaks.
- **Description** — imperative mood, lower-case, no trailing period, concise.

Examples from this repo: `feat(serve): ragbits.create_app() with server-driven UI config`,
`fix(serve): OpenAI adapter never derives agent memory from the event log`,
`refactor!: single ragbits package + adapter packages`.

## Documentation

The design record is plain markdown next to the code — no CLI, no identity notation. The
documentation people read is the website: one Markdown page per topic in `website/pages/`.

- **`CONTEXT-MAP.md`** and one **`CONTEXT.md`** per bounded context (`core/`, `launcher/`,
  `extensions/`, `extensions/rb2-auth/`, `extensions/rb2-analytics/`, `channels/`) — the vocabulary. Use these words in code,
  comments and prose; each glossary's _Avoid_ lines name the retired spellings.
- **`website/pages/docs.md`** (*Six ways to integrate*) — the ways something plugs into ragbits
  (adapter, extension, channel, theme, provider, app hook); start here before writing any of them.
- **`website/`** — the public documentation. A page is `website/pages/<name>.md` (front matter, then
  Markdown), wrapped by `website/layouts/` and built by `bin/build_website.py`; `website/README.md`
  says how to edit one and lists every page.

Rules:

- There is no decision record in this repository: do not cite `ADR NNNN` numbers in code,
  comments or prose. Say the reason itself where a reason is needed.
- A term that changes meaning is changed in its `CONTEXT.md` in the same commit as the code.
- **`mise run docs:check`** (`bin/check_docs_refs.py`, also run in CI) fails on a relative markdown
  link that resolves to nothing or a leftover
  reference in the retired `@nb` notation. Run it before opening a PR that touches docs or comments.
- **`mise run website`** builds and serves the site on :8400, rebuilding on edit;
  **`mise run website:build`** (also run in CI) only builds it, into `dist/website`. A new page goes
  into `NAV` in `website/assets/site.js` and the table in `website/README.md`; links between pages
  use the served names (`extensions.html#anchor`).
- Follow-up work is a GitHub issue, not a document in the tree.
