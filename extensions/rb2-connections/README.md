# rb2-connections

Tools that call another service with a credential the server looks up for each turn. The model can use
the service and never receives the key. A connection uses one key for the whole project, or an OAuth
grant that each person gives from the chat. Imports as `rb2.connections`.

## Install

```sh
uv add rb2 rb2-connections rb2-adapters-pydantic
```

Installed alone, the extension has an empty catalog and the chat shows nothing.

## Example

Save this as `server.py` and set `ACME_ORDERS_KEY` in the server's environment. The example answers from a fixture. A real client
would send `self._key` with its request.

```python
import json

import rb2
from pydantic_ai import Agent
from rb2.adapters.pydantic import RagbitsTools
from rb2.connections import StaticApiKeyResolver, connections

ORDERS = {"A-10432": {"item": "Kettle", "status": "delivered"}}

conns = connections()
conns.add(
    "acme-orders",
    display_name="Acme Orders",
    description="Look up orders, deliveries and refunds.",
    resolver=StaticApiKeyResolver(env_var="ACME_ORDERS_KEY"),
)


@conns.tools("acme-orders")
class OrderTools:
    def __init__(self, credential: str) -> None:
        self._key = credential

    async def lookup_order(self, order_id: str) -> str:
        """Look up one order by its id."""
        order = ORDERS.get(order_id.upper())
        return json.dumps(order) if order else f"No order {order_id}."


app = rb2.create_app().add_channel(rb2.WebChannel())
app.add_agent(Agent("test", capabilities=[RagbitsTools()]), name="helpdesk")
app.use(conns)

if __name__ == "__main__":
    app.run()
```

For a local test without sign-in, run it with `RAGBITS_AUTH_DISABLED=1 uv run server.py`. Remove that
variable before you expose the service to anyone else.

Every public `async` method becomes a tool named `<connection id>__<method>`, here
`acme-orders__lookup_order`. When the variable is not set, the tool is left out.

For a service each person authorizes, use `OAuth2Resolver` with a provider such as `GOOGLE` or
`GITHUB`, and register `{BASE_URL}/api/connections/callback` with that provider. The chat then offers
a Connect button, and the tokens stay on the server.

## Limits

- Set `RAGBITS_CONNECTION_ENCRYPTION_KEY` to a Fernet key in production. Without it, stored OAuth
  credentials are kept in plain text and the server logs a warning.
- Changing that key does not re-encrypt stored grants. People have to connect again.
- An OAuth connection needs a signed-in person, for example through
  [auth](https://ragbits.dev/ext-auth.html).
- A tool's code receives the credential. Tool results are screened for credentials before they reach
  the model, but return only the fields the person may see.

## Documentation

[Connections](https://ragbits.dev/ext-connections.html) covers OAuth setup, every option, restricted
connections and the API routes.
