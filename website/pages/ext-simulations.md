---
title: simulations
head_title: simulations · ragbits v2 extensions
eyebrow: Extension
lede: Rehearsals for an agent: a simulated user works through the tasks of a scenario against a test target you register, and a literal check marks each task passed or not.
meta:
  - Package <code>rb2-simulations</code>
  - Shows up in the console
---

## Use case {#use-case}

**Rehearse refunds before customers do.** Acme is about to change its refund prompt. Before the change ships, the team wants scripted customers to go through the scenarios that matter and to see every task pass.
{: .uc }

Acme Helpdesk is the support agent every extension page uses as its example. With simulations on, an operator (the person who runs the app from the admin console) writes a scenario there: a persona, and an ordered list of tasks, each with a goal and the text the reply must contain. A simulated user plays it against a target, and the run is kept with its transcript and a verdict per turn.

## Set it up {#set-it-up}

```bash
uv add rb2-simulations
```

Installing the package turns nothing on. Simulations stay off until the app lists `simulations(...)` with at least one target, because a run sends generated traffic to an agent and you decide which agent that is.

A target is the agent under test: an async function that receives the next message and the conversation so far, and returns the reply. Register a test or staging build, never the production agent. Acme's target is a deterministic fixture, so the example makes no model calls:

```python title="server.py"
from rb2.simulations import ScriptedSimulatedUser, SimulationTarget, TargetReply, TargetRequest, simulations


async def refund_fixture(request: TargetRequest) -> TargetReply:
    message = request.message.casefold()
    if "receipt" in message or "proof" in message:
        answer = "Please provide your receipt as proof of purchase."
    elif "return" in message or "refund" in message:
        answer = "You can return your purchase within 30 days."
    else:
        answer = "I can explain the return window and the proof of purchase we need."
    return TargetReply(text=answer, input_tokens=0, output_tokens=0)
```

List the extension with the target and a simulated user. `ScriptedSimulatedUser` needs no model: it sends the task's goal, then a fixed follow-up until the task passes or the turns run out.

```python title="server.py"
app.configure(
    [
        simulations(
            SimulationTarget(
                id="refund-fixture",
                title="Refund policy · offline fixture",
                description="Scripted customers against a deterministic refund agent. No model calls.",
                respond=refund_fixture,
                simulated_user=ScriptedSimulatedUser(),
            )
        )
    ]
)
```

To rehearse a real agent, call it from `respond` and keep its session in `request.state`, a dict that is new for every run. To have a model play the customer, pass `PydanticSimulatedUser` a Pydantic AI agent with text output. It writes each message from the persona, the goal and the recent transcript:

```python title="server.py"
from rb2.simulations import PydanticSimulatedUser

simulations(
    SimulationTarget(id="support-staging", title="Support agent (staging)", respond=respond),
    simulated_user=PydanticSimulatedUser(customer_agent),  # used by every target without its own
)
```

## What people see {#what-people-see}

<figure class="shot"><a href="assets/tour/simulations-run.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/simulations-run.webp" width="1600" height="950" loading="lazy" alt="The console's Simulations page: the scenario Late kettle refund with its test target, persona and two tasks, each with a goal and an expected text; the run list shows it as Passed, 2 of 2 tasks in 2 turns."></a><figcaption>Console → <i>Simulations</i>: a persona, ordered tasks with the text each reply must contain, and the finished run.</figcaption></figure>

- **In the console, the new-run form:** the operator picks a test target, names the scenario, writes the persona and the tasks, and sets the turn budget (1 to 30, across all tasks). Scenarios are drafted on the page; a run keeps the scenario it was started with.
- **In the console, the run history:** the latest twenty runs with their status. Opening one shows the tasks passed, the turns, the target's latency, tokens and tool calls, and the transcript. A run that is still queued or running can be cancelled.

Nothing appears in the chat. End users never meet a simulation.

## Options {#options}

| Option | Default | What it does |
| --- | --- | --- |
| `*targets` | required | One or more `SimulationTarget`. Only these can be run; nothing is discovered. |
| `simulated_user` | `None` | The simulated user for every target that does not bring its own. A target left without one fails the app at startup. |
| `checker` | `expected_substring` | Decides whether a reply completes a task. The default passes when the reply contains the expected text, ignoring case and runs of whitespace. Your own is a synchronous `(task, reply_text) -> bool`. |
| `store` | `None` | Where runs are kept. `None` is the app's own database, keeping the latest 200 finished runs; `DatabaseSimulationStore(retain=...)` changes that number. `MemorySimulationStore()` is for tests. |
| `max_concurrent` | 2 | Runs that play at the same time, from 1 to 8. |
| `max_queued` | 8 | Runs that may wait for a slot. A start beyond that is refused with `429`. |
| `callback_timeout` | 60.0 | Seconds one call to the target or the simulated user may take. |
| `run_timeout` | 600.0 | Seconds a whole run may take, counted from when it starts playing. |
| `shutdown_grace` | 5.0 | Seconds the server waits for running work when it stops. |

A `clock` argument replaces the time source in tests. Each target is a `SimulationTarget`:

| Field | Default | What it is |
| --- | --- | --- |
| `id` | required | The stable key: lower-case letters, digits, `-` and `_`, at most 64 characters, unique in the app. |
| `title` | required | The name in the console's target list. |
| `respond` | required | <code>async (TargetRequest) -&gt; TargetReply &#124; str</code>. A `TargetReply` can also report `input_tokens`, `output_tokens` and the names of the `tool_calls` made. |
| `description` | `""` | A line shown under the target in the console. |
| `simulated_user` | `None` | A simulated user for this target only. |

A scenario holds at most 10 tasks, and an expected text at most 500 characters. `ScriptedSimulatedUser(follow_up=...)` takes the follow-up sentence, with `{goal}` as a placeholder; `PydanticSimulatedUser` takes `instructions`, `max_history_turns` (10) and `max_message_chars` (2,000).

## How it works {#how-it-works}

- **The run.** For the current task the simulated user writes a message, the target answers, and the check reads the reply. A pass moves on to the next task. The run ends `passed` when every task passed, `failed` when the turn budget ran out first, `cancelled` when an operator stopped it, and `error` when a callback raised, timed out or returned something invalid.
- **Who sees what.** The simulated user gets the persona, the current goal and the transcript. The target gets only the conversation, with a new `conversation_id` and its own `state` dict per run. Neither ever receives a task's expected text, so a run cannot pass because the answer was dictated.
- **The check is literal.** It is not a model judge: the same transcript always gets the same verdict, and a paraphrase of the expected text does not pass.
- **Storage.** Runs and their turns go to the extension's own tables in the app's database. Each turn is written as it happens, with the target's latency, token counts and tool-call names, so a cancelled or failed run keeps its partial transcript. The first final status written wins.
- **Erasure.** A run carries no tenant, person or conversation of the agents you serve, so erasing a conversation or a tenant leaves runs in place. The `retain` count is what bounds them.
- **Restart.** Runs that a previous process left unfinished are ended `error` on start. That needs one owner, so the default store refuses to open on a database several instances share (PostgreSQL); pass a store of your own there.
- **Errors.** A run's error names the party and the exception type only, such as `Target raised ConnectionError`. The message and traceback go to the server log.
- **Routes.** Five routes under `/api/console/simulations` describe the targets, start a run, list runs, read one and cancel one. They answer only tokens minted by the launcher, the process that serves the console. Viewing needs the console permission `admin:simulations:read`; starting and cancelling need `admin:simulations:run`.
- **Off means off.** Without a `simulations(...)` entry there are no routes, and the console page says simulations are not enabled on the project. `disabled("simulations")` in the list, or `RAGBITS_DISABLE_EXTENSIONS=simulations` at deploy, removes a configured one.

## Related {#related}

- [evaluations](ext-evaluations.html): score conversations that really happened, rather than generated ones.
- [annotations](ext-annotations.html): label every turn, to find the cases worth turning into scenarios.
- [workflows](ext-workflows.html): other operations an operator runs from the console.
- [Evaluation](evaluation.html#rehearse-with-simulated-users): the guide that puts annotations, evaluations and simulations together, with a target that wraps a staging agent.
- [Configure in one place](extensions.html#configure-in-one-place): feature flags and what an operator can switch.
- Source: [`extensions/rb2-simulations`](https://github.com/deepsense-ai/ragbits/tree/main/extensions/rb2-simulations), used in [`examples/extension_tour`](https://github.com/deepsense-ai/ragbits/tree/main/examples/extension_tour) and [`examples/agent_simulation`](https://github.com/deepsense-ai/ragbits/tree/main/examples/agent_simulation).

<div class="next" data-ext-next></div>
