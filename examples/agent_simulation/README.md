# Agent simulation lab

A dedicated test project for the console's **Simulations** page. It registers an offline
return-policy fixture by default. Setting `SIMULATION_MODEL` also registers a real LLM
test agent and an LLM simulated user. Neither target has tools or access to customer data.

From the library root, install the workspace and build the updated launcher/console:

```sh
uv sync --dev --frozen
npm --prefix launcher/console ci
npm --prefix launcher/console run build
cargo build -p ragbits
```

Use a separate launcher deployment for this example. Do not add it to an existing
production deployment. In a fresh local deployment with a free port, register the
library root so the child's `uv run` uses this workspace:

```sh
export RAGBITS_HOME="$PWD/.ragbits-simulation-lab"
./target/debug/ragbits add --name simulation-lab --set path=. \
  --set framework=pydantic_ai \
  --set command='["uv","run","--frozen","examples/agent_simulation/server.py"]'
./target/debug/ragbits up
```

Open the console at the configured launcher port (default
`http://localhost:8000/ragbits/admin/`) and select **Simulations**. Choose **Return policy ·
offline fixture**, then enter the persona and two tasks from [scenario.json](scenario.json).
Use a turn limit of at least two. The offline fixture completes this scenario in two
turns with no provider calls. This checks the execution plumbing; it is not an LLM
quality evaluation.

The launcher’s administrator role includes the new read/run permissions when seeded
or upgraded untouched. Custom or previously edited roles need explicit
`simulations.read` and `simulations.run` grants for this project.

## LLM mode

Before starting this dedicated deployment, set `SIMULATION_MODEL` to a model identifier
supported by the installed Pydantic AI version and configure that provider’s credential
in the server environment. The model and credential are not console form fields.

The additional **Return policy · LLM test agent** target uses that model for both sides
of the conversation. Running it incurs provider charges. Its system instructions
contain a fixed return policy; its conversational state is separate for every run.
The simulated user receives persona, goal, and transcript, but never the expected
answer text. No live LLM calls are needed to test the default example.

## Results and limits

`SIMULATION_DB` selects the SQLite results file (default `.ragbits/simulations.sqlite3`,
relative to the child process directory). Keep it outside source control. Protect the
file and backups: transcripts are not application-encrypted. The example admits two
active runs and two queued runs, with a 30-second callback timeout and a 120-second
run timeout. Use one server worker and one project instance; this is not a distributed
worker queue.

Cancelling stops future simulation work and preserves completed exchanges. It cannot
undo effects of a custom callback. A real test target must use test credentials and
sandboxed or side-effect-free tools.

See [Agent simulations](../../docs/features/simulations/agent-simulations.md) for the
console API, authorization, and v1 limitations, and the
[extension README](../../extensions/rb2-simulations/README.md) for callback registration.
