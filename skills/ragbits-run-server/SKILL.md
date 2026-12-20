---
name: ragbits-run-server
description: Start, stop, restart and inspect a ragbits v2 project's server — ragbits up under the launcher (chat at /, console at /admin/), ragbits up -d, status, logs, start/stop, or uv run server.py bare — plus the .env it needs and what to do when it will not come up. Use when the user asks to run, start, restart or check the server, open the chat or the console, read logs, or after a change that needs a restart (a new extension, an edited server.py, a new .env value).
---

# Run the server

A ragbits v2 project is one Python main file, usually `server.py`.
Run it under the **launcher** (`ragbits`, the CLI the installer put on PATH): it supervises the
process, serves the chat and the operator console, and keeps the logs. Run it bare only to debug.

## Before the first run

```sh
cp -n .env.example .env   # `ragbits init` already did; the launcher refuses to start without .env
uv sync
```

Put the model key in `.env` (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, …). A Claude Agent SDK project
needs none when Claude Code is signed in on the machine. `.env.example` names the model setting
(`PYDANTIC_AI_MODEL`, `OPENAI_AGENTS_MODEL` or `CLAUDE_AGENT_MODEL`). Never print or commit `.env`:
to see what it sets, read the names only (`cut -d= -f1 .env`).

## Under the launcher (the normal way)

From the project directory:

| Command | What it does |
| --- | --- |
| `ragbits up` | Start the launcher and the project in the foreground; Ctrl-C stops both. Prints the links. |
| `ragbits up -d --wait` | Start in the background and require a healthy project. Add `--timeout 60` to set the deadline in seconds. Use plain `up -d` for a console-only deployment. |
| `ragbits status --json` | Inspect the live launcher and project state and ports. |
| `ragbits logs --tail 100` | The project's recent output (`-f` to follow). Read this first when anything fails. |
| `ragbits stop` / `ragbits start` | Stop or start the project while the launcher keeps running — this is a restart. |
| `ragbits down` | Stop the background launcher and its project. |

Use `ragbits restart --wait` after a configuration change. Failed waits tear down a newly launched daemon. An existing daemon remains available.

Where things are (`ragbits up` prints them; the launcher listens on port 8000 unless
`.ragbits/config.toml` says otherwise):

- chat: `http://localhost:8000/`
- operator console: `http://localhost:8000/admin/`
- the app's configuration, as the chat reads it: `http://localhost:8000/api/config`

`start` and `stop` require a console session. If one answers
"refused the call", a person runs `ragbits login --local` once (the same account as the console).
Local `up`, `down`, `restart`, `status` and `logs` work without signing in.

### The first admin account

A new project has no console account and no default password. While none exists, every start of
the launcher writes a one-time link:

```text
Create the application owner (expires in 30 minutes): http://localhost:8000/ragbits/setup?token=…
```

`ragbits up` prints it in the terminal. Under `ragbits up -d` it is in `.ragbits/state/server.log`,
and `ragbits logs` does not show it (that is the project's log). The file keeps earlier starts, so
take the last such line: each start cancels the links before it, and a used or expired link answers
`410`. The person opens it, lands in the console at `/admin/`, and enters an email address and a
password of at least 12 characters; that account is the owner, with the `admin` role. As an agent,
hand the link over and stop there: do not follow it or pick the password. The chat works without
any of this.

## Check it from the shell

```sh
curl -s http://localhost:8000/api/config   # JSON with the title, welcome and uploads: the app is up
```

To run one turn without a browser, write this as `turn.py` and run
`uv run python turn.py "What is the notice period?" lease.txt`. It
prints the tool calls and the answer. A follow-up in the same conversation reuses `threadId` and
sends only the new message.

```python
import base64, json, mimetypes, sys, urllib.request, uuid

text, paths = sys.argv[1], sys.argv[2:]
parts = [{"type": "text", "text": text}]
for path in paths:
    mime = mimetypes.guess_type(path)[0] or "text/plain"
    kind = "image" if mime.startswith("image/") else "document"
    value = base64.b64encode(open(path, "rb").read()).decode()
    parts.append(
        {"type": kind, "source": {"type": "data", "value": value, "mimeType": mime}, "metadata": {"name": path}}
    )
body = {
    "threadId": str(uuid.uuid4()),
    "runId": str(uuid.uuid4()),
    "state": {},
    "tools": [],
    "context": [],
    "forwardedProps": {},
    "messages": [{"id": str(uuid.uuid4()), "role": "user", "content": parts}],
}
request = urllib.request.Request(
    "http://localhost:8000/agui", json.dumps(body).encode(), {"content-type": "application/json"}
)
for line in urllib.request.urlopen(request, timeout=300):
    if line.startswith(b"data: "):
        event = json.loads(line[6:])
        if event["type"] == "TEXT_MESSAGE_CONTENT":
            print(event["delta"], end="", flush=True)
        elif event["type"] in ("TOOL_CALL_START", "TOOL_CALL_RESULT", "RUN_ERROR"):
            print("\n", event["type"], event.get("toolCallName") or event.get("content") or event.get("message"))
```

Restart after: installing or removing a package, editing any `.py` file, changing `.env`.

## Bare (to debug the server itself)

```sh
uv run server.py   # port AGUI_PORT, default 8100; no console, no launcher sign-in
```

Stop the launcher's copy first (`ragbits stop`), or the two fight over the database file.

## When it will not come up

1. `ragbits logs --tail 200` — the traceback is there.
2. `ModuleNotFoundError: rb2.x` — the package is not installed: `uv add rb2-x`
   (`ragbits-install-extension`).
3. An extension refuses to boot — its configuration in `app.configure([...])` is wrong; the error
   names the id. Fix the factory call, or `disabled("<id>")` to get going.
4. A model or auth error on the first message — the key in `.env` is missing or wrong (Claude
   Agent SDK without a key: `claude` is not signed in on this machine).
5. Port in use — another `ragbits up` is running: `ragbits down`, or `ragbits status` to find it.
6. `reading env file` — there is no `.env`: `cp .env.example .env`.
7. The chat page is a "no channel" welcome screen — the main file adds no channel; see
   `ragbits-channels`.
