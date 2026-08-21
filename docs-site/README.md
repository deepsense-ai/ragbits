# ragbits documentation

Per-feature user documentation, one page per shipped capability slice. Each page states its
scope and its non-goals honestly, grounds itself in the code, and ends where the feature ends —
if a page doesn't mention something, it isn't shipped. The shared vocabulary lives in the
[glossary](glossary.md); the *why* behind the architecture lives in `noboard/` (ADRs, devlogs),
not here.

## Serving agents

- [Create an app](features/serving-agents/create-an-app.md) — `rb2.create_app()`, agent
  registration, the UI setters, `/api/config`.
- [Agent functions and adapters](features/serving-agents/agent-functions-and-adapters.md) — the
  adapter seam: one contract, three SDKs.
- [Turn epilogue](features/serving-agents/turn-epilogue.md) — post-turn follow-up events under a
  wall-clock budget.
- [Run and deploy](features/serving-agents/run-and-deploy.md) — local runs, the env surface,
  serving the built frontend same-origin.

## The launcher

- [Registry and config](features/launcher/registry-and-config.md) — `$RAGBITS_HOME/config.toml`,
  registering agents, live submission.
- [Serve, proxy, and admin](features/launcher/serve-proxy-and-admin.md) — supervision, the
  SSE-safe reverse proxy, the admin surface.
- [Rollouts](features/launcher/rollouts.md) — moving traffic between revisions: constant
  weight budget, append-only revision order, drain before remove.
- [Daemon and lifecycle](features/launcher/daemon-and-lifecycle.md) — `ragbits up --daemon`,
  pid/log files, teardown guarantees.
- [Scaffolding](features/launcher/scaffolding.md) — `ragbits new`: project templates and
  coding-agent skills.

## Extensions and plugins

- [Serve extensions](features/extensions-and-plugins/serve-extensions.md) — one installable
  feature: discovery, identity, contributions.
- [Turn hooks](features/extensions-and-plugins/turn-hooks.md) — the deep seam, phase by phase,
  with each phase's failure contract.
- [Plugin UI](features/extensions-and-plugins/plugin-ui.md) — shipping frontend UI inside the
  extension's Python distribution.
- [Deploy-time composition](features/extensions-and-plugins/deploy-time-composition.md) —
  `ragbits-ui build`, the dist manifest, the boot check.

## Embedding the frontend

- [ChatWidget](features/embedding/chat-widget.md) — the complete chat experience as one
  component, full-page or embedded.
- [ChatPopup](features/embedding/chat-popup.md) — the messenger-style floating launcher.
- [Server-driven UI](features/embedding/server-driven-ui.md) — what `/api/config` decides about
  the shell.
- [Host plugins](features/embedding/host-plugins.md) — extending the widget from a host app's
  own JavaScript.

## Conversation history

- [Event logs and agent memory](features/conversation-history/event-logs-and-agent-memory.md)
- [Persist and resume](features/conversation-history/persist-and-resume.md)
- [Replay](features/conversation-history/replay.md)
- [Compaction](features/conversation-history/compaction.md)
- [Rename and delete](features/conversation-history/rename-and-delete.md)
- [Retention and erasure](features/conversation-history/retention-and-erasure.md)

## Sharing

- [Share links](features/sharing/share-links.md) — org-wide standing grants to a conversation.
- [Grants and write access](features/sharing/grants-and-write-access.md) — email grants,
  replying in a shared conversation, owner-only affordances.

## Authentication and isolation

- [Browser authentication](features/authentication-and-isolation/browser-authentication.md)
- [Embedded widget tokens](features/authentication-and-isolation/embedded-widget-tokens.md)
- [Tenant and owner isolation](features/authentication-and-isolation/tenant-and-owner-isolation.md)
- [User context](features/authentication-and-isolation/user-context.md)

## Connections and tools

- [Declare a connection](features/connections-and-tools/declare-a-connection.md)
- [OAuth2 connections](features/connections-and-tools/oauth2-connections.md)
- [Static API-key connections](features/connections-and-tools/static-api-key-connections.md)
- [Build connected tools](features/connections-and-tools/build-connected-tools.md)
- [Share tools across agent SDKs](features/connections-and-tools/share-tools-across-agent-sdks.md)

## Files and multimodal

- [Blob storage](features/files-and-multimodal/blob-storage.md)

## Feedback and reporting

- [Message feedback](features/rich-conversations/message-feedback.md)
- [Bug reports](features/rich-conversations/bug-reports.md)

## Observability and annotations

- [OpenTelemetry](features/observability/opentelemetry.md) — one span per turn, Langfuse or
  plain OTLP.
- [Write-time annotations](features/annotations/write-time-annotations.md) — content-free labels
  attached as the turn persists.
- [Conversation analytics](features/annotations/conversation-analytics.md) — four flat fact tables
  over labels and spend, pivoted in the app's own UI.
