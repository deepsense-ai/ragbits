# Daemon mode and lifecycle

`ragbits up` runs in the foreground until ctrl-c; `ragbits up --daemon` (or `-d`) detaches the same
server into the background, and `ragbits down` stops it. There is no service-manager integration in
this slice — the daemon is a detached process with a pid file, deliberately simple.

## How the daemon detaches

Not a classic double-fork daemonize: the child is **this same binary re-executed as `ragbits up`**,
spawned into its own process group with stdio pointed at `$RAGBITS_HOME/state/server.log`. That
keeps the daemon and the foreground server one code path — same supervisor, same admin surface,
same teardown — and survives the terminal closing (a new process group is never the terminal's
foreground group, so it sees no SIGHUP).

`up --daemon` does not return on hope: it polls the child's `/health` (up to 15 s) and only then
prints the running pid, URL, and log path. A child that exits during startup, or never answers,
is reported as a failure pointing at the log. Starting is also refused when a launcher already
answers on the configured port, or a live pid file exists.

## Files

| Path (under `$RAGBITS_HOME`) | What it is |
| --- | --- |
| `state/server.pid` | The daemon's pid — the handle `ragbits down` uses. Liveness is always re-checked (signal 0 + `/health`), so a stale file from a crashed daemon never blocks the next `up` |
| `state/server.log` | The daemon's own stdout/stderr (supervisor and proxy logs) |
| `state/agents/<name>.log` | Each agent's stdout/stderr — same location as foreground mode |

## Stopping

`ragbits down` SIGTERMs the daemon and **waits** for it to exit (up to 30 s). Waiting is the point:
the daemon's graceful-shutdown path stops every agent process group (SIGTERM, then SIGKILL after
a 5 s grace, serially) before the process ends, so a completed `down` guarantees nothing was
leaked. If the daemon ignores SIGTERM past the deadline, `down` escalates to SIGKILL and says so
honestly: a force-kill skips the shutdown path, so agents it supervised may still be running —
check `ragbits list`.

The same teardown runs on every exit path of the server — ctrl-c on a foreground `up`, SIGTERM
from `down` or a service manager: a launcher exit never leaks agent processes (the constitution's
cancellation rule).

## Per-agent lifecycle while running

- `ragbits start <name>` / `ragbits stop <name>` act **through the running server's admin API** — the
  server owns the process handles. Both fail with a clear message when no `up` is running.
- `ragbits submit …` registers *and starts* a new agent on the live daemon — no restart needed (see
  [the registry](registry-and-config.md)).
- `ragbits list` and `ragbits logs` work directly off the registry and log files, so they are useful
  whether or not the server is running; `list` probes each agent's `/health` directly for its
  state column.

Restarting an agent is `stop` + `start`; there is no automatic restart-on-crash — a crashed agent
shows as `stopped`/`down` and its log says why.
