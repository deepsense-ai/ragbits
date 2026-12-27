## Goal {#goal}

People sign in before they chat, with a password or their Google account. Each sees only their own conversations, and only the people you name can open the console.

A new project has sign-in turned off so that you can try it. Do this before anybody else can reach it.

## Questions this answers {#questions}

### How do I add login to an AI agent app?

Let something in front of the agent sign people in, and hand the agent a verified identity. In Ragbits the launcher does that, so the agent never sees a password.

Related: [Chainlit triggers header_auth_callback before OAuth and shows error UI when header auth fails](https://stackoverflow.com/questions/79887960) (Stack Overflow).

### How do I keep the data of several customers apart?

Take the customer from the signed-in account and never from the request. Ragbits stamps each account with a tenant and keeps conversations, memory and files inside it.

Related: [How should a multi-tenant RAG platform partition vector indexes for scalability and retrieval performance?](https://stackoverflow.com/questions/79968814) (Stack Overflow).

### How do I decide what an agent may do in production?

Know who is asking first. Then check that person's rights in the tool, in code, and not in the prompt.

Related: [Ask HN: How do you authorize AI agent actions in production?](https://news.ycombinator.com/item?id=46719774) (Hacker News).

## Run it {#run-it}

This recipe changes `server.py`, which `ragbits init` cannot do for you. Add it to a project you have, or make one first:

```bash
ragbits init --name my-assistant --framework pydantic_ai
cd my-assistant
```

Copy the recipe's file into `recipes/`, install the extensions, and make the edits below.

```bash
uv add rb2-auth rb2-auth-google
```

The quickest way is to let your coding agent do it: give it the address at the top of this page.

## Connect it {#connect-it}

**1. Turn sign-in on.** Remove this line from `.env`. While it is there, everybody is the same administrator.

```diff title=".env"
-RAGBITS_AUTH_DISABLED=1
```

**2. Say who runs the console.** Set `CONSOLE_ADMINS=you@example.com` in `.env`.

**3. Start it** with `ragbits up`. The log has a link that creates the first owner, with a password. Stop here if passwords are enough: the owner adds people in the console under Access, Users.

**4. Add Google.** In Google Cloud, make an OAuth client of the type "Web application" with the redirect address `https://<your address>/api/auth/callback/google`. Set `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` in `.env`, and add this to the project's configuration file (`.ragbits/config.toml`, or `ragbits.toml` if the project has one):

```toml title=".ragbits/config.toml"
[server.console_auth]
allowed_domains = ["example.com"]   # without this line, any Google account can sign in

[[server.console_auth.providers]]
name = "google"
issuer = "https://accounts.google.com"
client_id = "${GOOGLE_CLIENT_ID}"
client_secret = "${GOOGLE_CLIENT_SECRET}"
```

Then run `ragbits restart`.

## How it works {#how-it-works}

The recipe is one short file. Most of the work is configuration.

```python file="add_sign_in.py"
```

| Part | Connects to |
| --- | --- |
| The launcher | Shows the sign-in page, talks to Google, and signs each request it passes on. |
| `setup(app)` | Called by `server.py`. The `auth` extension turns the verified person into an account. |
| `console_role` | Asked at sign-in, until the account has a role. |
| `user_context` | What your agent and tools get: the person's id, e-mail address and roles. |

1. The browser asks for the chat. Without a session, the launcher answers with the sign-in page.
2. After sign-in, the launcher asks the app whether it accepts the person, and the account is made.
3. Every conversation, memory entry and file is stored under that account.

## Test it {#test-it}

1. The server refuses a request without a sign-in. This prints `401`:

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8101/agui -H 'content-type: application/json' \
  -d '{"threadId":"t","runId":"r","tools":[],"context":[],"state":null,"forwardedProps":{},"messages":[{"id":"m","role":"user","content":"hi"}]}'
```

2. Sign in, start a conversation and copy its address. Open it as somebody else. It is not found.
3. Sign in with an address that is not in `CONSOLE_ADMINS`, and open `/admin/`. There is nothing to see.
4. With `allowed_domains` set, try an account from another domain. It is refused.

## Change it {#change-it}

- **Another provider.** GitHub, Slack, Microsoft 365 and any OpenID Connect issuer are described in [Sign-in providers](../../website/pages/sign-in.md).
- **Use the person in a tool.** `rb2.current_context()` returns who is asking. See [Setting up an agent](../../website/pages/agents.md).
- **Finer rights.** Use the [permissions extension](../../website/pages/ext-permissions.md), and [Operator access](../../website/pages/operate-access.md) for the console.

## Limits {#limits}

- **`CONSOLE_ADMINS` counts only until an account has a role.** To take the role away later, use the console.
- **Conversations from before belong to the development account.** They do not move to yours.
- **Use HTTPS.** On a public address the launcher needs `public_url` and a proxy in front. See [Run a project](../../website/pages/operate.md).
- **Signing in does not hide chats from operators.** Add [Keep chats private](../private-chats/page.md) for that.
- **Tools still act with your credentials.** Sign-in does not give the agent access to a person's Google Drive. Use [connections](../../website/pages/ext-connections.md).
