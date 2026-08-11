# Declare a connection

A connection is how an app author lets the agent act on a third-party service — or any
credential-gated resource — on behalf of the signed-in user, without the agent, the widget, or
the framework's core ever needing to know what kind of credential is involved.

## The shape: two protocols, not a class hierarchy

Core never asks "what kind of connection is this." It only ever calls protocol methods:

```python
class CredentialResolver(Protocol):
    def scope_key_for(self, *, user_id: str, tenant_id: str) -> str: ...
    async def resolve(self, grant, *, store, scope_key, connection_id) -> str | None: ...


class Connectable(Protocol):
    async def begin_authorize(self, *, scope_key, connection_id, store) -> tuple[str, str]: ...
    async def handle_callback(self, *, code, error, scope_key, connection_id, store) -> bool: ...


class Validatable(Protocol):
    def validate(self) -> None: ...
```

Every connection implements `CredentialResolver` — it is the only mandatory piece, and its whole
job is answering "what credential, if any, can I hand the agent right now?" `Connectable` is
optional and `isinstance`-checked: whether a resolver implements it is literally the answer to
"does this connection deserve a Connect button" — see
[Static API-key connections](static-api-key-connections.md) for the one that doesn't.
`Validatable` is also optional; the framework calls `validate()` once at boot for any resolver
that implements it, so a misconfigured connection (a missing required setting) fails at startup
instead of on the first turn that needs it.

`scope_key_for()` is what makes one store shape work for both a per-user grant (Google Calendar —
the key is the user id) and a tenant-wide install (a Slack bot token shared by a whole workspace —
the key is the tenant id). Core stores and looks up grants by whatever key the resolver chooses;
it never assumes "one connection, one user."

## Declaring one

```python
from rb2.auth.connections import OAuth2Resolver, GOOGLE

app.add_connection(
    "google-calendar",
    display_name="Google Calendar",
    description="Let the assistant add and cancel calendar events for your trips.",
    resolver=OAuth2Resolver(
        provider=GOOGLE,
        scopes=["https://www.googleapis.com/auth/calendar.events"],
        scope_kind="user",
    ),
)
app.connection_tools("google-calendar")(GoogleCalendarTools)
```

`add_connection` raises if the id is already declared; `connection_tools(connection_id)` is a
class decorator that raises if tools are already registered for that connection, or if no
connection with that id was ever declared. See
[Build connected tools](build-connected-tools.md) for what `GoogleCalendarTools` looks like.

At boot, `RagbitsApp.fastapi()` validates every declared connection's tool class — constructor
shape, tool name legality, and JSON-Schema expressibility across every SDK adapter the app
serves — and calls `validate()` on any resolver that implements `Validatable`. A connection that
can't possibly work fails the server's startup, not a user's first turn.

## Reaching the widget

The connection **catalog** — id, display name, description — rides the unauthenticated
`GET /api/config` endpoint under `connections.available`, so the widget can decide whether to
offer the connections affordance at all before making any authenticated call. Per-user
connected/disconnected status is a separate, authenticated call
(`GET /api/connections`) — the catalog never carries who's connected to what.

The widget only shows the connections panel in the full/standalone variant with at least one
declared connection: the popup-based OAuth2 flow (see
[OAuth 2.0 connections](oauth2-connections.md)) runs against the browser's own cookie session,
which the embedded and popup variants don't carry.

The panel is a section at the foot of the widget's sidebar rail, below the conversation list —
the one sidebar toggle in the header opens both, and there is no separate connections toggle.

## Decisions behind this

- **ADR 0006 — Connections are resolver-shaped: two protocols, one generic router.** The full
  rationale, including the rejected alternatives: a `kind: Literal[...]` dispatch, a declarative
  YAML manifest, and a `Connection` base class subclassed per provider.
