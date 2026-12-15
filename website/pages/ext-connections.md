---
title: connections
head_title: connections · ragbits v2 extensions
eyebrow: Extension
lede: Tools that call another service with a credential the server looks up for each turn, so the model can use the service and never sees the key.
meta:
  - Package <code>rb2-connections</code>
  - Shows up in the chat and the workspace menu
---

## Use case {#use-case}

**Look up orders without showing the model a key.** "Where is my order A-10432?" The answer lives in Acme's order system, which takes an API key the model must never see.
{: .uc }

Acme Helpdesk is the support agent every extension page uses as its example. A connection is a third-party service the model may call through tools. With connections configured, the agent gets a `lookup_order` tool whose key stays on the server, and the customer's question becomes one tool call and an answer.

## Set it up {#set-it-up}

```bash
uv add rb2-connections
```

Connections is installed with an empty catalog: its routes exist, but there is nothing to call and the chat shows nothing. It does its work once you declare connections on a catalog object and list that object in `app.configure([...])`.

Set `ACME_ORDERS_KEY` in the server environment. The following example uses a small fixture for the order data. In a real client, use `self._key` to authenticate the order request and return only the fields the customer can see.

```python title="server.py"
import json

import rb2
from rb2.connections import StaticApiKeyResolver, connections
from rb2.web import WebChannel

app = rb2.create_app()
app.add_channel(WebChannel())
ORDERS = {"A-10432": {"item": "Kettle", "status": "delivered"}}

conns = connections()
conns.add(
    "acme-orders",
    display_name="Acme Orders",
    description="Look up orders, deliveries and refunds.",
    resolver=StaticApiKeyResolver(env_var="ACME_ORDERS_KEY"),
)
```

Attach a tool class to it. The constructor receives the credential, and every public `async` method becomes a tool named `<connection id>__<method>`:

```python title="server.py"
@conns.tools("acme-orders")
class OrderTools:
    def __init__(self, credential: str) -> None:
        self._key = credential

    async def lookup_order(self, order_id: str) -> str:
        """Look up one order by its id (A-12345): the item, its status and the delivery."""
        order = ORDERS.get(order_id.upper())
        return json.dumps({"order_id": order_id.upper(), **order}) if order else f"No order {order_id}."
```

Configure the catalog before building the server. Startup validates the tool classes and resolvers that implement `validate()`. A missing static key simply leaves out the tool.

```python title="server.py"
app.configure([conns])
```

Acme Helpdesk attaches `RagbitsTools` to its Pydantic AI agent. It gets `acme-orders__lookup_order` only when the key resolves. Supply your own `MODEL` and `INSTRUCTIONS`. See the [agent function](ext-skills.html#set-it-up) for how to register and run the agent.

```python title="server.py"
from pydantic_ai import Agent
from rb2.adapters.pydantic import RagbitsTools

agent = Agent(MODEL, instructions=INSTRUCTIONS, capabilities=[RagbitsTools(context=True)])
```

### Connect a GitHub account {#github}

For a service each person authorizes, add an `OAuth2Resolver` to the same catalog before `app.configure([conns])`. Register `{BASE_URL}/api/connections/callback` with the provider. Use the public URL of your server for `BASE_URL`, or pass an explicit `redirect_uri`.

This example lets the app’s own GitHub client use a GitHub App user token. Set the two environment variables in your deployment and pass them explicitly. The GitHub App’s permissions and installations determine access, so use `scopes=[]`. For a GitHub OAuth App, pass the OAuth scopes you need instead.

```python title="server.py"
import os

from rb2.connections import GITHUB, OAuth2Resolver, connection_credential

conns.add(
    "github",
    display_name="GitHub",
    resolver=OAuth2Resolver(
        provider=GITHUB,
        scopes=[],
        client_id=os.environ["GITHUB_CLIENT_ID"],
        client_secret=os.environ["GITHUB_CLIENT_SECRET"],
    ),
    credential_only=True,
)


async def list_repositories(user_context, github_client):
    token = await connection_credential(conns, "github", user_context)
    if token is None:
        return "Connect GitHub in Workspace → Connections first."
    return await github_client.list_repositories(token=token)
```

Pass the served turn’s `user_context` and your own client to this helper. A credential-only declaration adds no model tool or Connect card. To expose tools instead, omit `credential_only=True` and register a class with `@conns.tools("github")` as above. GitHub sign-in via [auth](ext-auth.html) is a separate choice. For [skill publishing](ext-skills.html#publishing), your app must also implement `SkillPublisher`.

For Google Calendar, use `provider=GOOGLE` from `rb2.connections` and `scopes=["https://www.googleapis.com/auth/calendar.events"]`. Only `GOOGLE` reads default client credentials from the environment.

## What people see {#what-people-see}

<figure class="shot pair"><a href="assets/tour/connections-tool-call.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/connections-tool-call.webp" width="1600" height="950" loading="lazy" alt="A chat turn: the user asks where order A-10432 is, the agent calls acme-orders__lookup_order once and answers that it was delivered on 3 November."></a><a href="assets/tour/connections-panel.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/connections-panel.webp" width="1600" height="950" loading="lazy" alt="The Connections panel listing Acme Orders as available."></a><figcaption>The tool call in the turn, and the Connections panel. For a per-person service such as Google Calendar, the panel offers a Connect button and the tokens stay on the server.</figcaption></figure>

- **In the turn:** the tool call and its result, like any other tool. When the model calls a placeholder tool, a card in the conversation offers <i>Connect</i>, then <i>Continue</i>.
- **In the workspace:** the Connections panel shows connection status. Opening it can refresh an expired token. A static key shows as <i>Available</i> or <i>Not configured</i>; a per-person connection has <i>Connect</i> and <i>Disconnect</i>, and <i>Connect all</i> when several share one consent screen. The menu entry counts the connections still waiting.
- **Consent:** connecting opens the service's own consent screen in a popup, which closes when it is done.

## Options {#options}

`connections(...)` builds the catalog:

| Option | Default | What it does |
| --- | --- | --- |
| `result_page` | `None` | A path on your server, such as `"/connections/result"`, where your app renders the consent popup itself. Without one the extension serves a plain page. |
| `workspace_entry` | `True` | `False` removes the Connections entry and its panel, for an app that lists connections itself. The card in the conversation stays. |

`conns.add(connection_id, ...)` declares one connection:

| Option | Default | What it does |
| --- | --- | --- |
| `display_name` | required | What the panel and the card call it. |
| `resolver` | required | `StaticApiKeyResolver(env_var=...)` for one project key, `OAuth2Resolver(provider=..., scopes=[...])` for a consent flow, or your own class. |
| `description` | `None` | One line under the name in the panel. |
| `restricted` | `False` | Offers the connection only to people who hold the scope `connections:<id>`. Hand `conns.scopes()` to [permissions](ext-permissions.html) so a role can hold it. |
| `prompt_to_connect` | `True` | `False` hides the tools until the person has connected, with no card. |
| `credential_only` | `False` | Says your own code reads the credential with `connection_credential(...)` and no tool class is coming. Without it, a connection with no tools is reported at startup. |
| `shared_credentials` | `None` | Several named shared keys, such as production and sandbox, of which an operator picks one per service account. |

`OAuth2Resolver` also takes `scope_kind` (`"user"` by default, `"tenant"` for one grant shared by the whole tenant), `client_id`, `client_secret` and `redirect_uri`, which defaults to `{BASE_URL}/api/connections/callback`. For `GOOGLE` the client defaults to `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`. Set `RAGBITS_CONNECTION_ENCRYPTION_KEY` to a Fernet key in production: without it stored credentials are kept in plain text and the server logs a warning.

## How it works {#how-it-works}

- **Storage.** A grant is the stored credential of one connection for one person, or for one tenant with `scope_kind="tenant"`. It lives in the app's own database, encrypted when the key above is set. A static key has no grant: it is read from the environment each time.
- **Before the turn.** The server checks access before reading a grant. When a credential resolves, the server constructs the tool class with it and binds its methods for the turn. A resolver or constructor failure skips that connection without breaking the others.
- **Disconnected tools.** An authorized, signed-in person with a consent flow gets placeholders with the original tool names and schemas by default. Calling one asks the person to connect and leaves the service untouched. A later turn resolves the tools again. No placeholders appear for a missing static key, a missing required scope, anonymous users, service accounts or `prompt_to_connect=False`.
- **Refresh token rotation.** When an access token expires, the resolver saves the replacement refresh token if the provider sends one, otherwise it retains the previous one. Only a refresh against the current grant revision can write. Concurrent refreshes reread the winning grant, and a late response cannot restore a disconnected grant. A failed refresh writes nothing.
- **Reconnect.** If the stored grant is unreadable after an encryption key change, or its reported scopes no longer cover the requested ones, the person must authorize again. Changing the encryption key does not re-encrypt old grants.
- **Tool results.** Core screens what a tool returns and replaces a credential with a labelled placeholder before the result reaches the model.
- **Routes.** Under `/api/connections`: the person's status for each connection, `/{id}/authorize` and `/authorize-all` to start a consent, `/callback` for the service's redirect, and `DELETE /{id}` to disconnect. Status, authorization and disconnect require a signed-in person. The callback uses single-use state valid for ten minutes. The popup’s `/connecting` page and `/results/{result_id}` also work without a session. The result ID expires after five minutes. Under `RAGBITS_AUTH_DISABLED=1` every route answers 503.
- **Erasure.** A grant belongs to the person, not to a conversation, so deleting a conversation removes nothing. <i>Disconnect</i> deletes the grant. Erasing a tenant removes the bindings of its service accounts; grants are keyed by the resolver's own key and are not swept by it.
- **What an operator can switch.** List the catalog as `behind_feature_flag(conns)` and an operator can switch it from the console's Plugins page: off, the routes answer 404 and the tools sit out every turn. Tool results are screened for credentials. If the detector fails, the result goes through unchecked and the failure is logged and counted. `RAGBITS_TOOL_RESULT_SCREEN=off` turns the screening off.

## Related {#related}

- [Credential screening](credential-screening.html): what is checked before a tool result reaches the model, and the policy when the check fails.
- [Slack](channel-slack.html): the Slack connection and the tools it gives the agent.
- [permissions](ext-permissions.html): decide who may use a restricted connection.
- [auth](ext-auth.html): sign-in. Connections need a signed-in person to key a grant on.
- [skills](ext-skills.html): written procedures that tell the agent when to use these tools.
- [Setting up an agent](agents.html): how every SDK receives these tools, and the roster that decides which extensions an agent sees.
- Source: [`extensions/rb2-connections`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-connections), used in [`examples/extension_tour`](https://github.com/deepsense-ai/ragbits/tree/main/examples/extension_tour).

<div class="next" data-ext-next></div>
