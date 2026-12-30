# Changelog

Notable changes to Ragbits v2. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Ragbits v1 has its own history on the `v1` branch.

## [Unreleased]

### Added

- `rb2.cite_document(document_id, title, metadata=None)` lets a tool name a document its answer
  rests on. The next assistant message shows it as a label.
- The skills panel has Marketplace, Core, Personal and Submissions tabs and a page for each
  skill. People can edit every text file of a skill, rename it, fork a company or shipped skill,
  and pull the marketplace version over their copy. A check says why a submission would be refused.
- `skills(ui=SkillsUi(...))` sets the panel's words, tags and links to other clients.
- `MirroredSkill` takes `url` and `updated_at`, and submissions can be in the `checks_failed` state.
- `@ragbits/chat` exports `useToast` and `ToastProvider`, and extension panels can use `size="wide"`.

### Changed

- `GET /api/skills/company` returns typed entries.

### Fixed

- Saving a new skill under a name the person already uses is refused instead of replacing it.
- Lists in chat messages show their numbers and bullets in applications that use Tailwind CSS.
  A task shows its checkbox without a bullet beside it, and long numbers such as `2026.` get
  the room they need.
- An answer that is only a number and a full stop, such as `6.`, no longer shows as an empty
  message.

## [2.0.0rc2] — 2026-12-20

### Added

- `app.add_agent(agent, name="helpdesk")` serves an existing Pydantic AI agent, OpenAI
  agent or compiled LangGraph graph. Ragbits infers the framework when a single adapter
  matches. Use `factory=` for a fresh agent each turn, including Ragbits v1 agents with
  string prompts. Factories can request `user_context` and `settings` by keyword.
- Register a function with `app.add_agent(handler=fn, name="helpdesk")`. A Pydantic model
  can define both the settings form and the handler's `settings` parameter.
- Use `create_app(discover_extensions=False)` to load only declared extensions, and
  `rb2.Roster.only(...)`, `.first(...)` or `.last(...)` to choose their order per agent.
- `rb2.ServeOptions` carries shared options for `app.run()` and `app.fastapi()`.
  `rb2.testing.TestClient` runs conversations in process with temporary storage.
- Adapters can declare `attachment_kinds` to reject unsupported uploads before storage.
  `declare_tool()` can infer a function's name, and `DeclaredToolCatalog.from_handlers()`
  builds a catalog from functions.
- `@ragbits/agui` provides `createClient()` for shared credentials and transport,
  `streamAgent()` for async iteration and typed responses to chat interrupts.
- Agent functions can declare just the turn inputs they use. A regular `def` can return
  `stream_run(...)` from the Pydantic AI, OpenAI Agents or Ragbits v1 adapter. LangGraph
  handlers can return `graph.astream(...)` directly. Existing async generators still work.
- OpenAI `build_input(..., agent_history=...)` builds the complete input list for the runner.
  Omit the history to get just the new user content.
- Adapter authors can use `rb2.adapter.FunctionAdapter` to supply named inputs and close streams.
- All six SDK packages accept `build_tools(capability=...)` alongside `build_context(capability=...)`.
  Pi returns its tool manifest. Both helpers use the current turn when called without arguments.
- `ragbits restart` applies deployment configuration changes. Scripts can use
  `ragbits up -d --wait --timeout 60` and `ragbits status --json` to check project readiness.
- Sub-agent drivers can implement `stream_input` to consume validated Pydantic models directly.

### Fixed

- Pydantic AI agents registered with `add_agent()` can resume `ask_user` questionnaires.
- App inspection reports missing adapter frameworks before startup. The web channel and
  `UIConfig` now validate the same settings.
- Closing a function adapter waits for the handler's cleanup. The OpenAI adapter and
  `stream_run()` cancel unfinished SDK runs on early exit.
- A failed `app.configure()` call leaves earlier declarations intact. Replacing an extension
  updates both `app.channels()` and `app.themes()`.
- Concurrent detached starts share one daemon. Shutdown works during warmup, after a port
  edit and when a local worker outlives its parent. Active HTTP requests have five seconds
  to drain. After a crash, `down` reclaims local process groups whose ownership it can verify.
- `restart` checks a changed launcher port before stopping the running daemon. Local
  `--wait` checks all revisions and reports a partially stopped deployment as `degraded`.
- Concurrent feature flag reads can no longer overwrite a newer local switch. HTTP and
  headless startup reject overlapping use of the same runtime.
- Event loop shutdown waits for active writes and schema changes. The replication journal
  keeps the value written even if the caller subsequently modifies the object.
- Ragbits v1 sub-agents preserve input aliases and avoid running validators twice.
- Feature flags reset between database lifespans. Startup rejects conflicting extension
  routes and reserved agent names before opening the database. Cross-origin clients can
  use PUT on configured origins.
- The web client rejects mismatched stream IDs and stops delivering buffered events on cancel.
  Changing accounts cancels the visible stream and background streams. Reloading a shared
  conversation updates the current user's permissions.

### Changed

- With a persistence policy, Ragbits now waits to save the conversation title until the
  first turn is ready to persist. Set `defer_title=False` to restore the earlier timing.
- Registration rejects blank names, invalid extension IDs and incompatible adapter overrides
  immediately. Omit `name` or `framework` to use defaults. Pass booleans to `configure(debug=...)`
  and `set_uploads(enabled=...)`. Use nonempty strings for themes, starters and allowed MIME types.
- Local status works without a console login. Repeating `ragbits down` succeeds when the daemon
  is already stopped. A failed detached autostart reports failure and keeps the console available.
  Add `--wait` to clean up a newly started daemon on failure.
- TypeScript callers should use `RunInputMessage` for outbound messages. Supply a message ID
  and a MIME type for inline attachments. `AguiMessage` remains available for replay.
- Extension config must be a JSON object. A static `enabled: false` disables the feature's
  routes and turn contributions. Use `Turn(hooks_when_unavailable=True, ...)` only for
  compatibility hooks that must run without the feature UI.
- Database callbacks must finish inside the transaction. Materialize generator results
  inside the callback before returning them. A nested write on the same database now
  raises `RuntimeError`. Pass the current write view into the helper.

## [2.0.0rc1] — 2026-12-17

### Added

- First public release candidate of Ragbits v2: a serving layer that puts agents written with
  different SDKs behind the AG-UI protocol, with one web frontend, installable extensions, channels
  and an operator console.
- The stock chat loads same-origin UI modules from installed extension wheels. The launcher
  displays optional sandboxed HTML panels under **Configuration → Plugins**. The `--ui`
  extension scaffold includes both interfaces.
- Adapters for Pydantic AI, the Claude Agent SDK, the OpenAI Agents SDK, LangGraph, pi, and
  Ragbits v1 agents.
- `rb2.connections.GITHUB`: a personal GitHub connection through a GitHub App's user authorization
  (or an OAuth App), with `OAuth2ProviderConfig.token_request_headers` for providers that answer the
  token endpoint in another format unless asked.
- The skills panel shows how many people added each contrib skill; `GET /api/skills/company` returns
  it as `counts.installs`.

### Fixed

- Refreshing a connection grant is safe for providers that rotate refresh tokens: a refresh writes
  only over the grant version it read (`GrantRefreshed` otherwise), and a turn whose refresh lost
  uses the token the other refresh wrote instead of falling back to Disconnected.
- The connections panel no longer says "No connections available." while it is still reading the
  list.

### Changed

- The React packages and extension UIs use the `@ragbits` npm scope, including `@ragbits/chat`
  and `@ragbits/feedback`. The Python distribution for feedback is `rb2-feedback`.

- Ragbits v2 is a new codebase. Its Python packages are published as `rb2` and `rb2-*`; the
  `ragbits*` packages remain Ragbits v1.
