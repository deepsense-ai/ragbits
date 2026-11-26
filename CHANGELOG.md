# Changelog

Notable changes to Ragbits v2. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Ragbits v1 has its own history on the `v1` branch.

## [Unreleased]

### Added

- First public release candidate of Ragbits v2: a serving layer that puts agents written with
  different SDKs behind the AG-UI protocol, with one web frontend, installable extensions, channels
  and an operator console.
- Adapters for Pydantic AI, the Claude Agent SDK, the OpenAI Agents SDK, LangGraph, pi, and
  Ragbits v1 agents.

### Changed

- Ragbits v2 is a new codebase. Its Python packages are published as `rb2` and `rb2-*`; the
  `ragbits*` packages remain Ragbits v1.
