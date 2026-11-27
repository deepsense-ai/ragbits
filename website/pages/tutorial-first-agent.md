---
title: Your first agent
eyebrow: Tutorial
lede: Scaffold a project, give the agent a model and a tool, change a value while it runs, brand its chat and add a feature package. About fifteen minutes.
meta:
  - Needs: the <code>ragbits</code> CLI (<code>curl -LsSf &lt;site&gt;/install.sh | sh</code>, which also installs <code>uv</code>) and a model API key (optional)
---

<ol class="steps">
<li class="step">
<h2>Scaffold the project</h2>
<p><code>ragbits init</code> renders a working project from templates compiled into the CLI, installs its packages from the site, and adds the coding-agent skills. Run it without flags for an interactive wizard, or script it:</p>
<pre data-lang="bash"><code>ragbits init --name helpdesk --framework pydantic_ai
cd helpdesk</code></pre>
<p>The framework can be <code>pydantic_ai</code>, <code>openai_agents</code> or <code>claude_agent</code>. You get:</p>
<div class="table"><table>
<thead><tr><th>File</th><th>What it is</th></tr></thead>
<tbody>
<tr><td><code>server.py</code></td><td>A runnable <code>rb2.create_app()</code> server with the web channel added.</td></tr>
<tr><td><code>agent.py</code></td><td>The agent itself, plain SDK code with no serving concerns.</td></tr>
<tr><td><code>config.py</code></td><td>Every value the project reads, in one <code>rb2.AppConfig</code> class, each with its default: the model, the welcome copy, the limits.</td></tr>
<tr><td><code>extensions/</code></td><td>One file per configured extension. <code>server.py</code> loads every module in it.</td></tr>
<tr><td><code>pyproject.toml</code></td><td>Depends on <code>ragbits</code> and your framework's adapter distribution.</td></tr>
<tr><td><code>.env.example</code></td><td>The overrides and secrets for one machine. Defaults are in <code>config.py</code>, not here.</td></tr>
<tr><td><code>CLAUDE.md</code>, <code>AGENTS.md</code>, <code>.claude/skills/</code>, <code>.agents/skills/</code>, <code>.pi/skills/</code></td><td>Guidance and every skill, for Claude Code, Codex and pi. See <a href="skills.html">Agent skills</a>.</td></tr>
</tbody></table></div>
<p>The wizard also offers five extensions to configure: feedback, search, shares, bugreports and onboarding. Scripted, name them with <code>--extensions feedback,search</code>. Each one chosen becomes a dependency and a file in <code>extensions/</code>. The <a href="cli.html">CLI reference</a> lists every flag.</p>
</li>

<li class="step">
<h2>Choose a model</h2>
<p>The model is configuration, not code. Its default is the <code>model</code> field in <code>config.py</code>, and the field names the environment variable that overrides it on one machine. Copy <code>.env.example</code> to <code>.env</code> and add your key:</p>
<pre data-lang="python" data-file="config.py"><code>class Config(rb2.AppConfig):
    model: Annotated[str, rb2.Env("PYDANTIC_AI_MODEL")] = "openai:gpt-4o-mini"
    """The model Pydantic AI runs on."""</code></pre>
<pre data-lang="bash" data-file=".env"><code>OPENAI_API_KEY=sk-...
RAGBITS_AUTH_DISABLED=1   # local development only</code></pre>
<div class="note"><span class="pet" data-pet="head"></span><p>No key yet? Set <code>PYDANTIC_AI_MODEL=test</code>. Pydantic AI's offline test model answers every turn without a network call, which is enough to see the whole loop work.</p></div>
</li>

<li class="step">
<h2>Read the agent function</h2>
<p><code>agent.py</code> is ordinary Pydantic AI. <code>server.py</code> registers a function that runs one turn and yields the SDK's native events:</p>
<pre data-lang="python" data-file="server.py"><code>@app.agent(name="helpdesk")
async def helpdesk(
    user_input: str,
    agui_history: list[Any],
    agent_history: list[ModelMessage],
    user_context: rb2.UserContext,
    settings: dict,
) -> AsyncIterator[AgentStreamEvent | AgentRunResultEvent]:
    async with agent.run_stream_events(user_input, message_history=agent_history) as events:
        async for event in events:
            yield event</code></pre>
<p>Every agent function receives the same five arguments. <code>agent_history</code> is the agent's own memory, restored from the record; you pass it straight back to the SDK. The adapter catches the final <code>AgentRunResultEvent</code> and stores the new memory and the token usage. You never build AG-UI events by hand.</p>
</li>

<li class="step">
<h2>Run it</h2>
<pre data-lang="bash"><code>ragbits up</code></pre>
<p>The launcher names the project after its <code>pyproject.toml</code>, runs <code>uv run server.py</code>, loads <code>.env</code> and prints the chat's address, the operator console's at <code>/admin/</code> and the path of the log file. Open the chat and send a message. The conversation appears in the sidebar; reload the page and it replays exactly.</p>
<p>Prefer no launcher? <code>uv run server.py</code> serves the same app on port 8100 (<code>AGUI_PORT</code>). The AG-UI endpoint is <code>POST /agui</code>. <a href="operate.html">Run a project</a> covers what the launcher does, and running it in the background.</p>
</li>

<li class="step">
<h2>Change a value while it runs</h2>
<p><code>config.py</code> declares each value as an annotated field. Three markers say where a value may come from:</p>
<div class="table"><table>
<thead><tr><th>Marker</th><th>Effect</th></tr></thead>
<tbody>
<tr><td><code>rb2.Env("NAME")</code></td><td>The field reads that environment variable when it is set. A field without it reads nothing from the environment.</td></tr>
<tr><td><code>rb2.Editable()</code></td><td>An operator can change the field from the console while the project runs.</td></tr>
<tr><td><code>rb2.Secret()</code></td><td>The console shows only whether the value is set. A secret cannot also be editable.</td></tr>
</tbody></table></div>
<p>A field's value is the first of: the console's value, its environment variable, its default. The template marks <code>house_style</code> editable and reads it on every turn:</p>
<pre data-lang="python" data-file="config.py"><code>    house_style: Annotated[str, rb2.Editable()] = ""
    """Added to the agent's instructions: tone, language, what to avoid."""</code></pre>
<pre data-lang="python" data-file="agent.py"><code>@agent.instructions
def house_style() -> str:
    return config.house_style</code></pre>
<p>Open <b>App config</b> in the console, set the house style to "Answer in one sentence." and send another message. The next answer follows it, with no restart. A value handed to something built once at boot, such as the welcome copy, keeps what it was given until a restart, so the template does not mark those editable. <a href="app-hooks.html">App hooks</a> has the full rules.</p>
</li>

<li class="step">
<h2>Give the agent a tool</h2>
<p>Tools are the SDK's business. Add one in <code>agent.py</code> exactly as Pydantic AI documents it:</p>
<pre data-lang="python" data-file="agent.py"><code>from datetime import date


@agent.tool_plain
def order_status(order_id: str) -> str:
    """Look up an order by its id (like A-1042) and return its delivery status."""
    orders = {"A-1042": f"shipped, arriving {date.today().isoformat()}"}
    return orders.get(order_id, "no such order")</code></pre>
<p>Restart with <code>ragbits up</code> and ask "Where is order A-1042?". The chat shows the tool call as a card, because the adapter translated the SDK's tool events into AG-UI tool-call events.</p>
</li>

<li class="step">
<h2>Brand the chat</h2>
<p>The UI is the web channel's, and the template already adds it. The welcome copy and the starter chips are fields in <code>config.py</code>; edit them there:</p>
<pre data-lang="python" data-file="config.py"><code>    welcome_title: str = "How can we help?"
    welcome_message: str = "Ask about orders, accounts and products."
    conversation_starters: list[str] = ["Where is order A-1042?", "How do I reset my password?"]</code></pre>
<p>The title, logo and themes are setters on the channel. Extend the <code>app.add_channel(...)</code> call in <code>server.py</code>; each setter returns the channel so they chain:</p>
<pre data-lang="python" data-file="server.py"><code>from pathlib import Path

HERE = Path(__file__).resolve().parent
app.mount_static("/brand", HERE / "brand")   # serves brand/logo.svg

app.add_channel(
    WebChannel().
    set_frontend(config.frontend_dist).
    set_title("Acme Helpdesk").
    set_logo("brand/logo.svg").
    set_themes(["deepsense-dark", "deepsense", "deepsense-system"], default="deepsense-dark").
    set_welcome(title=config.welcome_title, message=config.welcome_message).
    set_conversation_starters(config.conversation_starters)
)</code></pre>
<p>Nothing in the frontend changes: the shared chat app reads all of this from <code>GET /api/config</code>.</p>
</li>

<li class="step">
<h2>Add a feature package</h2>
<p>Features are separate distributions. Installing a zero-config one turns it on:</p>
<pre data-lang="bash"><code>uv add rb2-feedback</code></pre>
<p>Restart, and every assistant message has thumbs up and down. To send ratings somewhere, give the extension a file in <code>extensions/</code> that binds its configuration to <code>extension</code>:</p>
<pre data-lang="python" data-file="extensions/feedback.py"><code>from rb2.feedback import feedback


async def log_rating(request, principal) -> None:
    print("feedback from", principal, request)


extension = feedback(sinks=[log_rating])</code></pre>
<p><code>server.py</code> already loads the package with <code>app.configure(rb2.load_extensions(extensions))</code>. An installed extension with no file is on with its defaults, and <code>extension = rb2.disabled("feedback")</code> turns one off.</p>
<p><a href="extensions.html">Extensions</a> lists every package, and each one has a page with a use case and its setup.</p>
</li>
</ol>

## What you built

- An agent written in plain Pydantic AI, served over AG-UI with its memory stored per conversation.
- A branded chat that replays every conversation from the record.
- One class holding every value the project reads, with the editable ones changed from the console.
- A feature installed as a package and configured in its own file under `extensions/`.

<div class="next">
  <a href="docs.html"><small>Previous</small>Overview</a>
  <a class="fwd" href="agents.html"><small>Next</small>Setting up an agent →</a>
</div>
