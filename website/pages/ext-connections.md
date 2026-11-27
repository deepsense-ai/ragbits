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

Declare a connection with a resolver, the object that knows how to get the credential. `StaticApiKeyResolver` reads one environment variable:

```python title="server.py"
from rb2.connections import StaticApiKeyResolver, connections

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

List the catalog. A broken tool class or resolver fails the server start, not a turn:

```python title="server.py"
app.configure([conns])
```

The agent picks up the turn's tools through its adapter package, so it gets `acme-orders__lookup_order` only when the key resolves. Acme Helpdesk attaches `RagbitsTools` to its Pydantic AI agent. An agent function can pass `toolsets=build_tools() or None` to each run instead:

```python title="server.py"
from rb2.adapters.pydantic import RagbitsTools

agent = Agent(MODEL, instructions=INSTRUCTIONS, capabilities=[RagbitsTools(context=True)])
```

For a service each person signs in to, such as Google Calendar, use `OAuth2Resolver`. The person connects once from the chat, and the tokens are stored and refreshed on the server:

```python title="server.py"
from rb2.connections import GOOGLE, OAuth2Resolver

conns.add(
    "google-calendar",
    display_name="Google Calendar",
    resolver=OAuth2Resolver(
        provider=GOOGLE, scopes=["https://www.googleapis.com/auth/calendar.events"], scope_kind="user"
    ),
)
```

## What people see {#what-people-see}

<figure class="shot pair"><a href="assets/tour/connections-tool-call.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/connections-tool-call.webp" width="1600" height="950" loading="lazy" alt="A chat turn: the user asks where order A-10432 is, the agent calls acme-orders__lookup_order once and answers that it was delivered on 3 November."></a><a href="assets/tour/connections-panel.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/connections-panel.webp" width="1600" height="950" loading="lazy" alt="The Connections panel listing Acme Orders as available."></a><figcaption>The tool call in the turn, and the Connections panel. For a per-person service such as Google Calendar, the panel offers a Connect button and the tokens stay on the server.</figcaption></figure>

- **In the turn:** the tool call and its result, like any other tool. When the model reaches for a connection the person has not connected, a card in the conversation offers <i>Connect</i>, then <i>Continue</i>.
- **In the workspace:** the Connections panel lists every declared connection. A static key shows as <i>Available</i> or <i>Not configured</i>; a per-person connection has <i>Connect</i> and <i>Disconnect</i>, and <i>Connect all</i> when several share one consent screen. The menu entry counts the connections still waiting.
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
- **Before the turn.** For every connection with a tool class, the resolver is asked for a credential, refreshing an expired token first. The class is built with it and its methods are handed to the model as tools. The credential stays inside that instance. A connection with no credential contributes no tools, and an error in one connection does not take the others down.
- **Not connected yet.** A connection with a consent flow still offers its tools, as placeholders with the same names and schemas. Calling one runs nothing: it puts the Connect card in the turn and tells the model the person has to connect first.
- **Tool results.** Core screens what a tool returns and replaces a credential with a labelled placeholder before the result reaches the model.
- **Routes.** Under `/api/connections`: the person's status for each connection, `/{id}/authorize` and `/authorize-all` to start a consent, `/callback` for the service's redirect, and `DELETE /{id}` to disconnect. All need a signed-in person except the callback, which trusts a single-use state valid for ten minutes. Under `RAGBITS_AUTH_DISABLED=1` every route answers 503.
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
