<div align="center">

<img src="website/assets/rabbit.svg" alt="The ragbits rabbit" width="84">

<h1>Ragbits</h1>

*Serve agents from the SDK you already use, with a record of every conversation*

[Homepage](https://deepsense.ai/rd-hub/ragbits/) | [Documentation](https://ragbits.dev/) | [Contact](https://deepsense.ai/contact/)

<a href="https://trendshift.io/repositories/13966" target="_blank"><img src="https://trendshift.io/api/badge/repositories/13966" alt="deepsense-ai%2Fragbits | Trendshift" style="width: 250px; height: 55px;" width="250" height="55"/></a>

[![GitHub stars](https://img.shields.io/github/stars/deepsense-ai/ragbits?style=flat)](https://github.com/deepsense-ai/ragbits/stargazers)
[![PyPI - License](https://img.shields.io/pypi/l/rb2)](https://pypi.org/project/rb2)
[![PyPI - Version](https://img.shields.io/pypi/v/rb2)](https://pypi.org/project/rb2)
[![PyPI - Python Version](https://img.shields.io/pypi/pyversions/rb2)](https://pypi.org/project/rb2)

**[Features](#features) · [Install](#install) · [Quick start](#quick-start) · [v1 vs v2](#ragbits-v1-and-v2) · [Docs](#documentation) · [Contributing](#contributing)**

</div>

---

You write the agent with the SDK you already use: Pydantic AI, the OpenAI Agents SDK, the Claude
Agent SDK, LangGraph, pi or ragbits v1. ragbits v2 serves it to people. It streams each turn to a
web chat or Slack over the [AG-UI protocol](https://github.com/ag-ui-protocol/ag-ui),
records everything the person saw, and lets you add features such as sign-in, feedback, memory and
evaluations by installing a package.

<p align="center">
  <img src="website/assets/tour/chat-home.webp" alt="The ragbits v2 web chat" width="760">
</p>

> [!NOTE]
> **Which ragbits is this?** This branch is ragbits **v2**, a new project that shares the name with
> [ragbits v1](https://github.com/deepsense-ai/ragbits/tree/main) (the `main` branch). v1 is a
> library for building RAG pipelines and agents; v2 serves agents built with the SDK you choose. v2
> code imports `rb2`, v1 code imports `ragbits.*`, and the two can run side by side.
> [How they compare](#ragbits-v1-and-v2) · [Move from v1 to v2](https://ragbits.dev/migration.html)

## Features

### 🔌 Bring your agent

- **Six agent SDKs** – One adapter package per SDK turns its native events into AG-UI and keeps its
  memory per conversation: `rb2-adapters-pydantic`, `rb2-adapters-openai`, `rb2-adapters-claude`,
  `rb2-adapters-langgraph`, `rb2-adapters-pi`, and `rb2-adapters-ragbits` for v1 code.
  [Setting up an agent](https://ragbits.dev/agents.html)
- **Plain SDK code** – For Pydantic AI, OpenAI Agents, LangGraph and v1 agents, you write one async
  function that receives the message, both histories, who is asking and their settings, and yields
  the SDK's own events, with no AG-UI code of your own. Claude and pi plug in as a ready-made
  adapter class.
- **Subagents across SDKs** – One agent can hand part of a turn to another, written in the same SDK
  or a different one, and the person watches the delegated run in the chat.
  [Subagents](https://ragbits.dev/subagents.html)
- **Write your own adapter** – If your framework isn't listed, add an adapter for it.
  [Write an adapter](https://ragbits.dev/write-an-adapter.html)

### 💬 Put it in front of people

- **Web chat** – A full-page chat that replays every conversation exactly, branded from Python
  (title, logo, welcome text, starter questions, themes).
  [Channels](https://ragbits.dev/channels.html) · [Themes](https://ragbits.dev/themes.html)
- **Embed it in your product** – As a page, a panel or a popup button with the `@ragbits/chat` React
  package. [Embed the chat](https://ragbits.dev/embed.html)
- **Slack, MCP and desktop** – Answer in Slack, serve your tools to MCP clients such as Claude
  Desktop or an IDE, or put the agent one hotkey away in a desktop app.
  [Slack](https://ragbits.dev/channel-slack.html) · [MCP](https://ragbits.dev/channel-mcp.html) ·
  [Desktop](https://ragbits.dev/channel-desktop.html)

### 🧩 Add features by installing a package

Each feature is its own `rb2-*` distribution. Most turn on with their defaults when installed; a
file in your project's `extensions/` folder configures them. A few need configuration first, such as
memory (an encryption key) and auth (a sign-in provider). [All
extensions](https://ragbits.dev/extensions.html)

| Area | Packages |
| --- | --- |
| People and access | [auth](https://ragbits.dev/ext-auth.html) (GitHub, Google, Slack sign-in), [permissions](https://ragbits.dev/ext-permissions.html), [shares](https://ragbits.dev/ext-shares.html), [settings](https://ragbits.dev/ext-settings.html), [onboarding](https://ragbits.dev/ext-onboarding.html) |
| What the agent can use | [memory](https://ragbits.dev/ext-memory.html), [connections](https://ragbits.dev/ext-connections.html) (tools that call other services with a per-person credential), [skills](https://ragbits.dev/ext-skills.html), [files](https://ragbits.dev/ext-files.html), [vector store](https://ragbits.dev/ext-vector-store.html), [voice](https://ragbits.dev/ext-voice.html), [workflows](https://ragbits.dev/ext-workflows.html) |
| In the chat | [feedback](https://ragbits.dev/ext-feedback.html), [bug reports](https://ragbits.dev/ext-bugreports.html), [search](https://ragbits.dev/ext-search.html), [breakdown](https://ragbits.dev/ext-breakdown.html), [pets](https://ragbits.dev/ext-pets.html) |
| Quality | [evaluations](https://ragbits.dev/ext-evaluations.html) (custom metrics and LLM judges), [simulations](https://ragbits.dev/ext-simulations.html) (simulated users), [annotations](https://ragbits.dev/ext-annotations.html), [analytics](https://ragbits.dev/ext-analytics.html), [experiments](https://ragbits.dev/ext-experiments.html), [OpenTelemetry](https://ragbits.dev/ext-otel.html) |

When none fits, [build your own extension](https://ragbits.dev/tutorial-build-extension.html).

<details>
<summary>📸 <b>See some of them in the chat</b></summary>
<br>

| Memory | Connected tools |
| --- | --- |
| <img src="website/assets/tour/memory-panel.webp" alt="Memory panel" width="380"> | <img src="website/assets/tour/connections-tool-call.webp" alt="A connected tool call" width="380"> |
| **Files** | **Feedback** |
| <img src="website/assets/tour/files-card.webp" alt="A generated file card" width="380"> | <img src="website/assets/tour/feedback-reason.webp" alt="Feedback with a reason" width="380"> |

</details>

### 🚀 Run it

- **One command to start** – The `ragbits` launcher runs your project, restarts it when it fails and
  serves the chat at `/` and an operator console at `/admin/`. [Run a
  project](https://ragbits.dev/operate.html)
- **No database to set up** – Conversations are kept in an embedded file created on first run.
  SQLite and PostgreSQL are options. [Configure a
  deployment](https://ragbits.dev/operate-configure.html)
- **Operate it** – Manage users and roles, change config values while the app runs, roll out a new
  build to a share of people, back up and restore, and purge old conversations.
  [Access](https://ragbits.dev/operate-access.html) ·
  [Rollouts](https://ragbits.dev/operate-rollouts.html) ·
  [Backup](https://ragbits.dev/operate-backup.html) ·
  [Retention](https://ragbits.dev/retention.html)

<details>
<summary>🖥️ <b>See the operator console</b></summary>
<br>

| Overview | Evaluations |
| --- | --- |
| <img src="website/assets/tour/console-overview.webp" alt="Console overview" width="380"> | <img src="website/assets/tour/evaluations-run.webp" alt="An evaluation run" width="380"> |
| **Analytics** | **Simulations** |
| <img src="website/assets/tour/analytics-console.webp" alt="Analytics in the console" width="380"> | <img src="website/assets/tour/simulations-run.webp" alt="A simulation run" width="380"> |

</details>

## Install

ragbits v2 runs on Linux and macOS (x86_64 or arm64), and on Windows inside WSL. You need two
things: the `ragbits` command, which runs your project, and the Python packages your code imports.

```sh
# The ragbits command (also installs uv if it is missing)
curl -fsSL https://ragbits.dev/init | bash -s -- --install-only
```

Follow any PATH instructions the installer prints. You can also build the command from a checkout
(`mise run dev` or `cargo build -p ragbits`, see [Contributing](#contributing)). Run without
`--install-only`, the same script also creates a project and can open it in Claude Code, Codex or
pi.

For a new project, `ragbits init` in the [quick start](#quick-start) installs the Python packages
for you. To add ragbits to a Python project you already have (Python 3.10 or later):

```sh
uv add rb2 rb2-adapters-pydantic   # or rb2-adapters-openai, -claude, -langgraph, -pi, -ragbits
```

## Quick start

Condensed from [Your first agent](https://ragbits.dev/tutorial-first-agent.html), a 15-minute
tutorial.

**1. Create a project.**

```sh
ragbits init --name helpdesk --framework pydantic_ai
cd helpdesk
```

`ragbits init` with no flags runs a wizard instead. The other scaffold options are `openai_agents` and
`claude_agent`; Claude needs the `claude` CLI installed and signed in. You get `server.py` (the
app), `agent.py` (plain Pydantic AI), `config.py` (every value the project reads), an `extensions/`
folder and `.env`. The coding-agent skills are installed too (see [Documentation](#documentation)).

**2. Pick a model.** Set `OPENAI_API_KEY` in `.env`, or try it with no key:

```sh
echo PYDANTIC_AI_MODEL=test >> .env   # synthetic replies, no provider called
```

**3. Read the agent function** in `server.py`. It runs one turn and yields Pydantic AI's own
events. The adapter translates them and stores the agent's memory.

```python
from rb2.adapters.pydantic import build_input


@app.agent(name="helpdesk")
async def handle_turn(
    user_input: str,
    agui_history: list[Any],
    agent_history: list[ModelMessage],
    user_context: rb2.UserContext,
    settings: dict,
) -> AsyncIterator[AgentStreamEvent | AgentRunResultEvent]:
    async with agent.run_stream_events(build_input(user_input, user_context), message_history=agent_history) as events:
        async for event in events:
            yield event
```

**4. Run it.**

```sh
ragbits up
```

- **Chat:** open <http://localhost:8000/> and send a message.
- **Console:** <http://localhost:8000/admin/>. First open the one-time **Create the application
  owner** link the terminal prints, and create your account within 30 minutes. Each start prints a
  new link; under `ragbits up -d` it is in `.ragbits/state/server.log`.
- **Port 8000 taken?** Set `RAGBITS_PORT` ([ports](https://ragbits.dev/operate.html)).

**5. Add a tool and a feature.** Tools are the SDK's own. Add one to `agent.py`:

```python
@agent.tool_plain
def order_status(order_id: str) -> str:
    """Look up an order by its id (like A-1042) and return its delivery status."""
    return {"A-1042": "shipped"}.get(order_id, "no such order")
```

Then stop the launcher with Ctrl+C, install a feature and start it in the background:

```sh
uv add rb2-feedback
ragbits up -d --wait   # apply later edits with ragbits restart --wait
ragbits status --json  # launcher and project status
ragbits logs           # its log, while it runs in the background
```

- Every reply now has thumbs up and down.
- The chat shows a card when the model calls the tool. The test model calls it with made-up
  arguments; use a real model to look up order A-1042.

> [!WARNING]
> `ragbits init` writes `RAGBITS_AUTH_DISABLED=1` into `.env`, so every local request shares one
> development identity. Remove that line and add [sign-in](https://ragbits.dev/ext-auth.html) before
> other people use the app.

### 🤖 Already have an agent?

Any directory with a `server.py` is a project. This is the smallest one, with a Pydantic AI agent:

```python
import os
from collections.abc import AsyncIterator
from typing import Any

import rb2
from pydantic_ai import Agent
from rb2.adapters.pydantic import build_input
from rb2.web import WebChannel

agent = Agent(
    os.environ.get("PYDANTIC_AI_MODEL", "openai:gpt-4o-mini"),
    instructions="You are a helpful assistant.",
    defer_model_check=True,  # start without OPENAI_API_KEY; the first turn says what is missing
)

app = rb2.create_app().add_channel(
    # The launcher passes the built chat UI in RAGBITS_FRONTEND_DIST; without it, the app has no UI.
    WebChannel().set_frontend(os.environ.get("RAGBITS_FRONTEND_DIST"))
)


@app.agent(name="assistant")
async def assistant(user_input, agui_history, agent_history, user_context, settings) -> AsyncIterator[Any]:
    async with agent.run_stream_events(build_input(user_input, user_context), message_history=agent_history) as events:
        async for event in events:
            yield event


if __name__ == "__main__":
    app.run()
```

Then, in that directory:

1. `uv init` (skip it if there is a `pyproject.toml` already), then
   `uv add rb2 rb2-adapters-pydantic`.
2. Put `OPENAI_API_KEY` in a `.env` beside `server.py`, or `PYDANTIC_AI_MODEL=test` to try it with
   no key. The launcher loads that file.
3. `ragbits up`. Sign-in is on here, so create the owner through the one-time link (as in step 4)
   and sign in before you chat.

> [!TIP]
> To test without the launcher:
>
> ```sh
> RAGBITS_AUTH_DISABLED=1 PYDANTIC_AI_MODEL=test uv run server.py
> ```
>
> It serves only the AG-UI endpoint (`POST /agui`) on port 8100, with no chat UI or console. Without
> `RAGBITS_AUTH_DISABLED=1`, every request gets 401.

OpenAI Agents, LangGraph and v1 agents use the same function with `framework=` set
(`openai_agents`, `langgraph`, `ragbits`). Claude and pi use an adapter class instead. Each SDK's
shape is in [Setting up an agent](https://ragbits.dev/agents.html).

## How it fits together

| Layer | What it is | You touch it when |
| --- | --- | --- |
| **Serving core** (`rb2`) | `rb2.create_app()`: your agents behind one adapter per SDK, the conversation record, the AG-UI endpoint and the HTTP API. | Always: your `server.py` builds one app. |
| **Web channel** (`@ragbits/chat`) | The React chat that turns the AG-UI stream into the transcript. Full page, embedded panel or popup. | You brand it, embed it or ship an extension's UI into it. |
| **Launcher** (`ragbits`) | A Rust binary that runs one project, supervises its processes, proxies them and serves the operator console. | You run `ragbits init` and `ragbits up`, or open the console. |

Every conversation keeps two histories. `agui_history` is what the person saw, and replaying it
rebuilds the transcript exactly; sharing, search, analytics and evaluations read it.
`agent_history` is what the model remembers, in the SDK's own format. ragbits never derives one
from the other. [How ragbits v2 fits together](https://ragbits.dev/docs.html)

## ragbits v1 and v2

| | ragbits v1 (`main`) | ragbits v2 (this branch) |
| --- | --- | --- |
| What it is | A library of building blocks for GenAI apps: prompts, LLM calls, document search, agents | A server that puts agents built with other SDKs in front of people |
| You write | Your pipeline with ragbits' own `Prompt`, `LiteLLM`, `DocumentSearch` and `Agent` | Your agent in Pydantic AI, OpenAI Agents, Claude Agent SDK, LangGraph, pi or v1 |
| Python import | `ragbits.*` (`ragbits.core`, `ragbits.agents`) | `rb2` (`rb2.web`, `rb2.feedback`) |
| Install | `pip install ragbits` | `uv add rb2 rb2-adapters-<sdk>`, plus the `ragbits` launcher |
| Chat UI | `ragbits-chat`, a `ChatInterface` you subclass | Web chat, embeddable widget, Slack, MCP and desktop channels |
| Conversation storage | Optional history persistence | Every turn recorded in an embedded database, replayable |
| Features | Modules in the library: vector stores, ingestion, guardrails, evaluation | Packages you install: sign-in, feedback, memory, evaluations, and more |
| `ragbits` command | The v1 CLI for prompts and vector stores | The launcher: `ragbits init`, `ragbits up` |

Both have a command called `ragbits`, so check which one your environment runs: `which ragbits` and
`ragbits --version`. Your v1 agent or `ChatInterface` can run behind v2 through
`rb2-adapters-ragbits` with a new `server.py` as its entry point: see [Move from v1 to
v2](https://ragbits.dev/migration.html).

## Repository layout

| Path | What it is |
| --- | --- |
| `core/rb2/` | The serving core (`rb2`). `core/rb2-db/` is its embedded storage (redb, built in Rust). |
| `adapters/` | One adapter package per agent SDK. |
| `extensions/` | The installable features, one `rb2-*` package each, with their providers (`rb2-auth-github` beside `rb2-auth`). |
| `channels/` | `web/` (the chat frontend's npm workspace), `rb2-slack/`, `rb2-mcp/`, `rb2-desktop/`. |
| `launcher/` | The `ragbits` launcher (Rust) and its operator console. |
| `examples/` | Runnable projects: the same travel agent on several SDKs, an extension tour, a multi-agent concierge and more. See [examples/README.md](examples/README.md). |
| `skills/` | Skills for coding agents that build on ragbits v2. |
| `website/` | The documentation site, one Markdown page per topic in `website/pages/`. |

## Documentation

The documentation lives at [ragbits.dev](https://ragbits.dev/), built from
[`website/pages/`](website/README.md). Start with:

- [Your first agent](https://ragbits.dev/tutorial-first-agent.html), the tutorial behind the quick
  start
- [How ragbits v2 fits together](https://ragbits.dev/docs.html), the overview and the six ways to
  integrate
- [Setting up an agent](https://ragbits.dev/agents.html) and
  [Extensions](https://ragbits.dev/extensions.html)
- [Run a project](https://ragbits.dev/operate.html) and the [CLI
  reference](https://ragbits.dev/cli.html)
- [Build an extension](https://ragbits.dev/tutorial-build-extension.html)

To read it locally, run `mise run website` and open <http://localhost:8400/>.

**Coding agents.** `ragbits skills` installs [skills](skills/README.md) for Claude Code, Codex and
pi into your project, so your coding agent knows the v2 API. `ragbits init` does this for you.

## Contributing

Set up a checkout with [mise](https://mise.jdx.dev) and a Rust toolchain, then run an example
behind the launcher:

```sh
git clone https://github.com/deepsense-ai/ragbits.git && cd ragbits
git switch v2                         # main is ragbits v1
mise install                          # the pinned Python, Node and uv
uv sync                               # every workspace package, editable, in one venv
(cd channels/web && npm ci)           # the web channel's workspace
echo PYDANTIC_AI_MODEL=test > .env    # or OPENAI_API_KEY=... for real answers
mise run dev                          # builds the launcher, chat and console; chat on :8000
```

[CONTRIBUTING.md](CONTRIBUTING.md#run-it) explains what `mise run dev` starts and how to run another
example. After editing the `rb2-db` Rust, run `mise run db:dev`. Before writing an adapter,
extension or channel, read [Six ways to integrate](https://ragbits.dev/docs.html). Before a pull
request, run `mise run check` and `mise run test` (and `mise run docs:check` for docs).
[CONTRIBUTING.md](CONTRIBUTING.md) lists every check a pull request has to pass, and the commit and
vocabulary conventions. Questions and ideas go to
[GitHub Issues](https://github.com/deepsense-ai/ragbits/issues); report security issues as described
in [SECURITY.md](SECURITY.md).

## License

ragbits is licensed under the [MIT License](LICENSE).
