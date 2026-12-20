# rb2-adapters-ragbits

Runs **ragbits v1** applications on the ragbits (ragbits v2) serving layer.

Installed as its own distribution so core never imports ragbits v1; `rb2.core.registration`
resolves this module through the `rb2.adapters` entry point for `framework="ragbits"`.

## Agent level

For a v1 agent with a string prompt, pass a factory that creates a fresh agent each turn.
The adapter restores history, supplies tool approvals and records the result.

```python
import rb2
from ragbits.agents import Agent
from ragbits.core.llms import LiteLLM


def build_agent():
    return Agent(llm=LiteLLM("gpt-4o-mini"), prompt="Answer briefly.")


app = rb2.create_app().add_agent(factory=build_agent, name="assistant", framework="ragbits")
```

To customize the call, replace the registration with an agent function.

```python
from rb2.adapters.ragbits import prepare_agent, run_context, stream_run

app = rb2.create_app()


@app.agent(name="assistant", framework="ragbits")
def assistant(user_input, agent_history):
    agent = prepare_agent(build_agent(), agent_history)
    return stream_run(agent.run_streaming(user_input, context=run_context()))


app.run()
```

Keep these three details in your handler.

- **Build the agent inside the function.** A v1 `Agent` writes the finished history back onto
  itself and mutates a `Prompt`-instance prompt in place, so one shared instance serving concurrent
  conversations leaks one user's history into another's.
- **Use `stream_run` to include the final handle.** If you process events in your own async generator,
  finish with `yield handle`. The adapter reads the turn's memory and usage from it.
- **Pass `run_context()`.** v1 reads tool approvals off the run context, so a function that builds
  its own bare `AgentRunContext` — or passes none — asks the same confirmation on every turn.

`prepare_agent(agent, agent_history)` does the rest: it injects the turn's stored history and sets
`keep_history=True`, which is what threads history into a `Prompt`-class prompt (a `str`-prompt agent
remembers either way).

### Structured `Prompt` classes

A `Prompt` class takes a pydantic input model, and `Prompt.__init__` rejects **any** string — so the
message text alone cannot drive that shape. In an agent function you build the input yourself:

```python
handle = agent.run_streaming(MyInput(question=user_input), context=run_context())
```

For the class adapter, pass an `input_factory`:

```python
RagbitsAgentAdapter(
    agent_factory=lambda: Agent(llm=llm, prompt=MyPrompt),
    input_factory=lambda text: MyInput(question=text),
)
```

Without one the adapter refuses the turn up front, naming both fixes, rather than letting v1's
`ValueError: Input data must be of pydantic model type` surface mid-run.

### What the adapter stores

Stored memory is **conversation only** — never the agent's system prompt. The agent rebuilds its
instructions from its own config every turn, and v1 *prepends* a `Prompt` class's system message to
whatever history it is handed, so a stored copy would compound: two on the next turn, three on the
one after. (v1's own client has the same rule for the same reason.) Editing your prompt between
deploys is therefore invisible to stored conversations.

For the bring-your-own-object shape, construct `RagbitsAgentAdapter(agent_factory=...)` — a factory
returning a **new** agent per call — and register it with `app.add_adapter(adapter)`.

## Application level

Mount a whole unmodified v1 `ChatInterface` subclass:

```python
import rb2
from rb2.adapters.ragbits import serve_chat_interface

from my_v1_app import MyChat

app = rb2.create_app()
serve_chat_interface(app, MyChat)
app.run()
```

Its `chat()` response stream is translated to the AG-UI vocabulary the ragbits frontend already
renders (references, images, followups, usage, live updates, plan items), its declarative UI config
is mirrored onto the ragbits app, and `ChatContext.state` round-trips between turns through the
`ragbits_chat` serve extension. Needs `ragbits-chat` installed:

```
uv pip install ragbits-chat
```

## Mounting the rest of a v1 app

`serve_chat_interface` mounts the chat. Use `v1_routes` to mount application endpoints
registered on a `RagbitsAPI` instance, such as bookmarks or scheduled tasks:

```python
api = MyV1App(chat_interface=MyChat)  # the v1 application, constructed as usual
app = rb2.create_app()
serve_chat_interface(app, api.chat_interface)
app.use_router(v1_routes(api))  # its own routes; v1's server is left behind
```

v1's **own** server endpoints never come across — `/api/chat`, `/api/config`, `/api/feedback`,
`/api/upload`, `/api/user`, `/api/theme`, `/api/auth/*` and the `/{full_path:path}` catch-all. ragbits
serves all of those itself, and the catch-all would swallow the UI.

**Collisions refuse the boot.** ragbits already owns `/api/conversations*`, `/api/feedback`,
`/api/bug-reports` and more, and a v1 app that implemented its own versions will hit them. Rather
than let FastAPI's registration order silently kill one of the two, `app.fastapi()` raises and names
every colliding `METHOD /path`. Move them (`app.use_router(router, prefix="/app")`) or drop them
(`v1_routes(api, exclude={"/api/conversations"})`).

**Identity is not translated.** A carried route keeps the dependencies it was written with, so one
that resolves a user from v1's auth backend still does exactly that — ragbits will not substitute its
own principal for one the route never asked for. A route that wants ragbits's identity should depend
on `rb2.serve.identity.get_principal` explicitly.

A `Mount` (static files, e.g. a `/mkdocs` directory) cannot ride an `APIRouter`; those are skipped
with a log line and attach to `app.fastapi()` directly.

## Tool confirmation

A tool guarded by v1's `create_confirmation_hook` pauses the run. That pause becomes an AG-UI
**RUN_FINISHED interrupt** (`reason="tool_call"`), the chat UI renders an approve/deny card, and the
answer comes back as a `resume` entry the adapter feeds into `AgentRunContext.tool_confirmations`
(`ChatContext.tool_confirmations` on the application path).

The v2 server gives each approval card a fresh ID. Return all decisions for the latest turn
together, from the same user and conversation. Only the boolean `true` approves a call.
Edited arguments require a new proposal. A stale or incomplete batch returns `invalid_resume`.
The server consumes the batch before running tools. If a turn fails after approval, check the
external action before trying again. After upgrading, request fresh cards for pending actions.

`app.add_agent` calls `prepare_agent` on each fresh agent. In a custom function, call it yourself.
It guards against repeated calls to the same confirmed tool with identical arguments in a single run. A custom `ChatInterface` controls its
own execution and must enforce that limit inside its handler.

An interrupted turn deliberately **stores no agent memory** because v1 appends a "⏳ Awaiting user confirmation"
tool result, and persisting that would tell the resume run the tool had already answered, so it
would never re-issue the call. v1's confirmation id is a hash of hook + tool + arguments, so the
re-run reproduces it and finds the approval. The corollary: if the model picks *different* arguments
on the re-run, the id changes and the user is asked again.

One upstream gap rides along: a confirmation turn bills one model call fewer than it made, because
v1 drops the text-only summary call's usage before it reaches any consumer. The
adapter reports what v1 hands it rather than estimating the difference.

## Uploads

An uploaded file arrives on the run as native AG-UI multimodal content. `run_streaming(input)` takes
a `str` and nothing else, so an attachment cannot ride the turn's input the way it does on Claude
and OpenAI — it is appended to the agent's history as its own user message, immediately before the
text. Two consecutive user messages: "here are the files", then "here's my question".

On the application path the same files are also handed to the interface's `upload_handler`, which is
v1's own ingestion contract.

## Context-window rescue

When a conversation outgrows the model, the class adapter folds the old history into a summary and
retries the run once. The function and ChatInterface adapters cannot retry — a
consumer's side effects already happened — so their rescue is memory-only: the *stored* history is
shortened so the user's next message fits, and this turn fails readably. Set
`RagbitsFunctionAdapter.compaction_llm` to summarize rather than trim.

## Feedback and history persistence

A mounted `ChatInterface`'s `save_feedback` is notified whenever a rating lands — rb2-feedback
stays the store of record, the v1 app keeps receiving what it did on v1.

`feedback_config` is mirrored **only if the interface actually set one.** The two defaults point
opposite ways — v1 starts with both thumbs off, rb2-feedback with both on — so mirroring silence
would strip the ratings UI from every v1 app that simply never mentioned feedback. An interface that
sets `feedback_config` gets its exact config, disabled thumbs included; one that leaves it alone
keeps ragbits's defaults.

A `history_persistence` strategy is treated as an **export**, not a second source of truth:
`serve_chat_interface` takes it off the interface (so v1's own pre-commit call cannot fire) and the
`ragbits_chat` extension runs `save_interaction` *after* the turn commits. It therefore only ever
describes turns ragbits actually stored — stronger than what v1 itself guarantees.

## What is not supported

Every one of v1's 15 `ChatResponse` types is accounted for — 13 map to native events, 2 are
deliberately dropped, and an app's **own** `ResponseContent` subclass becomes a `ragbits.<type>`
CUSTOM event rather than vanishing. The gaps are all in the app shell around the stream.

**Dropped because ragbits owns the concept:**

- **`MessageIdResponse` / `ConversationIdResponse`** — ragbits mints and owns both ids, and echoing
  v1's would put two conflicting ids on the wire for the same thing.
- **`generate_conversation_summary`** never fires: the adapter always supplies a `conversation_id`,
  and v1 only titles conversations it believes are new. ragbits titles them itself.
- **`show_usage` and `conversation_history`** — ragbits decides both.

**No v2 destination yet:**

- **`user_settings.form`** — the client's settings *values* reach `ChatContext` (so an app that
  reads them works), but the declarative form is never published to the UI.
- **`ui_customization.header.subtitle` / `.logo` / `.meta`** — only `header.title` is mirrored;
  ragbits's `UIConfig` has nowhere to put the rest.

**Constraints inherited from v1:**

- **Audio and video uploads** are dropped with a warning: v1's OpenAI-shaped content parts have no
  representation for them. Images and documents ride `image_url`.
- **Structured output (`PromptOutputT`) is not parsed on the streaming path** — v1's own
  `run_streaming` casts the accumulated text without parsing it (only `run()` parses), and AG-UI is
  streaming-only. A structured-output prompt streams raw text.
- **A `Prompt` *instance* prompt carries no memory across turns** — v1 builds that turn's messages
  from the instance alone and ignores the history it is handed. The adapter warns rather than let
  the conversation silently forget; pass the `Prompt` class instead.
- **An `MCPServerStdio` respawns per turn.** A v1 `Agent` is not turn-safe, so the class adapter
  builds a fresh one each turn and its MCP servers come with it. Correct, not cheap — build the
  agent in an agent function if you need a longer-lived server.


## Retaining application authentication

`SessionAuth` hosts existing Ragbits authentication backends as Ragbits's `auth` extension:

```python
from rb2.adapters.ragbits.auth import SessionAuth, User


class ApplicationUser(User):
    department: str | None = None


session_auth = SessionAuth(
    backend,
    identity=identity,  # async require_user(request) -> ApplicationUser | None
    user_model=ApplicationUser,
    oauth_states=oauth_state_store,  # optional; independent of browser session storage
    frontend_url="https://chat.example.com",
    secure_cookie=True,
    after_login=lambda destination: destination,
)
app.use(session_auth.extension())
```

Supply the application's identity contribution separately. Do not disable `auth` or
mount duplicate auth routes: this configured extension replaces native `rb2-auth`.
`backend.session_store` must implement async `issue_oauth_state(provider, state,
destination)` and `consume_oauth_state(provider, state)` (returning an object with
`destination`, or `None`); consumption must be atomic and one-use, with expiry.
The application's session store must round-trip its custom user fields.

Configure each `OAuth2Provider` with `user_factory=your_mapper` to map provider responses
to that user model. The adapter exports the compatible provider and user types. Profile
responses expose only user id, username, email and full name, regardless of model extensions.

For explicit local fixtures, `DevelopmentPasswordBackend` accepts a login username,
password and mapped `user`, plus the store, frontend URL and production flag. It refuses
nonlocal deployments and requests. Its `development_identity` session marker must be
rejected by the application identity provider outside development mode. It does not
provide upstream credentials or prove ownership of a mapped Google account.
