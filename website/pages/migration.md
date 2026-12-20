---
title: Move from v1 to v2
eyebrow: Get started
lede: Keep your v1 application or agent code and run it behind the v2 server. Start with a separate deployment and an empty v2 store. The adapter handles new turns and leaves existing v1 records where they are.
---

## Choose what to reuse

Keep your `ragbits.*` imports and v1 dependencies. The v2 Python package is `rb2`. Upgrading the `ragbits` distribution keeps you on v1. The v2 launcher also uses the command name `ragbits`, so check which executable your environment selects.

Work in a copy of the project with its own virtual environment and lockfile. Use Python 3.10 or later and a package source that provides the v2 wheels. Choose **one** install command.

| Existing code | Install in the copy | What you supply |
| --- | --- | --- |
| A `ChatInterface` subclass | `uv add rb2 "rb2-adapters-ragbits[chat]"` | A new server entry point that mounts the class or an instance. |
| A `ragbits.agents.Agent` | `uv add rb2 rb2-adapters-ragbits` | A v2 agent function that creates a fresh v1 agent each turn. |

The adapter requires `ragbits-agents>=1.4.0.dev0`. The chat extra adds `ragbits-chat>=1.4.0.dev0`, `rb2-feedback` and `rb2-settings`. Check the resolved versions against your app's pins and tests. An older pinned SDK needs a separate compatibility review before adoption.

Installing the v1 adapter also installs the v1 SDK and its LiteLLM dependency. A native v2 app can omit the adapter. Run `uv tree --invert --package litellm` and `uv audit --locked` in the migration copy before switching traffic. If v1 pins a version with unresolved advisories, keep that deployment isolated until you can use a compatible fix or a native adapter.

## Mount an existing chat

If your v1 class is `KnowledgeDesk` in `chat.py`, use this entry point. Substitute your module and class, and use a stable agent name.

```python title="server.py"
import rb2
from chat import KnowledgeDesk
from rb2.adapters.ragbits import serve_chat_interface
from rb2.web import WebChannel

app = rb2.create_app().add_channel(WebChannel())
serve_chat_interface(app, KnowledgeDesk, name="knowledge_desk")

if __name__ == "__main__":
    app.run()
```

Add the web channel first so the adapter can set the header title, welcome message and starter questions. The adapter translates the chat stream to AG-UI, saves `ChatContext.state` between turns and bridges declared settings forms and feedback. If the interface has a v1 `history_persistence` strategy, it receives exports **after** v2 commits a turn. Point that sink and any tools at test systems during rehearsal.

## Wrap an agent instead

Keep the imports for `rb2` and `WebChannel`, the app creation and the final `app.run()` above. Replace the chat imports and mount with the following code. Here `make_agent()` is your own factory for a **new** v1 agent with a string prompt.

```python
from my_agent import make_agent
from rb2.adapters.ragbits import prepare_agent, run_context


@app.agent(name="assistant", framework="ragbits")
async def assistant(user_input, agui_history, agent_history, user_context, settings):
    agent = prepare_agent(make_agent(), agent_history)
    handle = agent.run_streaming(user_input, context=run_context())
    async for event in handle:
        yield event
    yield handle
```

A shared agent can leak history across conversations. `prepare_agent` supplies the stored memory, `run_context()` carries tool confirmations and the final handle supplies memory and usage. For a `Prompt` class, construct its input model from the text before streaming. A prebuilt prompt instance ignores history. Streaming returns raw text for structured output. See [Setting up an agent](agents.html).

## Check the boundaries

- **History and identity.** v2 owns its conversation and message IDs. Neither path imports old transcripts, agent memory, accounts, sessions or permissions. Keep a way to read old records under your retention policy. Configure [sign-in](ext-auth.html) and verify tenant and user mapping before sending traffic.
- **HTTP clients.** The web channel uses `POST /agui`. A client expecting the v1 `/api/chat` protocol needs changes. For custom endpoints on an existing `RagbitsAPI` instance, import `v1_routes` from `rb2.adapters.ragbits` and call `app.use_router(v1_routes(api), prefix="/app")`. Check the resulting paths. Built-in v1 endpoints and static mounts are skipped, route collisions fail startup and existing authorization dependencies keep their original meaning.
- **Presentation and files.** Recreate custom branding and client behavior in the v2 UI. Test attachments against your upload handler. The v1 agent's image-based history representation cannot carry audio or video.

## Rehearse the switch

1. Isolate the project from production secrets, database paths, callbacks and side effects. For a loopback-only test with a synthetic user, run `RAGBITS_AUTH_DISABLED=1 uv run server.py` and check `curl -fsS http://127.0.0.1:8100/health` from another terminal on the default port. Remove the bypass for sign-in tests.
2. With real test identities, send two turns, reload and continue the conversation. Verify a second user cannot see it. Exercise approvals, feedback, files and custom routes. Compare the resulting records with the behavior your users rely on.
3. [Back up](operate-backup.html) the new deployment and preserve the v1 release, configuration and data separately. Drain v1 requests and switch the entry point to v2. Monitor failures and verify new turns persist.
4. If checks fail, stop new v2 traffic, preserve its store and route users back to the original v1 deployment. New v2 turns do not appear in v1. Reconcile external actions before retrying them.

<div class="next">
  <a href="tutorial-first-agent.html"><small>Previous</small>Your first agent</a>
  <a class="fwd" href="agents.html"><small>Next</small>Setting up an agent →</a>
</div>
