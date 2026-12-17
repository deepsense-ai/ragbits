# ragbits v2

> **Draft.** README DRAFT

> Each section below says what it will cover. Until it is filled in, the documentation is in
> [`website/pages/`](website/README.md), starting with [Your first agent](website/pages/tutorial-first-agent.md).

_Tagline and a one-paragraph pitch: v2 serves agents written with other SDKs to people, over
AG-UI, and records every conversation._

> **Which ragbits is this?** _A note placed before any install command: v2 is a new project that
> shares its name with [ragbits v1](https://github.com/deepsense-ai/ragbits/tree/main). v2 code
> imports `rb2`, v1 code imports `ragbits.*`. Links to the comparison below and to
> [Move from v1 to v2](website/pages/migration.md)._

## Features

_Four groups, each bullet linked to its page in `website/pages/`:_

### Bring your agent

_The six adapter packages, the agent function versus the class adapters (Claude, pi), subagents,
and writing an adapter._

### Put it in front of people

_The web chat and its branding, embedding `@ragbits/chat`, and the Slack, MCP and desktop
channels._

### Add features by installing a package

_A table of the `rb2-*` extensions by area: people and access, what the agent can use, in the
chat, quality._

### Run it

_The `ragbits` launcher and console, embedded storage (SQLite and PostgreSQL as options), and
the operator pages: access, rollouts, backup, retention._

## Install

_The `ragbits` command from the site's installer, then `uv add rb2 …` for an existing project.
Supported platforms and the Python version._

## Quick start

_Five steps condensed from [Your first agent](website/pages/tutorial-first-agent.md): create a
project with `ragbits init`, pick a model, read the agent function, `ragbits up`, add a tool and
a feature package._

### Already have an agent?

_The smallest `server.py` that serves an existing Pydantic AI agent, and how other SDKs differ._

## How it fits together

_The three layers (serving core, web channel, launcher) and the two histories each conversation
keeps. From [How ragbits v2 fits together](website/pages/docs.md)._

## ragbits v1 and v2

_A side-by-side table: what each is, what you write, the import, install, chat UI, storage,
features, and what the `ragbits` command means in each._

## Repository layout

_One row per top-level directory._

## Documentation

_Where to start in the website, reading it locally, and the coding-agent skills._

## Contributing

_Setting up a checkout. Checks and conventions are in [CONTRIBUTING.md](CONTRIBUTING.md)._

## License

ragbits is licensed under the [MIT License](LICENSE).

## Open questions before release

_For maintainers: the website address, PyPI publishing, and links in the docs that point at
`main`._
