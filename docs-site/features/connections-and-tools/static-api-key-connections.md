# Static API-key connections

Not every connection is a per-user consent flow. `StaticApiKeyResolver` is the shipped example of
the other shape: one server-side secret, shared by every user, read straight from the
environment.

```python
class StaticApiKeyResolver:
    def __init__(self, *, env_var: str) -> None:
        self._env_var = env_var

    def scope_key_for(self, *, user_id: str, tenant_id: str) -> str:
        return tenant_id  # every user in the tenant shares the same key

    async def resolve(self, grant, *, store, scope_key, connection_id) -> str | None:
        return os.getenv(self._env_var) or None
```

Declared exactly like an OAuth2 connection:

```python
app.add_connection(
    "maps",
    display_name="Maps",
    resolver=StaticApiKeyResolver(env_var="MAPS_API_KEY"),
)
```

## What it deliberately doesn't implement

`StaticApiKeyResolver` implements only `CredentialResolver` — no `Connectable`, no `Validatable`.

- **Not `Connectable`**: there's no consent to obtain and no grant to store, so there's nothing
  for a Connect button to do. The widget's connections panel checks
  `isinstance(resolver, Connectable)` and renders a plain status label — `Available` or
  `Not configured` — instead of a button for this kind of connection. The server enforces the
  same rule: `authorize`/`disconnect` both 404 for a connection whose resolver isn't
  `Connectable`, so there's no route to accidentally call either.
- **Not `Validatable`**: the environment variable may legitimately be set after the server has
  already started, so its absence at boot isn't treated as a configuration error the way a
  missing OAuth2 client secret would be.

Because there's no grant row, `resolve()` reduces to "is the env var set" — no store lookup, no
network call, no expiry to reason about. See
[Declare a connection](declare-a-connection.md) for how the framework decides at boot that a
connection's tool class is even usable, regardless of which resolver backs it.

## Decisions behind this

- **ADR 0006 — Connections are resolver-shaped.** `StaticApiKeyResolver` is the proof case for the
  protocol split: a fully working connection that only ever implements the mandatory protocol.
