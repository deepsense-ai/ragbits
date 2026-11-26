# Contributing to Ragbits

Thank you for taking the time. This page covers setting up a checkout, the checks a change has to
pass, and the conventions the repository holds itself to.

## Set up

You need [mise](https://mise.jdx.dev), which installs the pinned Python, Node and uv, and a Rust
toolchain (`rustup`) for the launcher and the storage wheel.

```sh
git clone https://github.com/deepsense-ai/ragbits.git
cd ragbits
mise install
uv sync                         # every workspace package, editable, in one venv
(cd channels/web && npm ci)     # the web channel's workspace
```

No database service is needed: storage is an embedded file created on first run. After editing the
Rust in `core/rb2-db`, run `mise run db:dev`; a plain `uv sync` can leave a stale native module in
the venv.

Run an example to see everything working:

```sh
mise run examples               # pick one interactively
```

## Checks

Run these before opening a pull request. CI runs the same ones.

| What | Command |
| --- | --- |
| Lint, formatting, import boundaries | `mise run check` |
| Python tests | `mise run test` |
| Frontend tests | `mise run test:frontend` |
| Operator console tests | `mise run test:console` |
| Launcher tests | `mise run test:launcher` |
| Documentation references | `mise run docs:check` |
| Documentation site | `mise run docs:build` |

## Conventions

- **Commits** follow [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/):
  `fix(serve): ...`, `feat(frontend)!: ...`. The types and scopes in use are listed in
  [AGENTS.md](AGENTS.md).
- **Vocabulary** is defined in [CONTEXT-MAP.md](CONTEXT-MAP.md) and one `CONTEXT.md` per bounded
  context. Use those words in code, comments and prose; a term that changes meaning is changed in
  its `CONTEXT.md` in the same commit as the code.
- **Decisions** are recorded in [docs/adr/](docs/adr/README.md). A new decision is a new file at
  the next free number; an accepted record is never rewritten.
- **Integrations** come in a fixed set of kinds. Read
  [Integration kinds](docs/concepts/integration-kinds.md) before writing an adapter, extension,
  channel or provider.
- **Follow-up work** is a GitHub issue, not a document in the tree.

## Pull requests

Keep a pull request to one change, say what it does and how you checked it, and add or update
tests with the behaviour. If the change is user-visible, update the documentation in the same pull
request.

## Reporting security issues

Do not open a public issue for a vulnerability. See [SECURITY.md](SECURITY.md).

## Licence

By contributing you agree that your contribution is licensed under the [MIT licence](LICENSE).
