# rb2-mcp

The MCP channel: an application's tools and resources, served as an
[MCP](https://modelcontextprotocol.io) server over streamable HTTP
([ADR 0265](../../docs/adr/0265-the-mcp-channel-serves-the-applications-tools-and-resources.md)).

```python
from rb2.ext import Principal
from rb2.auth import auth
from rb2.mcp import McpResource, mcp


async def search_flights(origin: str, destination: str) -> list[dict]:
    """Find flights between two airports."""
    ...


async def my_bookings(principal: Principal) -> list[dict]:
    """The caller's own bookings."""  # `principal` is the caller, never an argument
    ...


app.configure([auth(authorization_server=True)])
app.add_channel(
    mcp(
        tools=[search_flights, my_bookings],
        resources=[McpResource("travel://policy", "Travel policy", read=POLICY, mime_type="text/markdown")],
    )
)
```

The endpoint is `/mcp` (`path=` changes it). Every request carries a bearer the identity seam resolves:

- **A person** connects an OAuth client (Claude, an IDE) to the URL. The client reads the endpoint's
  protected-resource metadata, registers itself with the project's authorization server
  (`auth(authorization_server=True)`, [ADR 0267](../../docs/adr/0267-the-project-is-an-oauth-authorization-server-for-the-clients-a-person-connects.md)),
  and sends the person to sign in through the launcher and consent. The token it gets opens this
  endpoint only.
- **A service account** uses a key an operator mints on the console's Channels page
  ([ADR 0266](../../docs/adr/0266-a-service-account-is-reached-over-http-by-a-key-an-operator-mints.md)):
  `Authorization: Bearer ragbits_sk_…`. Naming a new account there creates it.

What a caller sees is decided per request from the account's current record: a tool or resource whose
annotations name a `scope` (`rb2.annotate_tool(scope=...)`, `McpResource(scope=...)`) is hidden from
a caller who does not hold it, and `mcp(scope=...)` is one every caller must hold. A tool handed in as a
`rb2.declare_tool` declaration is run by `bind(declaration, principal)`, which answers the handler for
that caller or `None` to refuse.

No turn runs here: the channel exposes the application's tools, not its agents.
