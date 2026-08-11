# Share tools across agent SDKs

One connected-tool class — see [Build connected tools](build-connected-tools.md) — works
unmodified against the Pydantic AI, OpenAI Agents, and Claude Agent SDKs. The class is written
once, against no SDK at all; each adapter only renders what core already resolved.

## Core resolves, adapters render

`resolve_connected_tools(app, user_context)` is SDK-agnostic — it imports nothing from any agent
SDK. For every connection the app declared, it computes the caller's `scope_key`, fetches and
resolves the credential, and — only if a usable credential comes back — instantiates the tool
class and binds each discovered method into a generic `ToolSpec` (name, description, JSON Schema,
and a bound handler with the credential already closed over). A connection whose resolver raises,
or whose tool class fails to construct, is caught and logged; it never takes down any other
connection's tools in the same turn.

Each SDK's adapter package then renders that same list of `ToolSpec`s into its own native shape:

| SDK | Renders as |
| --- | --- |
| Pydantic AI | One `FunctionToolset` per connection |
| OpenAI Agents | A flat list of `FunctionTool`s |
| Claude Agent SDK | One in-process MCP server for the turn, backing an `allowed_tools` entry per tool |

Only the Claude renderer reads `ToolSpec.parameters` directly — Pydantic AI and the OpenAI Agents
SDK both infer a schema from the handler's own signature natively. Core still validates every
tool's schema at boot against what *all three* adapters can express, not just the one an app
happens to use, so a schema shape that would only break under one SDK is caught immediately
rather than on whichever app first tries it.

## Wiring, per SDK

Each example app declares the same connection identically (see
[Declare a connection](declare-a-connection.md)); only how the resolved tools reach the run
differs, because it follows each SDK's own registration shape:

- **Pydantic AI / OpenAI Agents** (function-registration agents, `@app.agent(...)`): inside the
  agent function, `tools = await build_connection_tools(app, user_context)` and the tools are
  handed to that turn's run call. The OpenAI example specifically builds a *fresh* `Agent` object
  every turn rather than reusing one built at startup — a startup-built agent can't close over a
  credential that's only known once a request carries an authenticated user.
- **Claude Agent SDK** (class-adapter agents): the adapter opts in with `needs_connections = True`,
  which is how the framework knows to inject the running `app` into it — the same mechanism
  already used for adapters that need the session store. Inside the turn, the adapter builds the
  MCP server from `build_connection_tools` and attaches it via `mcp_servers`. Registering a Claude
  agent through `@app.agent(framework="claude_agent")` is deliberately unsupported — Claude's own
  session-resume orchestration lives entirely inside the adapter, and there's no function seam to
  inject connection tools into instead.

## Why not just use MCP everywhere

MCP was considered as the one universal transport and rejected: the OpenAI Agents SDK has no
in-process MCP transport, only subprocess or HTTP — using MCP uniformly would mean spawning a
server per turn, per user, carrying a live OAuth token across a process boundary just to reach an
in-process tool. MCP remains the right shape for genuinely external tool servers; for a credential
closed over in-process, a plain function closure is simpler and has no extra attack surface.

## A gotcha this surfaced: Claude's empty allowlist

The Claude Agent SDK treats an *empty* `allowed_tools` list as "no allowlist at all" — the SDK
simply omits the flag rather than allowing nothing. An early version of the adapter filled an
empty list with only the newly connected tools' names, which meant connecting anything silently
disabled every built-in tool the agent already had. The fix only extends `allowed_tools` with
connection tool names when the adapter already had a non-empty allowlist to begin with.

## Decisions behind this

- **ADR 0007 — Connection tools resolve in core; each SDK adapter only renders them.** The
  rationale for keeping resolution SDK-agnostic and pushing only rendering into adapters, and why
  MCP was rejected as the universal in-process transport.
- **ADR 0006 — Connections are resolver-shaped.** The credential-resolution layer this all sits on
  top of.
