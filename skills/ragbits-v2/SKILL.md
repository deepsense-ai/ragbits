---
name: ragbits-v2
description: Orientation for any work on a ragbits v2 (package rb2) application, and the way to turn a short description ("build me a tool that…") into a running app — the questions to ask, the defaults, the build order. Also what the framework is, its vocabulary, the six integration kinds, which module to import from, the CLIs, and which sibling ragbits skill to load. Use first whenever someone says what they want built, or a task touches `import rb2`, `rb2.ext`, `rb2-*` packages, server.py of a ragbits app, or the words agent, adapter, extension, channel or provider in a ragbits v2 project.
---

# ragbits v2

ragbits v2 serves **agent conversations**. A user talks to an agent written with any supported SDK
(Pydantic AI, OpenAI Agents, Claude Agent SDK, ragbits v1, pi) through one wire contract, the
[AG-UI protocol](https://github.com/ag-ui-protocol/ag-ui) over SSE, and one React chat UI. Everything
the user saw is recorded, so a conversation can be replayed, shared, cancelled, erased and analysed
without the agent's cooperation. The recorded conversation is the source of truth.

The Python packages live under **`rb2`**: `import rb2`, `rb2.ext`, `rb2.feedback`; the
distributions are `rb2`, `rb2-feedback`, `rb2-adapters-pydantic`. Write those names in code. ragbits
v1 keeps its own `ragbits.*` names and installs beside them for the v1 adapter.

Storage is an embedded database file per agent server (`.ragbits/ragbits.redb` in dev). There is no
database service to start.

## Build an app from a description

Use this when someone says what they want and expects a running app. `curl -fsSL <site>/init | bash`
ends here: the project is scaffolded and installed, and you open in it.

### Ask

1. Unless they have already said it, ask one open question and nothing else: **"What do you want
   to build?"** No menu, no examples, no list of what you can do.
2. Read the answer for three things: **what goes in** (what the person types, which documents or
   data they hand over), **what the agent works out**, and **what the person sees** in the answer.
   When the answer covers all three, build. Ask nothing more.
3. When one is missing, ask for it: one question per message, in the words of their work ("What
   documents should it receive?", "What should it show the person checking the invoice?"), three
   questions at most. Then build.
4. Never ask about technology: SDK, model, storage, file formats, ports, names, sign-in. Those are
   the defaults below. Never ask for approval of a plan.

Everything they said has to land in the project: its title and welcome text, the starter prompts,
the agent's instructions, the tools' names and fields, the wording of the answer. A project that
would look the same for a different description is wrong.

### Defaults

| Decision | Default |
| --- | --- |
| SDK and model | The ones the project was scaffolded with (`CLAUDE.md` / `AGENTS.md` names the SDK, `.env` overrides the model in `config.py`). Do not switch. |
| Shape | One agent, the web chat, run under the launcher. No extensions, sign-in, export or second agent unless asked for. |
| Documents | The person attaches them in the chat (`app.set_uploads(...)`), and the model reads them as they are. No parsing library, index or vector store. See `ragbits-agent-setup`, "Documents the person attaches". |
| Numbers | Every figure in an answer comes out of a tool written in Python. The model reads the values out of the sources and passes them in; the tool multiplies, sums and compares. See `ragbits-agent-setup`, "The agent's own tools". |
| Sources | Each figure is named with where it was read: the document, and its line, clause or section number. |
| Later documents | A document added later in the conversation is read with the earlier ones. The instructions say which one wins (a later signed document that replaces part of an earlier one applies from its effective date) and the answer says what changed and why. |
| Missing input | The agent says exactly what it needs: which rate, date or document. It never fills a gap with a guess, and a tool given an incomplete input returns what is missing, not a number. |
| Look | Title, welcome and two or three starter prompts in the person's words (`ragbits-channels`). |

### Build

Aim for a few minutes. The skills are the reference: do not read the installed packages' source.
Change files with your file tools, and run one plain command per shell call, with no pipes, `;` or
`&&`: `uv run …`, `uv add …`, `ragbits …` and `curl -s http://localhost…` are already allowed in a
project `ragbits init` made, and anything else stops to ask the person for permission.

1. Say in two or three lines what you are building, in their words. Do not wait for an answer.
2. Write the tools first (plain functions in `tools.py`, one per thing the agent works out), then
   the instructions, uploads and the look. Where each goes for this project's SDK is in
   `ragbits-agent-setup`.
3. Check each tool once with real numbers: `uv run python -c "from tools import ...; print(...)"`.
4. Start it and check it answers: `ragbits up -d`, then `curl -s http://localhost:8000/api/config`
   (`ragbits-run-server`). On an error, `ragbits logs --tail 100`.
5. Find the link that creates their admin account for the console. Read
   `.ragbits/state/server.log` with your file tools and take the **last** line that says
   `Create the application owner`: every start writes a new link and cancels the earlier ones. No
   such line means the owner already exists. Do not open the link yourself and do not choose a
   password for them: the account is theirs.
6. Tell them, briefly: the address (`http://localhost:8000/`), what to attach or type first, and
   one question to ask. Then the admin link, in full, on its own line: it opens the console at
   `/admin/`, where they enter an email address and a password of at least 12 characters; it works
   once, for 30 minutes. Then stop: they try it in the browser, and say what to change.
7. After any later restart (`ragbits down`, `ragbits up -d`), if they have not created the
   account yet, the link you gave is dead: read the log again and give them the new one.

## Vocabulary

Use these words exactly; they are the names in the code.

| Word | Meaning |
| --- | --- |
| **agent** | A name registered with `app.add_agent`, `@app.agent` or `app.add_adapter`. A conversation is pinned to one. |
| **adapter** | Translates one SDK's native events into AG-UI and stores that SDK's memory. Found by framework id (`pydantic_ai`, `openai_agents`, `claude_agent`, `ragbits`, `pi`). |
| **turn** | One user message and everything the agent did in reply. It commits as one transaction. |
| **the two histories** | `agui_history` is what the user saw (the event log). `agent_history` is the SDK's own memory. Never rebuild one from the other. |
| **extension** | One installed feature under one durable id (`feedback`, `memory`). Reaches the core only through its parts. |
| **parts** | An extension's contributions, grouped by consumer: `Turn`, `Data`, `Server`, `Console`, `Policy`, `surfaces`, `channel`. |
| **capability** | Tools and context blocks an extension hands the model for one turn, SDK-neutral. |
| **roster** | Which extensions' hooks and capabilities an agent sees, in order (`extensions=`, `rest=`). |
| **channel** | A transport a person talks through: `web`, `slack`. An extension with a `channel` part. |
| **surface** | What an extension adds to a channel, keyed by channel id. For `web` it is a `WebSurface` (a chat-UI plugin). |
| **provider** | Fills a slot one extension defines: a sign-in provider for `auth`, a sink for `feedback`, a backend for `vector_store`. Always qualify the word: sign-in provider, model provider, execution provider. |
| **app hook** | The application's own code on `RagbitsApp`: `app.add_agent`, `app.agent`, `use_router`, `mount`, `set_epilogue`. Never discovered. |
| **launcher** | The Rust CLI (`ragbits`) that runs one project per deployment, proxies it and serves the operator console at `/admin/`. |
| **console** | The launcher's operator UI: evaluations, simulations, users, feature flags, tools. |

## The six integration kinds

Decide which kind you are writing before writing it:

1. It turns an agent framework's events into AG-UI and keeps that framework's memory → **adapter**
   (`rb2.adapters` entry point, builds on `rb2.adapter`).
2. It carries a conversation over a transport (browser, Slack, email) → **channel**
   (`rb2.channels` entry point, builds on `rb2.ext` + `rb2.ext.channel`).
3. It changes only how the chat and the console look → **theme**
   (`rb2.themes` entry point, builds on `rb2.ext` + `rb2.ext.theme`).
4. It only fills a slot another extension defines → **provider**
   (`rb2.<extension id>.<kind>` entry point, or a keyword on the host's factory).
5. It belongs to one deployment and would not be reused → **app hook** (code in `server.py`).
6. Otherwise → **extension** (`rb2.extensions` entry point, builds on `rb2.ext`).

An app hook that a second application would also want gets promoted to an extension.

## Import map

| Import | For |
| --- | --- |
| `rb2` | `create_app`, `RagbitsApp`, `UserContext`, `behind_feature_flag`, `disabled`, `in_debug`, `emit_artifact`, `emit_event`, `cite_document`, `current_context`, `current_capabilities`, `annotate_tool`, `declare_tool`, `Epilogue`, `AfterReply` |
| `rb2.web` | `WebChannel` (the web channel's configuration) |
| `rb2.ext` | the extension SDK: `Extension`, `Turn`, `Data`, `Erasure`, `Server`, `ServerContext`, `Console`, `ConsolePermission`, `Policy`, `TurnHooks`, `ConversationReads`, `Capability`, `CapabilityProvider`, `ContextBlock`, `ToolSpec`, `WebSurface`, `WEB_CHANNEL_ID` |
| `rb2.ext.http` | route dependencies: `Db`, `ExtensionState`, `get_principal`, `launcher_only`, `enforce_cap`, `FixedWindowLimit` |
| `rb2.ext.tools` | `describe_tools`, `bind`, `annotate_tool`, `declare_tool`, `DeclaredToolCatalog`, `current_context` |
| `rb2.ext.record` | the core tables an extension may read, event-log helpers, erase reports |
| `rb2.ext.turn`, `rb2.ext.identity`, `rb2.ext.files`, `rb2.ext.config` | turn settings and usage, principals and scopes, file storage, server environment |
| `rb2.ext.channel` | `Channel`, `AgentRuntime` and the rest a channel is built from (no HTTP layer) |
| `rb2.ext.testing` | `conformance(factory)` — the extension rules checked in a test |
| `rb2.db` | `ModuleHandle`, `Schema`, tables, read and write views |
| `rb2.<feature>` | each shipped extension's factory: `rb2.feedback.feedback`, `rb2.memory.memory`, … |
| `rb2.adapters.<sdk>` | adapter helpers: `rb2.adapters.openai.build_tools`, `rb2.adapters.claude.ClaudeAgentAdapter`, `rb2.adapters.ragbits.serve_chat_interface` |

Extensions import only `rb2.ext*`, `rb2.db` and their own dependencies. An import-linter
contract enforces that line.

## CLIs

| Command | What it does |
| --- | --- |
| `curl -fsSL <site>/init \| bash` | From an empty directory: install the CLI, create the project with the skills there, and optionally open the chosen coding agent. |
| `ragbits init` | Create a sample project: wizard, or `--name`, `--framework pydantic_ai\|openai_agents\|claude_agent`, `--dir`. Packages come from the site's index (or a checkout), then `uv sync`, `.env` and the skills. |
| `ragbits up` | Run the project in the current directory under the launcher: chat at `/`, console at `/admin/`. A directory with a `server.py` needs no config. |
| `ragbits skills` / `ragbits dev` | Add or refresh every skill and the `CLAUDE.md` / `AGENTS.md` guidance in a project (`--tool claude\|codex\|pi`); open a coding agent in the project. |
| `uv run server.py` | Run the app bare, without the launcher (port `AGUI_PORT`, default 8100). |
| `uv run ragbits-extension new <id> [--ui] [--provider-of <ext>] --dir extensions` | Scaffold an extension, a UI-shipping extension, or a provider. |
| `ragbits-ui build` | Optionally compile installed web surfaces into a static host. The stock chat can load same-origin modules directly from wheels. |

## Which skill next

| Task | Skill |
| --- | --- |
| Create an app, register an agent, pick an SDK, give it tools and documents, run it | `ragbits-agent-setup` |
| Web chat branding, embed the widget, Slack, a new transport | `ragbits-channels` |
| Find and install an extension package, from the site's catalog | `ragbits-install-extension` |
| Turn on feedback, memory, connections, sign-in, permissions, skills, search… | `ragbits-extensions` |
| Start, restart or debug the server; read logs | `ragbits-run-server` |
| Evaluations, custom metrics, LLM judge, simulated users, annotations | `ragbits-evaluation` |
| Build your own extension or provider | `ragbits-extension-authoring` |

## Rules that apply everywhere

- Agent code yields the SDK's **native** events. The adapter does AG-UI; never hand-build AG-UI
  events in an agent function.
- Identity (user, tenant, roles) comes from `user_context` or the principal, never from settings or
  forwarded props.
- Configure features in one place: `app.configure([...])`. Pass options to the feature factory.
- Channels are added, not configured by installation: no channel serves until `app.add_channel(...)`.
- Code that writes to the database: never hold a `WriteView` across an `await`, and never open a
  write transaction inside `Database.awrite` (nested `begin_write` deadlocks).
- Erasure is complete: any table you add declares how a conversation's and a tenant's rows are
  erased.
