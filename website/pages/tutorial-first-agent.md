---
title: Your first agent
eyebrow: Tutorial
lede: Scaffold a project, give the agent a model and a tool, change a value while it runs, brand its chat and add a feature package. About fifteen minutes.
meta:
  - Needs: the <code>ragbits</code> CLI (<code>curl -fsSL &lt;site&gt;/init | bash -s -- --install-only</code>, which also installs <code>uv</code>) on Linux or macOS (x86_64 or arm64), or inside WSL on Windows. The offline test needs no API key.
---

<ol class="steps">
<li class="step">
<h2>Scaffold the project</h2>
<p><code>ragbits init</code> renders a working project from templates compiled into the CLI, installs its packages from the site, and adds the coding-agent skills. Follow any PATH instructions the installer prints. Run <code>ragbits init</code> without flags for a wizard. This tutorial uses Pydantic AI and a fresh directory.</p>
<pre data-lang="bash"><code>ragbits init --name helpdesk --framework pydantic_ai
cd helpdesk</code></pre>
<p>The launcher checks for file conflicts before writing templates. It preserves an existing <code>.env</code>. The project keeps the name <code>helpdesk</code> under <code>[tool.ragbits]</code> and uses <code>ragbits-project-helpdesk</code> as its Python distribution name to avoid collisions with dependencies.</p>
<p>The other framework choices are <code>openai_agents</code> and <code>claude_agent</code>. Claude keeps its prompt in <code>server.py</code> and has no separate <code>agent.py</code>. The command above creates these files.</p>
<div class="table"><table>
<thead><tr><th>File</th><th>What it is</th></tr></thead>
<tbody>
<tr><td><code>server.py</code></td><td>A runnable <code>rb2.create_app()</code> server with the web channel added.</td></tr>
<tr><td><code>agent.py</code></td><td>The agent itself, plain SDK code with no serving concerns.</td></tr>
<tr><td><code>config.py</code></td><td>Every value the project reads, in one <code>rb2.AppConfig</code> class, each with its default: the model, the welcome copy, the limits.</td></tr>
<tr><td><code>extensions/</code></td><td>One file per configured extension. <code>server.py</code> loads every module in it.</td></tr>
<tr><td><code>pyproject.toml</code></td><td>Depends on <code>rb2</code> and <code>rb2-adapters-pydantic</code>.</td></tr>
<tr><td><code>.env</code>, <code>.env.example</code></td><td>Keep machine-specific overrides and secrets in <code>.env</code>. The example is a template you can share.</td></tr>
<tr><td><code>CLAUDE.md</code>, <code>AGENTS.md</code>, <code>.claude/skills/</code>, <code>.agents/skills/</code>, <code>.pi/skills/</code></td><td>Guidance and every skill, for Claude Code, Codex and pi. See <a href="skills.html">Agent skills</a>.</td></tr>
</tbody></table></div>
<p>The wizard also offers five extensions to configure: feedback, search, shares, bugreports and onboarding. Scripted, name them with <code>--extensions feedback,search</code>. Each one chosen becomes a dependency and a file in <code>extensions/</code>. The <a href="cli.html">CLI reference</a> lists every flag.</p>
</li>

<li class="step">
<h2>Choose a model</h2>
<p><code>ragbits init</code> creates <code>.env</code> from <code>.env.example</code> and preserves an existing <code>.env</code>. Edit the generated <code>.env</code> directly. Choose one option before starting the server.</p>
<p><b>Try the chat without a key.</b> Append this line to <code>.env</code> from the project directory.</p>
<pre data-lang="bash"><code>echo PYDANTIC_AI_MODEL=test &gt;&gt; .env</code></pre>
<p>The test model returns synthetic replies without calling a provider. You can check streaming and conversation history. To try the instructions and order lookup below with natural language, switch to a provider model.</p>
<p><b>Use OpenAI.</b> Leave <code>PYDANTIC_AI_MODEL</code> commented out or remove the test override. Set <code>OPENAI_API_KEY</code> in <code>.env</code> to your own key and restart if already running. The default comes from this field in <code>Config</code>.</p>
<pre data-lang="python" data-file="config.py"><code>    model: Annotated[str, rb2.Env("PYDANTIC_AI_MODEL")] = "openai:gpt-4o-mini"</code></pre>
<p>The server can start without a key because Pydantic AI checks credentials on the first turn. Keep secrets out of version control. The generated <code>RAGBITS_AUTH_DISABLED=1</code> gives local requests a shared development identity. Remove it before exposing the app to others.</p>
</li>

<li class="step">
<h2>Read the agent function</h2>
<p><code>agent.py</code> is ordinary Pydantic AI. <code>server.py</code> imports <code>build_input</code> from <code>rb2.adapters.pydantic</code> to combine new text and files. The registered function runs one turn and yields the SDK’s native events.</p>
<pre data-lang="python" data-file="server.py"><code>@app.agent(name="helpdesk")
async def handle_turn(
    user_input: str,
    agui_history: list[Any],
    agent_history: list[ModelMessage],
    user_context: rb2.UserContext,
    settings: dict,
) -> AsyncIterator[AgentStreamEvent | AgentRunResultEvent]:
    async with agent.run_stream_events(build_input(user_input, user_context), message_history=agent_history) as events:
        async for event in events:
            yield event</code></pre>
<p>Every agent function receives the same five arguments. <code>agent_history</code> is the agent's own memory, restored from the record; you pass it straight back to the SDK. The adapter catches the final <code>AgentRunResultEvent</code> and stores the new memory and the token usage. You never build AG-UI events by hand.</p>
</li>

<li class="step">
<h2>Run it</h2>
<pre data-lang="bash"><code>ragbits up</code></pre>
<p>The launcher loads <code>.env</code>, runs <code>uv run server.py</code> and prints the chat URL, the console URL at <code>/admin/</code> and the log path.</p>
<p>On first start, follow the one-time <b>Create the application owner</b> link in the terminal within 30 minutes. Create your account and use it to sign in to the console. Open the chat at <code>http://localhost:8000/</code> and send a message. The conversation appears in the sidebar; reload the page and it replays exactly.</p>
<p>Prefer no launcher? <code>uv run server.py</code> starts the Python server on port 8100 (<code>AGUI_PORT</code>) without the console. For the chat, set <code>RAGBITS_FRONTEND_DIST</code> to the built UI directory. Otherwise the server runs headless. The AG-UI endpoint is <code>POST /agui</code>. <a href="operate.html">Run a project</a> covers what the launcher does, and running it in the background.</p>
</li>

<li class="step">
<h2>Change a value while it runs</h2>
<p>The scaffold defines four <code>rb2.ConfigGroup</code> subclasses before <code>Config</code>. Each appears on <code>Config</code> as an annotation without a default, such as <code>limits: Limits</code>. Read their fields through <code>config.welcome.title</code>, <code>config.limits.turns_per_hour</code>, <code>config.server.frontend_dist</code> and <code>config.secrets.openai_api_key</code>. The console lists each group separately.</p>
<p><code>model</code> and <code>house_style</code> stay at the top level. Three markers say where a value may come from:</p>
<div class="table"><table>
<thead><tr><th>Marker</th><th>Effect</th></tr></thead>
<tbody>
<tr><td><code>rb2.Env("NAME")</code></td><td>The field reads that environment variable when it is set. A field without it reads nothing from the environment.</td></tr>
<tr><td><code>rb2.Editable()</code></td><td>An operator can change the field from the console while the project runs.</td></tr>
<tr><td><code>rb2.Secret()</code></td><td>The console shows only whether the value is set. A secret cannot also be editable.</td></tr>
</tbody></table></div>
<p>A field's value is the first of: the console's value, its environment variable, its default. The template marks <code>house_style</code> editable and reads it on every turn:</p>
<pre data-lang="python" data-file="config.py"><code>    house_style: Annotated[str, rb2.Editable()] = ""</code></pre>
<pre data-lang="python" data-file="agent.py"><code>@agent.instructions
def house_style() -> str:
    return config.house_style</code></pre>
<p>Open <b>App config</b> in the console, set the house style to "Answer in one sentence." and send another message. The next turn receives the instruction without a restart. The offline test model does not interpret it. A value handed to something built once at boot, such as the welcome copy, keeps what it was given until a restart, so the template does not mark those editable. <a href="app-hooks.html">App hooks</a> has the full rules.</p>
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
<p>Stop the foreground launcher with Ctrl+C, restart with <code>ragbits up</code> and ask "Where is order A-1042?". When the model calls the tool, the chat shows a card with the call. The offline test model generates its own arguments, so use the OpenAI option to look up this specific order.</p>
</li>

<li class="step">
<h2>Brand the chat</h2>
<p>The UI is the web channel's, and the template already adds it. Replace the <code>Welcome</code> class in <code>config.py</code> with this version.</p>
<pre data-lang="python" data-file="config.py"><code>class Welcome(rb2.ConfigGroup):
    title: str = "How can we help?"
    message: str = "Ask about orders, accounts and products."
    conversation_starters: list[str] = ["Where is order A-1042?", "How do I reset my password?"]</code></pre>
<p>The title, logo and themes are setters on the channel. Save your logo as <code>brand/logo.svg</code> in the project. Replace the existing <code>app.add_channel(...)</code> block in <code>server.py</code> with the following code and restart.</p>
<pre data-lang="python" data-file="server.py"><code>from pathlib import Path

HERE = Path(__file__).resolve().parent
app.mount_static("/brand", HERE / "brand")   # serves brand/logo.svg

app.add_channel(
    WebChannel()
    .set_frontend(config.server.frontend_dist)
    .set_title("Acme Helpdesk")
    .set_logo("brand/logo.svg")
    .set_themes(["deepsense-dark", "deepsense", "deepsense-system"], default="deepsense-dark")
    .set_welcome(title=config.welcome.title, message=config.welcome.message)
    .set_conversation_starters(config.welcome.conversation_starters)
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
  <a class="fwd" href="migration.html"><small>Next</small>Move from v1 to v2 →</a>
</div>
