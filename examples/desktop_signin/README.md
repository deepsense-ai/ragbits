# Desktop sign-in — the desktop app with a username and password

The smallest project the [desktop app](../../channels/rb2-desktop/README.md) signs in to. It runs
behind the launcher (`ragbits up`), whose email-and-password accounts are the way in, and serves
`auth(authorization_server=True)` so the app can sign in through the browser.

| What | Where |
| --- | --- |
| The agent, the desktop channel and the authorization server | `server.py` |
| The launcher's configuration | `ragbits.toml` (and `.ragbits/ragbits.toml`, which `serve.sh` writes) |
| Start the local server and create the account | `serve.sh` |

## Run it

```bash
examples/desktop_signin/serve.sh
```

`serve.sh` builds and starts the launcher on `127.0.0.1:$PORT` (default 8310), claims the
launcher's one-time owner setup with `DESKTOP_USER` (default `demo@ragbits.local`) and
`DESKTOP_PASSWORD` (default: generated once into `.ragbits/password`), and prints both. The launcher and
OAuth issuer use the same loopback URL, `http://127.0.0.1:8310` by default. If you set `PORT`,
use that port in the app command below as well.

Model keys come from `ENV_FILE` (default: the repository's `.env`). Without `OPENAI_API_KEY` or
`PYDANTIC_AI_MODEL` the agent answers with Pydantic AI's offline `test` model.

## Sign in from the app

```bash
cargo run --manifest-path channels/rb2-desktop/app/Cargo.toml -- --setup --server http://127.0.0.1:8310
```

**Sign in…** opens the browser: *Continue with Email address and password*, the launcher's sign-in
form, then the consent page — **Allow**. The browser comes back to the app on a loopback port; the
app exchanges the code, saves `credentials.json` and only then shows *Signed in to ragbits desktop*
in the browser. **Save and start** puts the pet in the corner.

A download from the server (`GET /api/desktop/download/<platform>`) names the server already and
starts the browser sign-in on first launch.
