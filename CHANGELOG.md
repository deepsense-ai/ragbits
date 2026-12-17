# Changelog

Notable changes to Ragbits v2. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Ragbits v1 has its own history on the `v1` branch.

## [2.0.0rc1] — Unreleased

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
