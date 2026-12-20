---
title: How ragbits v2 fits together
head_title: Overview · ragbits v2 docs
eyebrow: Get started
lede: Ragbits v2 serves agent conversations. A person talks to an agent written with any supported SDK, over the AG-UI protocol, and everything they saw is recorded so it can be replayed, shared, cancelled, erased and analysed without the agent's cooperation.
---

<div class="note"><span class="pet" data-pet="head"></span><div><p><b class="t">About the package names</b>Python imports live under <code>rb2</code>: <code>import rb2</code>, <code>rb2.memory</code>. A ragbits v1 app keeps its own imports (<code>ragbits.agents</code>, <code>ragbits.core.prompt</code>) and runs beside v2 through the v1 adapter. Distributions are <code>rb2</code>, <code>rb2-feedback</code> and so on, and the CLI is <code>ragbits up</code>. React hosts use <a href="embed.html#extension-plugins">npm packages</a> such as <code>@ragbits/chat</code> and <code>@ragbits/feedback</code>.</p></div></div>

[Register an agent](agents.html) using an SDK object, a per-turn factory, a custom function or a ready-made adapter. [Configure extensions](extensions.html#configure-in-one-place) to change which features participate. [Add a channel](channels.html) to reach the agent from a browser or another client.

## The pieces

A ragbits v2 deployment has three layers. You will mostly write code against the middle one.

| Layer | What it is | You touch it when |
| --- | --- | --- |
| **Serving core**<br>`rb2` | `rb2.create_app()`: agent registration behind the adapter seam, the [conversation record](conversation-record.html), kept in an embedded redb file unless the deployment [chooses SQLite or PostgreSQL](operate-configure.html#storage), the AG-UI endpoint and the HTTP API. | Always. Your `server.py` builds one `RagbitsApp`. |
| **Web channel**<br>`@ragbits/chat` | The chat UI: a React `ChatWidget` that folds the AG-UI stream into the transcript. Ships as a full-page app, an embeddable widget and a popup. | You brand it from Python, embed it in a product, or ship an extension's UI into it. |
| **Launcher**<br>`ragbits` CLI | A Rust binary that runs one project per deployment, supervises its server processes, proxies them and serves the operator console at `/admin/`. | You run `ragbits init`, `ragbits up`, or open the console to run evaluations and manage users. See [Run a project](operate.html). |

## A turn, end to end

A **turn** is one user message and everything the agent does in reply. It is the unit everything else is built on.

1. A channel (the web chat, Slack) receives the message and resolves who it is for: a **principal** with a tenant.
2. Extensions on the agent's **roster** run their `before_turn` hooks, then hand the model a per-turn **capability**: tools and context blocks.
3. The agent runs and streams its SDK's native events. The **adapter** for that SDK translates them into AG-UI events and streams them to the channel.
4. The turn commits as one transaction: the event log, the agent's new memory, usage, and anything extensions write in `in_commit`.
5. After commit, extensions run `after_commit` and the app's epilogue producers add what belongs under the reply, such as a labels card. Follow-up suggestions come from after-reply producers, which start when the run ends.

## Two histories

Every conversation keeps two histories, and ragbits v2 never derives one from the other.

<div class="cards">
  <div class="card"><span class="id">agui_history</span><p>What the user saw: the AG-UI event log. Replaying it reconstructs the transcript exactly. Channels, sharing, search, analytics and evaluation read this.</p></div>
  <div class="card"><span class="id">agent_history</span><p>What the model remembers: the SDK's own memory (a Pydantic AI <code>ModelMessage</code> list, an OpenAI input-item list). Opaque to everything but the adapter.</p></div>
</div>

## Six ways to integrate

Everything that plugs into ragbits v2 is one of six kinds. Pick the kind before writing code:

1. It turns an agent framework's events into AG-UI and keeps that framework's memory: an **adapter**.
2. It carries a conversation over a transport such as the browser, Slack or email: a **channel**.
3. It changes only how the chat and the console look: a **theme**.
4. It only fills a slot another extension defines, such as a sign-in provider, a feedback sink or a vector backend: a **provider**.
5. It is specific to one deployment and would not be reused: an **app hook**, written in your main file.
6. Otherwise: an **extension**.

| Kind | Contract | Found by | Builds on |
| --- | --- | --- | --- |
| [Adapter](write-an-adapter.html) | `AgentAdapter` | entry point `rb2.adapters`, keyed by framework | `rb2.adapter` |
| [Extension](tutorial-build-extension.html) | `Extension` | entry point `rb2.extensions` | `rb2.ext` |
| [Channel](channels.html) | `Extension(channel=...)` | entry point `rb2.channels` | `rb2.ext.channel` |
| [Theme](themes.html) | `Extension(theme=Theme(...))` | entry point `rb2.themes` | `rb2.ext.theme` |
| Provider | the host extension's | `rb2.<extension>.<kind>`, or a factory keyword | the host's package |
| [App hook](app-hooks.html) | `RagbitsApp` methods | written in the main file | `rb2` |

## Vocabulary

| Word | Meaning |
| --- | --- |
| Agent | The registration name an adapter answers to. A conversation is pinned to one agent. |
| Roster | The extensions available to an agent, in order. Set `extensions=` and `rest=` on `app.add_agent`, `@app.agent` or `app.add_adapter`. |
| Capability | What extensions hand the model for one turn: tools and context blocks, rendered natively by each adapter. |
| Surface | An extension's contribution to a channel. The stock chat loads a [web surface](chat-plugins.html#runtime) from a wheel or a static bundle. |
| Tenant | The isolation boundary every store read and write is keyed by. It comes only from the principal. |
| Console | The launcher’s operator UI. Extensions can add [sandboxed panels](extension-reference.html#console) to **Plugins**. |

<div class="next">
  <a href="index.html"><small>Back</small>Home</a>
  <a class="fwd" href="tutorial-first-agent.html"><small>Next</small>Tutorial: your first agent →</a>
</div>
