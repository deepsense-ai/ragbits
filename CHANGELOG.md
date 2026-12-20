# Changelog

Notable changes to Ragbits v2. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Ragbits v1 has its own history on the `v1` branch.

## [2.0.0rc1] — Unreleased

### Added

- `ragbits restart` applies deployment configuration changes. Scripts can use
  `ragbits up -d --wait --timeout 60` and `ragbits status --json` to check project readiness.
- Sub-agent drivers can implement `stream_input` to consume validated Pydantic models directly.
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

### Fixed

- Concurrent detached starts share one daemon. Shutdown works during warmup, after a port
  edit and when a local worker outlives its parent.
- Ragbits v1 sub-agents preserve input aliases and avoid running validators twice.
- Feature flags reset between database lifespans. Startup rejects conflicting extension
  routes and reserved agent names before opening the database. Cross-origin clients can
  use PUT on configured origins.
- The web client rejects mismatched stream IDs and stops delivering buffered events on cancel.
- Refreshing a connection grant is safe for providers that rotate refresh tokens: a refresh writes
  only over the grant version it read (`GrantRefreshed` otherwise), and a turn whose refresh lost
  uses the token the other refresh wrote instead of falling back to Disconnected.
- The connections panel no longer says "No connections available." while it is still reading the
  list.

### Changed

- Local status works without a console login. Repeating `ragbits down` succeeds when the daemon
  is already stopped. A failed detached autostart reports failure and keeps the console available.
  Add `--wait` to clean up a newly started daemon on failure.
- TypeScript callers should use `RunInputMessage` for outbound messages. Supply a message ID
  and a MIME type for inline attachments. `AguiMessage` remains available for replay.
- Extension config must be a JSON object. A static `enabled: false` disables the feature's
  routes and turn contributions. Use `Turn(hooks_when_unavailable=True, ...)` only for
  compatibility hooks that must run without the feature UI.
- Database callbacks must finish inside the transaction. Materialize generator results
  inside the callback before returning them.
- The React packages and extension UIs use the `@ragbits` npm scope, including `@ragbits/chat`
  and `@ragbits/feedback`. The Python distribution for feedback is `rb2-feedback`.

- Ragbits v2 is a new codebase. Its Python packages are published as `rb2` and `rb2-*`; the
  `ragbits*` packages remain Ragbits v1.
