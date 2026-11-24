# rb2-simulations

Operator-run agent simulations behind the launcher console — a serve extension.

A **simulated user** with a **persona** works through a **scenario**'s ordered **tasks** against an
explicitly registered **target**. After every reply a deterministic **check** decides whether the
current task is done; the run moves to the next task until all passed or the turn budget ran out.
Runs, their transcripts and per-turn metrics (latency, tokens, tool calls) are kept in the server's
embedded database for the console's Simulations page, served on the launcher-only `/api/console/simulations` contract
(`ragbits.simulations.v1`).

The idea follows Ragbits' `agent_simulation` (scenarios, tasks, personas, checkers, metrics); no
Ragbits code is imported.

```python
from rb2.simulations import (
    ScriptedSimulatedUser,
    SimulationTarget,
    TargetReply,
    TargetRequest,
    simulations,
)


async def respond(request: TargetRequest) -> TargetReply:
    if "session" not in request.state:
        request.state["session"] = my_test_agent.new_session(request.conversation_id)
    session = request.state["session"]
    answer = await session.send(request.message)
    return TargetReply(
        text=answer.text,
        input_tokens=answer.usage.input_tokens,
        output_tokens=answer.usage.output_tokens,
        tool_calls=[call.name for call in answer.tool_calls],
    )


app.use(
    simulations(
        SimulationTarget(
            id="support-staging",
            title="Support agent (staging)",
            description="Staging build with sandboxed tools",
            respond=respond,
        ),
        simulated_user=ScriptedSimulatedUser(),
    )
)
```

The entry point is **inert** (ADR 0104): installing the package turns nothing on, and nothing is
discovered or wrapped automatically. Only the targets a main file registers can be run — register test or
staging targets, not production adapters. `app.disable("simulations")` (or
`RAGBITS_DISABLE_EXTENSIONS=simulations`) removes the routes and the lifespan.

## Registration API

`simulations(*targets, store=None, simulated_user=None, checker=expected_substring, max_concurrent=2,
max_queued=8, callback_timeout=60.0, run_timeout=600.0, shutdown_grace=5.0, clock=None) -> Extension`

Validated at build: at least one target, unique ids matching `[a-z0-9][a-z0-9_-]{0,63}`, every
target has a simulated user (its own or the extension-wide one), `1 <= max_concurrent <= 8`. While
the app runs, the `SimulationService` is the extension's state (`ExtensionState("simulations")` from
`rb2.ext.http` in a route, `ctx.state_of("simulations")` in another lifespan).
`app.state.simulations` still points at it for one release and is deprecated.

`SimulationTarget(id, title, respond, description="", simulated_user=None, readiness=None)` — one
runnable target. `simulated_user` overrides the extension-wide one for this target. `readiness` is an
optional synchronous probe, `() -> str | None`: `None` when the target can run now, else the
operator-facing reason it cannot (`"SUPPORT_STAGING_URL is not set"` — never a secret). It is asked
when the console describes the targets and again before a run is accepted; a run against an
unavailable target is refused `409` with that reason, and a probe that raises reads as unavailable.

### Callbacks

| Callback | Signature | Receives |
| --- | --- | --- |
| target `respond` | `async (TargetRequest) -> TargetReply \| str` | `run_id`, `conversation_id` (fresh per run), `turn_index`, `message`, `history: tuple[Exchange, ...]`, `state: dict` (per run) |
| `simulated_user` | `async (UserRequest) -> str` | `run_id`, `persona`, `goal`, `task_index`, `task_count`, `turn_index`, `task_turn` (0 = opening message of the task), `history`, `state: dict` (per run, separate from the target's) |
| `checker` | `(SimulationTask, reply_text: str) -> bool` | the task (with `expected`) and the bounded reply text |

`TargetReply(text, input_tokens=None, output_tokens=None, tool_calls=())` — `tool_calls` is a
sequence of tool names. `Exchange(user, assistant)` is one completed turn.

**Expected text isolation.** Neither `UserRequest` nor `TargetRequest` has a scenario, an `expected`
field or anything derived from one — only the checker sees a task's expected text. The target does
not see the persona or the goal either: it gets a conversation.

**Isolation between runs.** Each run gets a new `conversation_id` and fresh `state` dicts; keep any
SDK session or thread in `request.state`. The callbacks themselves are shared, so they must be safe to
call concurrently.

### Simulated users

- `ScriptedSimulatedUser(follow_up="That did not answer it yet. Again: {goal}")` — no model: sends
  the goal, then the follow-up. Deterministic and offline.
- `PydanticSimulatedUser(agent, instructions=DEFAULT_INSTRUCTIONS, max_history_turns=10,
  max_message_chars=2000)` — LLM-backed over an injected `pydantic_ai.Agent`. The helper never
  imports `pydantic_ai` (install `rb2-simulations[pydantic-ai]` or bring your own); it calls
  `await agent.run(prompt)` and uses the text `output`, stripped. Each call builds a fresh prompt from
  the persona, the current goal and the recent transcript (`build_user_prompt`), with no message
  history, so one agent can serve concurrent runs. `user.prompt(request)` shows the exact prompt.

### The check

`expected_substring` — the check this version ships, and the default: the task passes when the
reply contains `expected`, compared with `str.casefold()` after collapsing whitespace on both sides.
It is **deterministic and literal, not a model judge**: the same transcript always gets the same
verdict, and a paraphrase does not pass. `expected` is required and never blank, so a task can never
pass by default. A custom `checker` must be synchronous, fast and return a `bool`; anything else ends
the run `error`.

## Runs

Status: `queued` → `running` → `passed` | `failed` (turn budget spent) | `cancelled` | `error`.
Every run also carries its **outcome** (`ragbits.insights.v1`): `in_progress` (queued or running),
`passed`, `turn_limit` (stored `failed` — the turn budget ran out before every task passed, which is
not an error), `cancelled` or `error`; and its **scenario version**, `sha256:` plus the first 12 hex
digits of the SHA-256 of the scenario snapshot's canonical JSON.

- **Reruns.** `POST /runs` with `rerun_of: <run id>` repeats a recorded run: the body must carry that
  run's target, scenario and turn budget unchanged (`409` otherwise — a changed scenario is a new run,
  not a rerun; `404` for an unknown run). The new run records `rerun_of` and has the same scenario
  version. `SimulationService.rerun(run_id)` does the same from Python.
- **Concurrency and backpressure.** At most `max_concurrent` runs play; up to `max_queued` more wait
  `queued`. A submit beyond that gets `429`.
- **Timeouts.** Every callback call runs as a task the service owns and is waited for with a
  deadline — the earlier of `callback_timeout` and the run's `run_timeout` (counted from when it
  starts playing). A timeout ends the run `error` immediately (`"Target timed out"`,
  `"Simulation timed out"`), even if the callback ignores cancellation. Such a **straggler** is
  cancelled and tracked, and **its run keeps its concurrency slot until the straggler actually
  finishes**, so a misbehaving target cannot exceed `max_concurrent`.
- **Cancellation.** `POST /runs/{id}/cancel` ends a queued or running run `cancelled`; a finished run
  is returned unchanged.
- **First terminal wins.** The verdict, a cancel, a timeout and shutdown all end a run through the
  store's conditional `finish`; later writes read the stored result back.
- **Partial transcripts.** Every completed turn is stored as it happens and kept however the run ends.
- **Admission.** Once a submit passed the capacity check, storing and scheduling the run are shielded
  from the request's cancellation — a disconnecting client cannot leave an orphaned `queued` run.
- **Shutdown.** The lifespan stops accepting, ends live runs `error` (`"Simulation interrupted by
  server shutdown"`), cancels their work, waits up to `shutdown_grace`, and closes the store.
- **Errors are scrubbed.** A callback exception is recorded as its party and type only
  (`"Target raised ConnectionError"`); message and traceback go to the server log.

Bounds: 10 tasks, name 120 / persona 4000 / goal 2000 / expected 500 characters, 1–30 turns,
`POST /runs` body 64 000 bytes; recorded messages 8000 characters, 50 tool calls per turn, tool names
128 characters. Rejected request fields are never echoed back.

## Stores

`SimulationStore` is the protocol (`open`, `close`, `add`, `get`, `recent`, `mark_running`,
`append_turn`, `finish`, `recover`); every state change is a conditional write, and the first
terminal write wins. A store may also offer `count()` (readiness uses it; otherwise it reads up to
1 000 recent runs). Every run keeps its `rerun_of`; a version-1 SQLite results file gains the column
on open.

- `DatabaseSimulationStore(db=None, retain=200)` — **the default** (`store=None`): runs live in the
  server's embedded database under the extension's `simulations/runs`, `simulations/turns` and
  `simulations/run_order` tables, bound to the server's database in the lifespan. They replicate
  with the rest of the record and pass through its at-rest codec. Runs carry no tenant, user or
  conversation of the served agents — they are operator diagnostics against operator-registered
  targets — so a tenant erase keeps them (`Erasure.retained`); `retain` bounds them instead. Older
  terminal runs beyond `retain` are pruned. On start, runs a previous process left unfinished are
  ended `error` (`"Simulation interrupted by server restart"`); because that needs one owner, the
  store refuses to open (`StoreOwnershipError`) on a record several instances share (PostgreSQL) —
  pass an explicit store there.
- `MemorySimulationStore(retain=200)` — per process, gone on restart. Tests and examples.
- `SqliteSimulationStore(path, retain=200)` — **deprecated**; kept one release for applications that
  pass it explicitly. Durable, in its **own SQLite file**, outside the server's embedded database, so
  its rows are neither replicated nor erased. Older terminal runs beyond `retain` are pruned.
  - **One owner process.** `open()` takes an exclusive non-blocking `flock` on `<path>.lock` and
    raises `StoreOwnershipError` when another process holds it. Serve the extension from a single
    worker per results file. On start, runs a previous process left unfinished are ended `error`
    (`"Simulation interrupted by server restart"`) — safe only because of that lock.
  - **Fails closed** where `fcntl` is unavailable (Windows): `open()` raises `StoreOwnershipError`.
    Network filesystems that do not enforce `flock` give no protection; use local storage.
  - **Permissions.** The results file, the lock file and a directory the store creates are created
    owner-only (`0600` / `0700`) regardless of umask; SQLite's `-wal`/`-shm` files inherit the file's
    mode. **Pre-existing files and directories keep their permissions — secure them yourself.**
  - **Cancellation-safe lifecycle.** A cancelled `open()` (startup unwinding) never leaves a worker
    thread holding the lock or a connection afterwards; `close()` releases both synchronously.

## Readiness

`GET /api/console/simulations` carries an `insights` block (`ragbits.insights.v1`, contract §4): one
check per target (`target.<id>`, with the probe's reason as `detail` when it cannot run), and

| State | When | Next action |
| --- | --- | --- |
| `unconfigured` | no registered target can run, or the runner is not accepting runs | *See why no target can run* (`admin:simulations:read`) |
| `no_data` | a target can run, no run is stored | *Start a run* (`admin:simulations:run`) |
| `ready` | runs are stored | *Start a run* |

Targets stay application configuration: nothing in the console registers or enables one.

## Analytics

With `rb2-analytics` installed (the `analytics` extra), the extension provides the
`simulations.runs` dataset (`rb2.analytics.datasets` entry point `simulations`, ADR 0270) — one row
per stored run, built from the frozen `ragbits.insights.v1` contract (`rb2.analytics.insights`):
target, scenario name and version, `rerun_of`, status and outcome, tasks passed of total, turns of
the budget, start, finish and duration, mean reply latency, input/output tokens (null when any turn's
usage is unknown — unknown is not zero), tool calls, `complete` and `population="simulation"`. Its
population metrics (`runs`, `passed`, `turn_limit`, `cancelled`, `errors`, `in_progress`) are counted
over every matching run. It reads through the running extension's store, so an explicit store is
read too; while the extension is not running the answer is empty, `complete=false`, with unknown
metrics. A disabled extension contributes no dataset.

**Simulated traffic is not production.** No row carries a tenant, user or conversation id, the
target's per-run `conversation_id` is never stored or published, and nothing feeds the evaluation
store or a production denominator. Sharing judge metrics with simulated transcripts is not part of
this version.

## HTTP contract

Launcher-only (`rb2.serve.launcher.launcher_only`): the token is checked before the body is read.

| Route | Scope | Answer |
| --- | --- | --- |
| `GET /api/console/simulations` | `simulations-read` | `{contract, targets: [{id, title, description, available, detail}], limits: {max_turns, max_concurrent}, insights}` |
| `POST /api/console/simulations/runs` | `simulations-run` | `202` Run · `404` unknown target or rerun run · `409` unavailable target or rerun mismatch · `413` · `422` · `429` · `503` |
| `GET /api/console/simulations/runs?limit=20` | `simulations-read` | Run[] newest first, `1 <= limit <= 100` |
| `GET /api/console/simulations/runs/{id}` | `simulations-read` | Run · `404` |
| `POST /api/console/simulations/runs/{id}/cancel` | `simulations-run` | Run · `404` |

Run: `{id, target_id, scenario, max_turns, status, created_at, finished_at, turns: [{index,
task_index, user, assistant, passed, latency_ms, input_tokens, output_tokens, tool_calls: [{name}]}],
error, outcome, scenario_version, rerun_of}`. The `POST /runs` body is `{target_id, scenario: {name,
persona, tasks: [{goal, expected}]}, max_turns, rerun_of?}`.

Other exports: `SimulationService` (the framework-free core the router wraps), `SimulationError`,
the wire models (`RunRequest`, `Scenario`, `SimulationTask`, `SimulationRun`, `Turn`, `ToolCall`),
`simulations_router`, `SCOPE_READ`, `SCOPE_RUN`, `CONTRACT`, `EXTENSION_ID` and the bound constants.
