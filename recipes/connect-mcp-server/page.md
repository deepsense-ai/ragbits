## Goal {#goal}

An agent that uses the tools of a remote MCP server: a ticket system, a database, your own service. It may call only the tools you allow.

This connects to a server. To let other programs use your agent over MCP, see [the MCP channel](../../website/pages/channel-mcp.md).

## Questions this answers {#questions}

### How do I create an MCP client in Python?

Open a streamable HTTP connection, start a `ClientSession`, call `initialize()`, then `list_tools()` and `call_tool()`. `_with_server` below does that, with a time limit.

Related: [Correct way to create mcp client?](https://stackoverflow.com/questions/79872556) (Stack Overflow).

### Why use MCP when I can write a function?

For one function in your own project, write a function. MCP pays off when a tool already exists as a server, or when several agents use it.

Related: [Why are MCPs needed at all?](https://stackoverflow.com/questions/79866688) (Stack Overflow), [Ask HN: Why do we need MCP?](https://news.ycombinator.com/item?id=49488654) (Hacker News).

### How do I limit which MCP tools an agent can call?

Check the name in code on each call, not only in the prompt. This recipe allows the tools the server marks as read-only, or the ones you name.

Related: [How to add list of tool filtered based on JWT token?](https://stackoverflow.com/questions/79864083) (Stack Overflow).

## Run it {#run-it}

```bash
ragbits init --name my-assistant --framework pydantic_ai --recipes connect-mcp-server
cd my-assistant
```

The recipe also works with `openai_agents` and `claude_agent`, and [together with other recipes](../help-centre/page.md). Set `MCP_SERVER_URL` in `.env`, and `MCP_SERVER_TOKEN` if the server needs a sign-in. Also set the key for your model.

```bash
ragbits up
```

Ask "Which tools can you use?". Only tools marked as read-only are listed until you name others in `MCP_ALLOWED_TOOLS`.

To try the chat without a key or a server, use Pydantic AI and add `PYDANTIC_AI_MODEL=test` to `.env`.

## How it works {#how-it-works}

The recipe is one file with two tools.

```python file="connect_mcp_server.py"
```

| Part | Connects to |
| --- | --- |
| `list_mcp_tools`, `call_mcp_tool` | Given to the agent through `TOOLS`. |
| `_with_server` | Opens the connection to `config.mcp_server_url` for one use, with `config.secrets.mcp_server_token` as the bearer token. |
| `_allowed` | Used by both tools, so a tool that is not listed cannot be called either. |

1. The model calls `list_mcp_tools` and gets names, descriptions and input schemas.
2. It calls `call_mcp_tool` with a name and the arguments as JSON. The name is checked against the allowed ones first.
3. A refused connection, a timeout or a failing tool comes back as an `error` the model can report.

## Test it {#test-it}

Without a server of your own, save this as `shop_mcp.py` and run `uv run shop_mcp.py`:

```python title="shop_mcp.py"
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

server = FastMCP("shop", port=9000)


@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
def stock(item: str) -> str:
    """How many of an item are in stock."""
    return f"7 of {item}"


@server.tool()
def order(item: str) -> str:
    """Order an item."""
    return f"ordered {item}"


server.run(transport="streamable-http")
```

1. Set `MCP_SERVER_URL=http://127.0.0.1:9000/mcp` and restart the project.
2. Ask "How many lamps are in stock?". The answer is 7.
3. Ask it to order a lamp. The call is refused, because `order` is not marked as read-only.
4. Set `MCP_ALLOWED_TOOLS=stock,order`, restart and ask again. The order goes through.
5. Stop `shop_mcp.py` and ask again. The assistant says that the server could not be used.

## Change it {#change-it}

- **The allowed tools.** Set `MCP_ALLOWED_TOOLS` to their names. It replaces the read-only rule.
- **When to use them.** Say in `INSTRUCTIONS` what the server is for, such as "for questions about orders".
- **A second server.** Copy the file under another name, and rename the two tools and the variables.

## Limits {#limits}

- **"Read-only" is the server's own claim.** For a server you do not trust, name the tools yourself.
- **Everybody shares one token.** Each user acts with its rights. For an account per person, use [connections](../../website/pages/ext-connections.md).
- **What a tool returns can carry instructions.** The prompt tells the model to ignore them. That lowers the risk and does not remove it.
- **HTTP only.** Servers started as a local command (stdio) are left out.
- **Each call opens a connection.** That is simple and survives a restart of the server, and costs a little time.
