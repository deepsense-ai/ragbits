# Build connected tools

A connected tool is a plain Python class. The framework turns its public async methods into
tools and its constructor argument into a live credential, without the class ever importing an
agent SDK.

## The shape a tool class must have

```python
class GoogleCalendarTools:
    def __init__(self, access_token: str) -> None:
        self._token = access_token

    async def create_calendar_event(
        self,
        summary: str,
        date: str,
        start_time: str,
        end_time: str,
        description: str | None = None,
        timezone: str | None = None,
    ) -> str:
        """Create an event on the user's primary calendar.

        Args:
            summary: Short title for the event.
            date: Event date, YYYY-MM-DD.
            ...
        """
        ...
```

- **The constructor takes exactly one argument: the resolved credential.** Name it whatever reads
  best in the class — the framework doesn't care, it just calls `cls(credential)`.
- **Every public `async def` instance method becomes a tool**, discovered by name — private,
  underscore-prefixed helpers are skipped, and so are `@staticmethod`/`@classmethod` methods
  (they can't reach `self`, so they can't reach the credential either; declaring one is a
  boot-time validation error, not a silent skip).
- **The Google-style `Args:` docstring section is parsed** and turned into a per-parameter
  description surfaced to whichever agent SDK ends up calling the tool.
- **A tool never raises into the model.** Every failure path — a network error, an expired
  credential, a duplicate write — returns a human-readable string instead of an exception, so a
  tool call failure becomes something the model can react to in conversation rather than a run
  that crashes.

## Discovery is class-level, not instance-level

Tool *descriptions* (name, docstring, parameter schema) are computed by inspecting the class,
never an instance — inspecting an instance would call `getattr` on every attribute including any
`@property`, which could execute real work (a lazy client, a network call) on every single turn
just to describe the tool. Instantiation — the point where the resolved credential is actually
handed to `__init__` — happens once per turn, only for connections the caller currently has a
usable credential for.

Tool names are connection-qualified (`{connection_id}__{method_name}`) so two different
connections can each expose a method with the same name without colliding. Every parameter's type
hint must be expressible in the schema every agent SDK the app serves can actually consume — a
`dict` parameter, for instance, is rejected at boot rather than silently downgraded, because
strict-mode function calling in some SDKs can't express an open-ended object shape.

## Handling real API friction

The way `GoogleCalendarTools` handles Google Calendar's actual API is the pattern worth copying,
not just the shape:

- Calendar's API rejects a bare `dateTime` with no explicit `timeZone` — the tool resolves and
  caches the calendar's own timezone once per instance rather than assuming UTC or guessing.
- A `401` from the API is translated into a re-authentication hint string; a network failure into
  an "unreachable" hint — both readable by the model, neither a raw exception.
- A duplicate create (a `409`, generated from a deterministic id derived from the event's date and
  summary) becomes an actionable "this already exists" message rather than a raw error — which
  also makes a retried tool call idempotent instead of double-booking.

## Decisions behind this

- **ADR 0007 — Connection tools resolve in core; each SDK adapter only renders them.** Why tool
  discovery, credential resolution, and validation all live in SDK-agnostic core code, with each
  adapter doing nothing but rendering the result into its own native shape — see
  [Share tools across agent SDKs](share-tools-across-agent-sdks.md).
