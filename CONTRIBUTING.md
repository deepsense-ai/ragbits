# Contributing to Ragbits

Thank you for taking the time. This page covers setting up a checkout, the checks a change has to
pass, and the conventions the repository holds itself to.

Read the [public API conventions](API_CONVENTIONS.md) before changing an import, signature,
feature payload, HTTP client or CLI command.

## Set up

You need [mise](https://mise.jdx.dev), which installs the pinned Python, Node and uv, and a Rust
toolchain (`rustup`), which builds the launcher and the `rb2-db` storage wheel. ragbits v2 lives on
the `v2` branch; `main` is ragbits v1.

```sh
git clone https://github.com/deepsense-ai/ragbits.git
cd ragbits
git switch v2
mise install                    # the pinned Python, Node and uv
uv sync                         # every workspace package, editable, in one venv
(cd channels/web && npm ci)     # the web channel's workspace
```

No database service is needed: storage is an embedded file created on first run. After editing the
Rust in `core/rb2-db`, run `mise run db:dev`; a plain `uv sync` can leave a stale native module in
the venv.

## Run it

```sh
echo PYDANTIC_AI_MODEL=test > .env    # or OPENAI_API_KEY=... for real answers
mise run dev                          # trip_concierge behind the launcher
```

`mise run dev` builds the launcher (`target/debug/ragbits`, which mise puts on your PATH), the chat
and the operator console, then runs `examples/trip_concierge` behind the launcher with a
development sign-in server. It prints its addresses: the chat at <http://localhost:8000/>, the
console at <http://localhost:8000/admin/> and the issuer on :9000. When a port is taken it takes
the next free one and says so. Open the one-time **Create the application owner** link it prints to
create your account.

Run another example with `mise run dev <example>`, for example `mise run dev extension_tour`.
`mise run examples` lists the examples that run on their own, without the launcher.

Write only the values you need into `.env`. Copying `.env.example` whole brings in values of `0` and
`1`, and mise then masks every `0` and `1` in task output, including the ports and the owner link.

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
| Documentation site | `mise run website:build` |

## Conventions

- **Commits** follow [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/):
  `fix(serve): ...`, `feat(frontend)!: ...`. The types and scopes in use are listed in
  [AGENTS.md](AGENTS.md).
- **Vocabulary** is defined in [CONTEXT-MAP.md](CONTEXT-MAP.md) and one `CONTEXT.md` per bounded
  context. Use those words in code, comments and prose; a term that changes meaning is changed in
  its `CONTEXT.md` in the same commit as the code.
- **Integrations** come in a fixed set of kinds. Read
  [Six ways to integrate](website/pages/docs.md) before writing an adapter, extension,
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

## Use an unreleased commit

An application can take the `@ragbits/*` npm packages and the Python packages from a commit of this
repository, to try a change before its release. The launcher is not covered: it is a binary and
needs a build. `git` must be installed wherever the application is.

### npm packages

```json
{
  "dependencies": {
    "@ragbits/chat": "git+https://github.com/deepsense-ai/ragbits.git#<sha>::path:channels/web/packages/chat",
    "@ragbits/skills": "git+https://github.com/deepsense-ai/ragbits.git#<sha>::path:extensions/rb2-skills/src/rb2/skills/ui"
  }
}
```

The built files are not in git. Each package's `prepare` script builds them during the install, so:

- Use npm 11.13 or newer, also in CI and in images. Node 22 comes with npm 10, which fails with `ENOENT`.
- Add `allow-git=root` to the application's `.npmrc`. npm 12 refuses git dependencies without it.
- Give the full 40-character commit SHA. With a branch name or a short SHA npm looks in the wrong folder.
- Do not install with `--ignore-scripts`. It succeeds, but leaves the packages without `dist`.
- Take every `@ragbits/*` package you use from the same commit, including `@ragbits/agui` and
  `@ragbits/agui-react` when the change touches them. Any other comes from the npm registry.
- The commit must contain `channels/web/scripts/prepare-from-git.mjs`. For an extension's package, the
  version in its `package.json` must also be on npm already, because npm takes the peers from there
  while it prepares the package.

npm then warns that the packages' `prepare` scripts are not covered by `allowScripts`. They have
already run by that point, so there is nothing to approve.

A new public package needs the same `prepare` script as its neighbours. CI checks that, and installs
the chat and one extension from every commit. `npm --prefix channels/web run smoke:git` does the same
for your last local commit.

### Python packages

```toml
[project]
dependencies = ["rb2-skills"]

[tool.uv]
override-dependencies = ["rb2-db==2.0.0rc2"]

[tool.uv.sources]
rb2-skills = { git = "https://github.com/deepsense-ai/ragbits", rev = "<sha>", subdirectory = "extensions/rb2-skills" }
```

uv takes the other `rb2` packages it depends on from the same commit. Give every `rb2` package your
project lists its own entry in `[tool.uv.sources]`: one without an entry that no package from the
commit depends on comes from PyPI, without a warning.

`rb2-db` is written in Rust and would be compiled on every machine, so when the commit does not change
it, the override keeps the released wheel. A package installed this way has no `ui/dist/runtime`, so
the stock chat cannot load the extension's UI from it.

## Building and releasing packages

**Packages** runs on pushes to `main`, `public/v2`, `v2`, `v2/**`, and `release/v2`. Run it manually to
build the same artifacts for another ref. Neither path publishes. The `pypi` artifact contains
one sdist per workspace member, portable wheels, and six CPython 3.10+ abi3 wheels for `rb2-db`.
Both x86-64 and ARM64 are covered on macOS, glibc 2.28+ and musl 1.2+. The installer uses a
static launcher on Linux. The desktop app ships as a universal Mac binary and two glibc Linux
binaries. GitHub Actions caches Rust dependencies, native compilation, uv and npm downloads.

### Build extension wheels with their UI

Run these commands from a clean checkout with Node 22, npm and uv. The library build and
consumer smoke test exercise the three React and protocol packages and all 13 extension UIs.
They are optional when you only need Python wheels.

```sh
npm --prefix channels/web ci
npm --prefix channels/web run build:lib
npm --prefix channels/web run smoke
npm --prefix channels/web run build:runtime
uv run --no-project --python 3.12 --with packaging python bin/release_packages.py build dist/python
```

The library build clears each UI's `dist/`. Run `build:runtime` **after** it so the wheel includes
`ui/dist/runtime/manifest.json`, `index.js` and any `style.css`. The launcher panel, when supplied,
is a separate HTML file. For a newly scaffolded UI, [update the npm lockfile](website/pages/chat-plugins.md#package-ui)
with `npm --prefix channels/web install` before using `ci`.

The Python command builds sdists and portable wheels. The workflow adds the six native
`rb2-db` wheels before running `release_packages.py check`, which also checks for the runtime
manifest and script. The Packages workflow, Cloud Build and `mise run site:build` compile the
runtime modules automatically. The consumer smoke test installs local npm tarballs.
None of these steps publishes to npm.

### Download a private Cloud Build

With `uv` and an authenticated `gcloud`, run this from the checkout using a project approved for
the source code. Enable Cloud Build and billing first. The submitting account needs permission
to submit builds, use the build identity, stage source and read results. The build identity needs
read/write access to the private bucket and permission to write logs.

```sh
bin/cloud_packages.py --project PROJECT_ID --account EMAIL
```

This submits tracked working files from the package directories, including uncommitted edits.
Stage new files with `git add` first. The command leaves the active login unchanged. It builds
only the Python distributions, checks them, and downloads them to a new `dist/cloud/<run-id>/`.
It never publishes. GitHub Actions builds and smoke-tests the release separately on native hosts.

Use `--region REGION` for a regional worker or `--bucket BUCKET_NAME` for an existing private
bucket instead of `PROJECT_ID_cloudbuild`. Pass the full build identity with `--service-account`.
On a Mac with Xcode Command Line Tools, install both Rust targets with
`rustup target add aarch64-apple-darwin x86_64-apple-darwin`. The script builds both macOS
wheels locally because linking CoreFoundation requires the Apple SDK. From another host,
supply both matching wheels with `--macos-wheels DIRECTORY`. The 32-vCPU Cloud Build worker
cross-compiles the four Linux targets and checks the combined release.
Linux wheels are reused under `ragbits/cache/` when the database sources, Cargo lockfile and
build scripts match. Use `--no-cache` to skip reads and writes. Restrict bucket writers to trusted
identities. Source archives, cached wheels and `ragbits/builds/` outputs persist in Cloud Storage
and incur storage charges until deleted or expired by bucket lifecycle rules.

### Host the documentation and installer

The [deployment guide](deploy/site/README.md) covers building the docs from a release tag, testing
`/init` and `/version`, and promoting a verified site through Cloud CDN.

### Publish a release

1. In GitHub **Settings → Environments**, create `pypi` and `npm` in `deepsense-ai/ragbits`. Under
   **Deployment branches and tags**, allow only release tags matching `v2.*` for both environments. Protect those
   tags with a repository ruleset that restricts creation, updates and deletion to release managers.
2. From the repository root, list the projects the release workflow builds. Repeat this check
   whenever workspace membership changes.

   ```sh
   PYTHONPATH=bin uv run --no-project --python 3.12 python -c \
     'from build_site import workspace_projects; print(*sorted(workspace_projects()), sep="\n")'
   ```

3. For **each** existing project, open **Manage → Publishing** on PyPI and
   [add a GitHub publisher](https://docs.pypi.org/trusted-publishers/adding-a-publisher/).
   For a new project, [add a pending publisher](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/)
   under your PyPI account's **Publishing** settings and enter the exact project name from step 2.
   In both cases set owner to `deepsense-ai`, repository to `ragbits`, workflow filename to
   `packages.yml` and environment to `pypi`. Verify all four fields before tagging.
4. Align the Python and npm versions. Check CI, **Packages** and **npm v2** on the intended commit.
   [Configure the npm publishers](#publish-npm-packages) before tagging.
5. Push a tag consisting of `v` and the exact Python version. A stable tag such as `v2.0.0`
   creates a full GitHub release and publishes to production PyPI and npm. A release candidate
   such as `v2.0.0rc1` creates a GitHub prerelease, publishes the candidate to production PyPI
   and stages the npm packages for approval. Its npm and Cargo version is `2.0.0-rc.1`.

Only the publish job can request a PyPI OIDC token. It downloads the validated artifact without
checking out or compiling source. If an upload stops partway through, fix publisher access and
rerun the failed job on the original run. `uv publish --check-url` checks existing files before
retrying. Never replace a published file with different contents under the same version.

### Publish npm packages

The [npm v2 workflow](.github/workflows/publish-npm-v2.yml) builds, smoke-tests and scans the
public libraries and extension UIs on branch pushes. Download the `npm-packages` artifact to
inspect the tested tarballs. The [package list](bin/release_npm.py) must match the complete set
of archives. Review any new package and its publishing permissions before adding it.

For each listed `@ragbits/*` package, configure a [GitHub trusted publisher](https://docs.npmjs.com/trusted-publishers/)
on npm with owner `deepsense-ai`, repository `ragbits`, workflow filename `publish-npm-v2.yml` and
environment `npm`. Enable direct publishing. Staging is included. Leave dist-tag management disabled.
Complete the first successful publish within two days of setup or the configuration expires.
Keep the v1 publishers separate.

A matching v2 release tag starts a job for each checked archive. Each job verifies the SHA-256
digest and authenticates with OIDC. Stable versions publish directly to `latest` with no approval
step. Release candidates are [staged for approval](https://docs.npmjs.com/staged-publishing/)
under `next`, except for `v2.0.0rc2`, which is staged under `latest`.
Review the complete candidate batch in **Staged Packages**, verify the version and
dist-tag, and approve with 2FA. If a job fails, check what reached npm and rerun only failed jobs
after correcting access.
