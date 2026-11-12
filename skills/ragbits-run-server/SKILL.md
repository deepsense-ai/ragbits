---
name: ragbits-run-server
description: Start, stop, restart and inspect a ragbits v2 project's server — ragbits up under the launcher (chat at /, console at /admin/), ragbits up -d, status, logs, start/stop, or uv run server.py bare — plus the .env it needs and what to do when it will not come up. Use when the user asks to run, start, restart or check the server, open the chat or the console, read logs, or after a change that needs a restart (a new extension, an edited server.py, a new .env value).
---

# Run the server

A ragbits v2 project (package working name `ragbits`) is one Python main file, usually `server.py`.
Run it under the **launcher** (`ragbits`, the CLI the installer put on PATH): it supervises the
process, serves the chat and the operator console, and keeps the logs. Run it bare only to debug.

## Before the first run

```sh
cp -n .env.example .env   # then put the model key in .env (OPENAI_API_KEY, ANTHROPIC_API_KEY, …)
uv sync
```

`.env.example` names the model setting (`PYDANTIC_AI_MODEL`, `OPENAI_AGENTS_MODEL` or
`CLAUDE_AGENT_MODEL`). Never print or commit `.env`.

## Under the launcher (the normal way)

From the project directory:

| Command | What it does |
| --- | --- |
| `ragbits up` | Start the launcher and the project in the foreground; Ctrl-C stops both. Prints the links. |
| `ragbits up -d` | The same, in the background. Use this when you are an agent: a foreground `up` never returns. |
| `ragbits status` | Is the project running, on which port, since when. |
| `ragbits logs --tail 100` | The project's recent output (`-f` to follow). Read this first when anything fails. |
| `ragbits stop` / `ragbits start` | Stop or start the project while the launcher keeps running — this is a restart. |
| `ragbits down` | Stop the background launcher and its project. |

Where things are (`ragbits up` prints them; the launcher listens on port 8000 unless
`.ragbits/config.toml` says otherwise):

- chat: `http://localhost:8000/`
- operator console: `http://localhost:8000/admin/`
- the app's configuration, as the chat reads it: `http://localhost:8000/api/config`

`status`, `start`, `stop` and `logs` talk to the running launcher, which asks who you are: if one
answers "refused the call", run `ragbits login --local` once (the same account as the console).
`logs` also works with the launcher stopped.

Restart after: installing or removing a package, editing `server.py` or `agent.py`, changing `.env`.

## Bare (to debug the server itself)

```sh
uv run server.py   # port AGUI_PORT, default 8100; no console, no launcher sign-in
```

Stop the launcher's copy first (`ragbits stop`), or the two fight over the database file.

## When it will not come up

1. `ragbits logs --tail 200` — the traceback is there.
2. `ModuleNotFoundError: ragbits_x` — the package is not installed: `uv add ragbits-x`
   (`ragbits-install-extension`).
3. An extension refuses to boot — its configuration in `app.configure([...])` is wrong; the error
   names the id. Fix the factory call, or `disabled("<id>")` to get going.
4. A model or auth error on the first message — the key in `.env` is missing or wrong.
5. Port in use — another `ragbits up` is running: `ragbits down`, or `ragbits status` to find it.
6. The chat page is a "no channel" welcome screen — the main file adds no channel; see
   `ragbits-channels`.
