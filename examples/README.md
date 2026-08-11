# Examples

Runnable demos, each self-contained in its own directory with its own README.

| Directory                                      | What it is                                                                 | Run it                              |
| ----------------------------------------------- | --------------------------------------------------------------------------- | ------------------------------------ |
| [`trip_concierge/`](trip_concierge/README.md) | **The master example** — one Pydantic AI trip-planning concierge exercising every framework feature: research fan-out with a live subagent card, plan card, artifacts in/out, Google Calendar connection, before/after write-time annotations, epilogue nudges. | `mise r examples:trip-concierge` |
| [`pydantic_travel/`](pydantic_travel/README.md) | A Pydantic AI flight-search agent — standalone chatbot, or served through the `ragbits` AG-UI stack + chat frontend. | `mise r examples:pydantic-travel`  |
| [`openai_travel/`](openai_travel/README.md)     | The same flight-search agent on the OpenAI Agents SDK — standalone chatbot, or served through the `ragbits` AG-UI stack + chat frontend. | `mise r examples:openai-travel`    |
| [`ragbits_travel/`](ragbits_travel/README.md)   | The same flight-search agent on **ragbits v1** — `agent.py` is untouched v1 code; only the server entrypoint changes. | `mise r examples:ragbits-travel`  |
| [`ragbits_knowledge_desk/`](ragbits_knowledge_desk/README.md) | An **unmodified ragbits v1 `ChatInterface` application** mounted on v2 in one line — references, live updates, followups, and `ChatContext.state` all carried over. | `mise r examples:ragbits-knowledge-desk` |
| [`agent_artifacts/`](agent_artifacts/README.md) | Artifacts in and out: upload a file to the agent, and download a report it produces — served through the `ragbits` AG-UI stack + chat frontend. | `mise r examples:agent-artifacts` |
| [`product_review/`](product_review/README.md)   | A Pydantic AI multi-agent product-review aggregator — planner + parallel reviewers + synthesizer, standalone CLI or served through the `ragbits` AG-UI stack. | `mise r examples:product-review`    |
| [`newsletter_research/`](newsletter_research/README.md) | A scheduled multi-agent research pipeline (monitor → dedupe → score → deep-read → draft) on Pydantic AI — an executable spec that stubs the four framework capabilities it needs and files them as tasks. | `mise r examples:newsletter-research` |
| [`classification/`](classification/README.md)   | A small-LLM intent classifier whose label is both shown in the reply and stored on the conversation via a write-time `Annotator` — the minimal write-time-annotations demo. | `mise r examples:classification`    |
| [`classification_per_message/`](classification_per_message/README.md) | The same write-time-annotations demo, but each classifier labels only the latest message instead of the whole conversation — `topic.main` becomes a per-turn focus label. | `mise r examples:classification-per-message` |
| [`agui-components/`](agui-components/README.md) | A standalone FastAPI AG-UI mock server driving the event-browser frontend — every AG-UI event type, wire payload + rendered card. | `mise r examples:agui-components`   |
| [`embedded-chat/`](embedded-chat/README.md)     | The chat embedded inside a fake host app — docked sidebar panel + messenger-style popup, driven by the AG-UI mock server. | `mise r examples:embedded-chat`     |

Run `mise r examples` to pick one interactively.
