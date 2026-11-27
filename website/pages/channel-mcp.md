---
title: MCP channel
eyebrow: Guide
lede: Serve your application's tools and resources to MCP clients such as Claude Desktop, an IDE or another agent, as the person or service account each request's credential resolves to.
---

## What it serves

`rb2-mcp` is a channel that makes the application an MCP (Model Context Protocol) server over streamable HTTP. A client lists the tools and resources you chose and calls them directly. No agent runs and no turn starts: the channel exposes the application's tools, not its agents.

Every request is authenticated on its own. The caller is a signed-in person, through OAuth, or a service account, through a key an operator mints. What that caller sees is decided on each request from the account's current roles and scopes.

## Add the channel

```bash
uv add rb2-mcp
```

```python title="server.py"
from rb2.ext import Principal
from rb2.auth import auth
from rb2.mcp import McpResource, mcp


async def lookup_order(order_id: str) -> dict:
    """Look up one order by its id (A-12345): the item, its status and the delivery."""
    ...


async def my_orders(principal: Principal) -> list[dict]:
    """The caller's own orders."""  # `principal` is the caller, never an argument
    ...


app.configure([auth(authorization_server=True)])  # lets people connect an OAuth client
app.add_channel(
    mcp(
        tools=[lookup_order, my_orders],
        resources=[McpResource("acme://returns-policy", "Returns policy", read=POLICY, mime_type="text/markdown")],
        name="Acme Helpdesk",
    )
)
```

### The `mcp(...)` arguments

| Argument | Default | What it does |
| --- | --- | --- |
| `tools` | `()` | The tools to serve: functions, or `rb2.declare_tool` declarations. A name listed twice is refused. |
| `resources` | `()` | The resources to serve, each an `McpResource`. A URI listed twice is refused. |
| `bind` | `None` | Runs a declaration for a caller: `bind(declaration, principal)` returns the handler for that caller, or `None` to refuse. Sync or async. Required when any tool is a declaration. |
| `path` | `"/mcp"` | The endpoint. A literal absolute path with no trailing slash. |
| `name` | `"ragbits"` | The server name a client is told. |
| `instructions` | `None` | The instructions a client is told about the server. |
| `scope` | `None` | A scope every caller must hold to use the endpoint at all. |
| `tenant` | `None` | The tenant service account keys are minted in. Unset, the default tenant (`RAGBITS_TENANT_ID`). |
| `service_account_role` | `None` | The role a service account starts with when minting a key creates it. |

## Tools

A function becomes a tool named after the function, described by its docstring, with an input schema from its type hints. Every parameter needs a type annotation.

- **The caller.** A parameter typed exactly `Principal` is filled with the caller and hidden from the client. Use it to return only that person's data.
- **Scopes.** A tool annotated with a scope is listed and callable only for a caller who holds it. An unknown tool, a missing scope and a binder's refusal all answer the same sentence, so a caller learns nothing about tools it cannot see.
- **Hints.** The annotation's title and its read-only, destructive, idempotent and open-world flags are passed to the client as MCP tool annotations.
- **Results.** A string is returned as text. A tool with a declared return type also returns structured content with an output schema; a result that is not an object is wrapped as `{"result": ...}`.
- **Failures.** Bad arguments are answered with the validation errors, without the input. Any other exception is answered as `Tool <name> failed: <ExceptionType>` and logged in full on the server.

```python title="server.py"
import rb2


@rb2.annotate_tool(title="Refund an order", destructive=True, scope="orders:refund")
async def refund_order(order_id: str, principal: Principal) -> str:
    """Refund one order in full."""
    ...
```

Tool results pass through the same credential screening as an agent's tool results. See [Credential screening](credential-screening.html).

## Resources

An `McpResource` is one entry in the client's resource list.

| Field | Default | What it holds |
| --- | --- | --- |
| `uri` | required | The resource's URI, such as `acme://returns-policy`. |
| `name` | required | Its name in the list. |
| `read` | required | The content itself, as `str` or `bytes`, or a function returning it. A function with a parameter receives the calling `Principal`. Sync or async. |
| `description`, `title` | `None` | Shown to the client. |
| `mime_type` | `None` | Unset, `text/plain` for text and `application/octet-stream` for bytes. |
| `scope` | `None` | Hides the resource from a caller who does not hold it. |

Text is served as text and `bytes` as a blob. A function that returns anything else has its result serialised as JSON. Resource content is not credential-screened, and a synchronous `read` function runs on the server's event loop, so keep it short.

## How a client authenticates {#how-a-client-authenticates}

<div class="cards">
  <div class="card"><span class="id">A person</span><p>Connects an OAuth client to the endpoint's URL. The client discovers the project as its authorization server, registers itself, and sends the person to sign in and consent. Needs <code>auth(authorization_server=True)</code>.</p></div>
  <div class="card"><span class="id">A service account</span><p>Sends a key an operator minted in the console: <code>Authorization: Bearer ragbits_sk_…</code>. A service account is a project account that is not a person, with roles and scopes of its own.</p></div>
</div>

### A person, through OAuth

`auth(authorization_server=True)` makes the project an OAuth authorization server for clients a person connects. It is off unless you ask for it. The flow needs no setup per client:

1. The client calls the endpoint without a credential and is answered 401 with a `WWW-Authenticate: Bearer` challenge naming the endpoint's metadata.
2. The metadata names the project as the authorization server. The client registers itself. Every client is public and must use PKCE with S256.
3. The person signs in through the launcher's sign-in, as for the web chat, and is shown a consent page naming the client and the endpoint. Consent is asked every time.
4. The client receives an access token valid for one hour and a refresh token valid for thirty days. A refresh token is single-use and rotates; presenting one twice revokes every token of that consent.

A token names the endpoint it was issued for and is accepted only on requests under that path. An operator who disables the person stops their tokens on the next request. There is no page where a person lists or revokes the clients they connected; a client can revoke its own token at `/oauth/revoke`.

### A service account, through a key

1. Open **Channels → MCP** in the launcher console. The page shows the endpoint's URL and the *Service account keys* panel.
2. Name the service account, an existing one or a new name, and give the key a label such as "Claude Desktop". A new account is created in the channel's tenant with `service_account_role`.
3. Copy the secret. It is shown once, as `ragbits_sk_<id>_<secret>`; the server keeps only a digest.

Minting needs `admin:channels:manage` and, because it names a service account, `admin:auth:users:manage`. A key has no expiry. Revoking it in the same panel refuses the client from its next call, and so does disabling the account. A key opens only the endpoint it was minted for: presented anywhere else it is answered 403.

## The routes

| Route | What it is |
| --- | --- |
| `GET`, `POST`, `DELETE /mcp` | The MCP endpoint (streamable HTTP). 401 without a valid credential, 403 with `insufficient_scope` when the caller lacks the channel's `scope`. |
| `GET /.well-known/oauth-protected-resource/mcp` | The endpoint's protected-resource metadata: its URL and, when the project serves an authorization server, who issues its tokens. Also served at `/.well-known/oauth-protected-resource` unless something else answers there. |
| `GET /.well-known/oauth-authorization-server` | The authorization server's metadata. |
| `POST /oauth/register` | Dynamic client registration. |
| `GET`, `POST /oauth/authorize` | The consent page and the person's decision. |
| `POST /oauth/token` | Exchanges an authorization code or a refresh token. |
| `POST /oauth/revoke` | Revokes a token. |

The last five exist only with `auth(authorization_server=True)`. A different `path` moves the first two with it.

## Connect a client

Give the client the endpoint's URL: `BASE_URL`, the address the launcher serves the project at, followed by `/mcp`. The console's **Channels → MCP** page shows it ready to copy.

For a person, the URL is all an OAuth-capable client needs. For a service account, add the key as a bearer header. How that is written depends on the client. For one that reads an `mcpServers` map, such as Claude Code's `.mcp.json`:

```json title=".mcp.json"
{
  "mcpServers": {
    "acme-helpdesk": {
      "type": "http",
      "url": "https://helpdesk.acme.dev/mcp",
      "headers": { "Authorization": "Bearer ragbits_sk_..." }
    }
  }
}
```

<div class="note warn"><span class="glyph">!</span><p>A key is a bearer credential with everything its service account holds. Give each client its own key so you can revoke one without the others, and keep keys out of files you commit.</p></div>

## What is recorded

- A tool call here is not a turn: it creates no conversation, no history and no usage row.
- A failing tool is logged on the server with its exception.
- A key records when it was last used, updated at most once a minute. The console shows it beside the key.

## Limits

- Tools and resources only. Prompts, resource templates, sampling and server-initiated notifications are not served.
- The server is stateless: each request stands alone and no MCP session is kept.
- One MCP channel per application.
- With no identity extension that issues OAuth tokens or keeps service account keys, nobody can connect. The console page says so.
- Scopes requested by an OAuth client do not narrow what the person holds: the token acts with the account's own roles and scopes.

<div class="next">
  <a href="channel-slack.html"><small>Previous</small>Slack</a>
  <a class="fwd" href="channel-desktop.html"><small>Next</small>Desktop app →</a>
</div>
