# CLAUDE.md

## Storage (rb2-db)

Storage is an embedded redb database behind the `rb2-db` wheel (`core/rb2-db`: PyO3
native module + pure-Python layer). After editing the crate's Rust, run `mise run db:dev`
(= `uv sync --reinstall-package rb2-db`) — a plain `uv sync` can leave a stale native module
in the venv. Rules that bite: a `WriteView` must never be held across an `await`, and a method
that opens its own write transaction must never be called inside `Database.awrite` (nested
`begin_write` deadlocks — factor a `_body_in(txn, ...)` helper instead). See
[ADR 0014](docs.old/adr/0014-storage-is-an-embedded-redb-file-per-agent-server.md).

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
  scopes: `serve`, `history`, `launcher`, `frontend`, `examples`, `adr`, `concepts`, `features`,
  `site`. E.g. `fix(serve): ...`.
- **Breaking changes** — append `!` before the colon (`refactor!:` / `feat(frontend)!:`) and/or add
  a `BREAKING CHANGE:` footer describing what breaks.
- **Description** — imperative mood, lower-case, no trailing period, concise.

Examples from this repo: `feat(serve): ragbits.create_app() with server-driven UI config`,
`fix(serve): OpenAI adapter never derives agent memory from the event log`,
`docs(adr): write the 46 rebuilt ADRs and the index`,
`refactor!: single ragbits package + adapter packages`.

## Documentation

The design record is plain markdown next to the code — no CLI, no identity notation. **The docs are
being rebuilt** (branch `refactor/extension-seam`): everything written before the rebuild is kept,
unbuilt, in **`docs.old/`**, and `docs/` grows page by page around the five integration kinds.

- **`docs.old/concepts/constitution.md`** — the frame: the concept ragbits serves, its principles,
  limits and drivers. Read it before making a structural or design decision.
- **`CONTEXT-MAP.md`** and one **`CONTEXT.md`** per bounded context (`core/`, `launcher/`,
  `identity/`, `extensions/`, `channels/`, `analytics/`) — the vocabulary. Use these words in code,
  comments and prose; each glossary's _Avoid_ lines name the retired spellings.
- **`docs/concepts/integration-kinds.md`** — the five ways something plugs into ragbits (adapter,
  extension, channel, provider, app hook); start here before writing any of them.
- **`docs/adr/`** — new decisions (0255 onward), indexed in `docs/adr/README.md`;
  **`docs.old/adr/`** — records 0001–0254, still in force unless a new record supersedes them.
- **`docs.old/`** — the previous concept pages, how-tos, tutorials and the hand-written stakeholder
  site (`docs.old/*.html`, still deployed from there).

Rules:

- Cite a decision as `ADR NNNN` in code and as `[ADR NNNN](docs/adr/NNNN-<slug>.md)` (or `docs.old/adr/…` for 0001–0254) in markdown.
  Number only; the title is in the file.
- A new decision is a new file `docs/adr/NNNN-<slug>.md` at the next free number, in the same form
  as its neighbours (title, `Status` / `Replaces` / `Carried by` header lines, the decision as
  built), added to `docs/adr/README.md` under its bounded context and to the *Rests on* list of the
  concept page that carries it. An accepted ADR is never rewritten — a change is a new ADR that
  supersedes it, and the old record's `Status` line says so.
- A term that changes meaning is changed in its `CONTEXT.md` in the same commit as the code.
- **`mise run docs:check`** (`bin/check_docs_refs.py`, also run in CI) fails on a relative markdown
  link that resolves to nothing, an `ADR NNNN` mention with no record behind it in `docs/adr/` or `docs.old/adr/`, or a leftover
  reference in the retired `@nb` notation. Run it before opening a PR that touches docs or comments.
- **`mise run docs:build`** (`mkdocs build --strict`, also run in CI) renders `docs/` as a site. A new
  page under `concepts/`, `features/` or `api_reference/` goes into `mkdocs.yml`'s `nav`; a link that
  leaves `docs/` is a GitHub URL.
- **`tests/test_docs_snippets.py`** executes every Python block on the site's Home page and in the
  tutorials and builds its app through `RagbitsApp.fastapi()`; a sample that stops matching the code fails
  the unit suite.
- Follow-up work is a GitHub issue, not a document in the tree.
