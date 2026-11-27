# Examples

Runnable demos, each self-contained in its own directory with its own README.

One agent per supported SDK, on the same flight-search scenario, so the only variable between them
is the SDK itself — plus one master example that exercises every framework feature, and one mock
server for the frontend.

| Directory                                      | What it is                                                                 | Run it                              |
| ----------------------------------------------- | --------------------------------------------------------------------------- | ------------------------------------ |
| [`trip_concierge/`](trip_concierge/README.md) | **The master example** — one Pydantic AI trip-planning concierge exercising every framework feature: research fan-out with a live subagent card, plan card, artifacts in/out, Google Calendar connection, before/after write-time annotations, epilogue nudges. | `mise r examples:trip-concierge` |
| [`pydantic_travel/`](pydantic_travel/README.md) | The flight-search agent on **Pydantic AI** — also the repo's sign-in test bed (four providers) and the only example with the Gmail and Drive connections. | `mise r examples:pydantic-travel`  |
| [`openai_travel/`](openai_travel/README.md)     | The same agent on the **OpenAI Agents SDK** — same tools, same prompt, so the two SDKs are directly comparable. | `mise r examples:openai-travel`    |
| [`claude_travel/`](claude_travel/README.md)     | The same agent on the **Claude Agent SDK** — the class-adapter path, with connection tools wrapped as an in-process MCP server. | `mise r examples:claude-travel`    |
| [`pi_travel/`](pi_travel/README.md)             | The same agent on the **Pi coding agent** — the `pi` CLI driven over RPC, on the user's own Claude or ChatGPT subscription; capability tools cross into Pi through a shipped Pi extension. | `mise r examples:pi-travel`        |
| [`ragbits_knowledge_desk/`](ragbits_knowledge_desk/README.md) | An **unmodified ragbits v1 `ChatInterface` application** mounted on v2 in one line — references, live updates, followups, tool confirmation and `ChatContext.state` all carried over. | `mise r examples:ragbits-knowledge-desk` |
| [`desktop_assistant/`](desktop_assistant/README.md) | **The desktop channel with voice** — a Pydantic AI assistant one hotkey away: the desktop app shows your pet (or a symbol) in the screen's corner; type or hold to talk, through Voxtral, ElevenLabs or both. | `mise r examples:desktop-assistant` |
| [`desktop_signin/`](desktop_signin/README.md) | **The desktop app signing in with a username and password** — the smallest desktop project behind the launcher, an OAuth authorization server for the app, optionally exposed through a private HTTPS proxy. | `examples/desktop_signin/serve.sh` |
| [`analytics_datasets/`](analytics_datasets/README.md) | Two applications configuring **analytics datasets** — support conversations beside native analytics, and shop orders without it — rendered by the same console build. | see its README |
| [`research_desk/`](research_desk/README.md) | **Sub-agents in two SDKs** — a Pydantic AI orchestrator delegating to a Pydantic AI researcher and an OpenAI Agents reviewer, each with typed input and structured output, watched live from the chat tray and run from the console. | `mise run dev research_desk` |
| [`branded_starter/`](branded_starter/README.md) | The **`ragbits init` scaffold, branded by configuration alone** — model from `.env`, title, logo, theme, welcome text and starters on the web channel, served by the shared chat UI. No optional extension. | `mise run dev branded_starter` |
| [`extension_tour/`](extension_tour/README.md) | **Every shipped extension on one support agent** — Acme Helpdesk with a scripted model (no API key): connections, skills, memory, vector store, files, breakdown, settings, onboarding, pets, sharing, feedback, bug reports, annotations, analytics, evaluations, simulations, workflows, voice. The source of the website's extension use cases and their screenshots. | `mise run dev extension_tour` |
| [`workflow_ops/`](workflow_ops/README.md) | Two console workflows: an inline release digest and a cancellable background reindex, configured by the application. | `uv run examples/workflow_ops/server.py` |
| [`insights_quality/`](insights_quality/README.md) | **The Insights quality workflow** — analytics with a shipped layout, closed-label annotations, a deterministic metric and an offline LLM judge, 0–5 conversation stars and a simulation target, all configured by the application; runs offline. | `mise run dev insights_quality` |
| [`agent_simulation/`](agent_simulation/README.md) | Console simulations against an offline fixture or an explicitly configured, tool-free LLM test agent. | see its README |
| [`agui-components/`](agui-components/README.md) | A standalone FastAPI AG-UI mock server driving the event-browser frontend — every AG-UI event type, wire payload + rendered card. No SDK, no ragbits imports. | `mise r examples:agui-components`   |

[`langfuse/`](langfuse/README.md) is not an agent either: it is the development-only self-hosted
Langfuse stack `rb2-otel` can export to (`mise run langfuse:up`).

[`_shared/`](_shared/README.md) is not an example: it holds the connected-tool classes
(`calendar_tools`, `gmail_tools`, `drive_tools`) the travel examples share verbatim, plus the
sign-in provider list and the dev OIDC issuer behind it.

Run `mise r examples` to pick one interactively.
