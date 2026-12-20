---
title: Extensions
eyebrow: Extensions
lede: ragbits discovers installed extensions at startup. Use <code>app.use(...)</code> to customize one default, or <code>app.configure([...])</code> to apply a batch, disable features or let operators switch them at runtime.
---

## Install an extension {#install}

For a project created with `ragbits init`, run these commands from the project directory while the launcher is running. Sign in with `ragbits login --local` first if you have no console session.

```bash
uv add rb2-feedback
ragbits stop && ragbits start
```

Reload the chat and send a message. The [feedback](ext-feedback.html) extension adds thumbs below the reply. A compatible stock chat loads the UI from the Python wheel. You do not need Node, an npm install or a launcher rebuild. Review the extension’s configuration before starting it. Some features need credentials or an explicit factory call.

A wheel can also supply a separate [launcher panel](extension-reference.html#console). Open **Configuration → Plugins** in the console to see which extensions the project reports. Only extensions that supply panel HTML have an expandable panel. A chat control alone does not create one.

For an existing deployment, check [host compatibility](operate.html#extension-upgrades). For a React product that embeds the widget, [register the plugin in the host](embed.html#extension-plugins).

## The catalog {#catalog}

Each extension has a page of its own with the same sections: a use case, how to set it up, what people see, its options and how it works.

<div class="catalog">
<h3>Who is asking</h3>
<p>Sign-in and what a person may reach.</p>
<div class="cards">
  <a class="card" id="auth" href="ext-auth.html"><span class="id">auth</span><p>Sign-in, sessions and the identity chain, with GitHub, Google and Slack sign-in providers as separate packages.</p><span class="cfg">rb2-auth · auth(providers=[...], on_login=...)</span><span class="more">Use case and setup →</span></a>
  <a class="card" id="permissions" href="ext-permissions.html"><span class="id">permissions</span><p>Scopes, roles and grants. Resolves <code>user_context.scopes</code> for every turn.</p><span class="cfg">rb2-permissions · permissions(scopes=..., roles=...)</span><span class="more">Use case and setup →</span></a>
</div>
<h3>In the conversation</h3>
<p>What the agent can do in a turn.</p>
<div class="cards">
  <a class="card" id="connections" href="ext-connections.html"><span class="id">connections</span><p>Tools backed by project keys or OAuth grants, with built-in Google and GitHub providers.</p><span class="cfg">rb2-connections · connections() + .add(...)</span><span class="more">Use case and setup →</span></a>
  <a class="card" id="skills" href="ext-skills.html"><span class="id">skills</span><p>Personal, company and shipped procedures. The model sees a short menu and opens instructions on demand.</p><span class="cfg">rb2-skills · skills(directory)</span><span class="more">Use case and setup →</span></a>
  <a class="card" id="memory" href="ext-memory.html"><span class="id">memory</span><p>Encrypted long-term memory per user, with consent modes. Refuses to run without a cipher.</p><span class="cfg">rb2-memory · memory(cipher=FernetMemoryCipher(key))</span><span class="more">Use case and setup →</span></a>
  <a class="card" id="vector_store" href="ext-vector-store.html"><span class="id">vector_store</span><p>Vector indexes with a replaceable backend and optional embedding strategy.</p><span class="cfg">rb2-vector-store · vector_store(store=..., embedding_strategy=...)</span><span class="more">Use case and setup →</span></a>
  <a class="card" id="files" href="ext-files.html"><span class="id">files</span><p>Files an agent generates, stored and offered for download from the conversation.</p><span class="cfg">rb2-files</span><span class="more">Use case and setup →</span></a>
  <a class="card" id="breakdown" href="ext-breakdown.html"><span class="id">breakdown</span><p>A larger piece of work broken into sections on a canvas beside the chat, each with a deep-dive conversation of its own.</p><span class="cfg">rb2-breakdown · breakdown(free=..., templates=[...])</span><span class="more">Use case and setup →</span></a>
</div>
<h3>Around the chat</h3>
<p>The person's own workspace.</p>
<div class="cards">
  <a class="card" id="settings" href="ext-settings.html"><span class="id">settings</span><p>A per-user settings form whose values reach the agent as <code>settings</code>.</p><span class="cfg">rb2-settings · settings(form=schema)</span><span class="more">Use case and setup →</span></a>
  <a class="card" id="onboarding" href="ext-onboarding.html"><span class="id">onboarding</span><p>A first-run tour and release notes.</p><span class="cfg">rb2-onboarding · onboarding(tour=True, release_notes=path)</span><span class="more">Use case and setup →</span></a>
  <a class="card" id="pets" href="ext-pets.html"><span class="id">pets</span><p>The pixel rabbit you see on this site, and friends, earned by using the chat.</p><span class="cfg">rb2-pets</span><span class="more">Use case and setup →</span></a>
  <a class="card" id="search" href="ext-search.html"><span class="id">search</span><p>Search across the conversations a person can open: their own and those shared with them.</p><span class="cfg">rb2-search · search(conversation_limit=..., result_limit=...)</span><span class="more">Use case and setup →</span></a>
  <a class="card" id="shares" href="ext-shares.html"><span class="id">shares</span><p>Share a conversation with named people or with the whole organisation. Contributes the access policy.</p><span class="cfg">rb2-shares</span><span class="more">Use case and setup →</span></a>
  <a class="card" id="voice" href="ext-voice.html"><span class="id">voice</span><p>Speech in and out through a provider: Voxtral (<code>rb2-voice-mistral</code>), ElevenLabs (<code>rb2-voice-elevenlabs</code>) or your own.</p><span class="cfg">rb2-voice · voice(provider=mistral())</span><span class="more">Use case and setup →</span></a>
</div>
<h3>Hearing back</h3>
<p>What users tell the team.</p>
<div class="cards">
  <a class="card" id="feedback" href="ext-feedback.html"><span class="id">feedback</span><p>Thumbs and reasons on messages, delivered to sinks you provide. Replay carries them.</p><span class="cfg">rb2-feedback · feedback(sinks=[...], config=...)</span><span class="more">Use case and setup →</span></a>
  <a class="card" id="bugreports" href="ext-bugreports.html"><span class="id">bugreports</span><p>User-filed bug reports with consented transcript excerpts and a flood guard.</p><span class="cfg">rb2-bugreports</span><span class="more">Use case and setup →</span></a>
</div>
<h3>Quality and operations</h3>
<p>The operator's console.</p>
<div class="cards">
  <a class="card" id="annotations" href="ext-annotations.html"><span class="id">annotations</span><p>Closed-label classification of each conversation as its turns are written. The labels survive a retention purge of the text.</p><span class="cfg">rb2-annotations · annotations(topic=Annotator(...))</span><span class="more">Use case and setup →</span></a>
  <a class="card" id="analytics" href="ext-analytics.html"><span class="id">analytics</span><p>The cross-conversation read model behind the console's analytics: label distributions, spend per label.</p><span class="cfg">rb2-analytics</span><span class="more">Use case and setup →</span></a>
  <a class="card" id="evaluations" href="ext-evaluations.html"><span class="id">evaluations</span><p>Score recorded conversations with built-in and application metrics, from the console.</p><span class="cfg">rb2-evaluations · evaluations(Metric(...))</span><span class="more">Use case and setup →</span></a>
  <a class="card" id="experiments" href="ext-experiments.html"><span class="id">experiments</span><p>A/B tests that split a base agent's new conversations across variant agents for a segment of users.</p><span class="cfg">rb2-experiments · works as installed</span><span class="more">Use case and setup →</span></a>
  <a class="card" id="simulations" href="ext-simulations.html"><span class="id">simulations</span><p>Simulated users with personas work through scenario tasks against a test target.</p><span class="cfg">rb2-simulations · simulations(*targets)</span><span class="more">Use case and setup →</span></a>
  <a class="card" id="workflows" href="ext-workflows.html"><span class="id">workflows</span><p>Operator-triggered jobs, inline or cancellable in the background, run from the console.</p><span class="cfg">rb2-workflows · workflows(*registrations)</span><span class="more">Use case and setup →</span></a>
  <a class="card" id="otel" href="ext-otel.html"><span class="id">otel</span><p>An OpenTelemetry span per turn, for Langfuse or any OTLP backend.</p><span class="cfg">rb2-otel · OTEL_ENABLED and OTLP environment</span><span class="more">Use case and setup →</span></a>
</div>
</div>

The Slack integration is a channel, not an extension: see [Channels](channels.html). Adapters (`rb2-adapters-*`) are listed on [Setting up an agent](agents.html#per-sdk).

## Try them in one app {#run}

Every extension page uses the same example: Acme Helpdesk, a support agent for a company that sells kitchen appliances, with a selection of extensions configured. It lives in [`examples/extension_tour`](https://github.com/deepsense-ai/ragbits/tree/main/examples/extension_tour), and every screenshot on these pages is taken from it. From a checkout with `uv sync` done:

```bash
mise run dev extension_tour     # chat at http://localhost:8000/, console at /admin/
```

The launcher prints a one-time link that creates the owner account. Choose **Continue with Developer**, tick `admin` under roles, and sign in. The model is scripted, so it needs no API key and answers the same way every time; set `PYDANTIC_AI_MODEL` (and that provider's key) to talk to a real one.

<figure class="shot"><a href="assets/tour/chat-home.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/chat-home.webp" width="1600" height="950" loading="lazy" alt="The Acme Helpdesk chat: a sidebar listing conversations and a workspace menu with Connections, Memory, What's new, Take a tour, Pets, Settings, Skills and Admin console; a welcome message and four conversation starters."></a><figcaption>The Acme Helpdesk chat. Each entry under <i>Workspace</i> comes from an extension.</figcaption></figure>

## Configure in one place {#configure-in-one-place}

Install a package with `uv add <distribution>`. At server build time, ragbits calls installed `rb2.extensions` factories, applies the app’s overrides by extension ID, then removes disabled IDs. **An installed extension you never configure still runs its factory defaults.** Each factory decides what that means. For example, [skills](ext-skills.html) supports personal skills immediately, while [connections](ext-connections.html) mounts routes with an empty catalog.

Pass one extension to `app.use(...)`, as in `app.use(search())`, to replace its default. Use `app.configure([...])` for several declarations that must apply together, and for the `disabled`, `behind_feature_flag` and `in_debug` entries, which only a list accepts. Both return the app. If an entry fails during `configure()`, the app keeps its previous declarations. An error naming `features[2]` points to the third item.

| Goal | Declaration |
| --- | --- |
| Replace the settings for one extension | `app.use(search(result_limit=10))` |
| Remove an extension from the deployment | `app.disable("search")` or `rb2.disabled("search")` inside the list |
| Let an operator switch a feature at runtime | `rb2.behind_feature_flag(search(), default=False)` inside the list |
| Limit only one agent's turn to specific extensions | `@app.agent(roster=rb2.Roster.only("skills"))` |

Calls accumulate. The last extension object for an ID replaces the previous one, including its channel and theme. A disable still applies after a replacement. A flag also stays attached to its ID. Combining a flag with a disable for the same ID fails at build time.

```python title="server.py"
from pathlib import Path

import rb2
from rb2 import behind_feature_flag, disabled
from rb2.skills import skills

app = rb2.create_app()
app.configure(
    [
        behind_feature_flag(skills(Path(__file__).parent / "skills"), default=True),
        disabled("search"),
    ]
)
```

Here the app ships a directory of procedures and lets an operator switch skills off. Search stays out of the app even if installed. To choose between two entries at build time, use `in_debug(normal, debug=development)` from `rb2` and pass `debug=True` to `app.configure` for the development branch. To build the list elsewhere, annotate it as `list[rb2.FeatureEntry]`.

### Declare every extension yourself {#declared-only}

Automatic discovery is the default. To make the extension set depend only on your code, not on what happens to be installed, build the app with `rb2.create_app(discover_extensions=False)`. The build then contains exactly what the app declares: entries in `app.use(...)` and `app.configure([...])`, channels from `add_channel`, themes from `add_theme`, and the app config from `set_app_config`. Ragbits does not load or call any other installed `rb2.extensions` factory. This applies to `app.inspect_features()` too.

```python title="server.py"
import rb2
from rb2.search import search
from rb2.web import WebChannel

app = rb2.create_app(discover_extensions=False)
app.configure([search()])
app.add_channel(WebChannel())
```

In this mode, `app.disable(...)` and `RAGBITS_DISABLE_EXTENSIONS` still remove declared IDs, and `app.fastapi(extensions={...})` still builds exactly the set it is given. `app.inspect_features().explain(id)` reports an installed but undeclared extension as `installed` and not `enabled`, with the source `discovery off: not declared`. An agent roster that pins an undeclared ID fails the build, as it would for a disabled one.

## What the operator controls

`RAGBITS_DISABLE_EXTENSIONS=search,pets` removes extensions at deploy, whatever the code says. It applies whether or not the app discovers extensions. The console’s **Plugins** page can switch only entries wrapped in `behind_feature_flag`. Switching one off makes its routes return 404, skips turn hooks and capabilities, and publishes `{"enabled": false}`. Its schema, erasure hooks, startup configuration and lifespan remain active. Identity, access, scope sources and channels cannot be flagged.

## How the tour combines extensions {#all-together}

Acme Helpdesk sets up developer sign-in first, then configures the following features near the end of [`server.py`](https://github.com/deepsense-ai/ragbits/blob/main/examples/extension_tour/server.py). This excerpt uses the tour’s imports, fixtures and callbacks. The full example also supplies an escalation template and annotation classifiers.

```python title="server.py"
app.configure(
    [
        conns,
        settings_form(form=Preferences.model_json_schema()),
        memory(cipher=FernetMemoryCipher(MEMORY_KEY), policy=MemoryPolicy(extractor=explicit_request_extractor)),
        skills(HERE / "skills"),
        feedback(sinks=[log_feedback]),
        bugreports(consent_label="This conversation contains no customer passwords or card numbers."),
        files(retention_days=30),
        search(),
        shares(org_links=True),
        onboarding(tour=True, release_notes=HERE / "release_notes"),
        permissions(
            scopes=[("reports:export", "Export support reports"), *conns.scopes()],
            roles={"team-lead": ["reports:export"]},
        ),
        pets(achievements={"whale": Achievement("Ask about a refund", words=("refund",))}),
        voice(provider=SilentVoice()),
        vector_store(embedding_strategy=HashingEmbedder()),
        analytics(),
        evaluations(Metric("cites_source", "Cites a help-centre source", cites_a_source, version="1")),
        simulations(
            SimulationTarget(
                id="refund-fixture",
                title="Refund policy · offline fixture",
                description="Scripted customers against a deterministic refund agent. No model calls.",
                respond=refund_fixture,
                simulated_user=ScriptedSimulatedUser(),
            )
        ),
        workflows(*ops_workflows(), configs=MemoryConfigStore(), history=MemoryRunHistory()),
    ]
)
```

<figure class="shot"><a href="assets/tour/plugins-console.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/plugins-console.webp" width="1600" height="950" loading="lazy" alt="The console's Plugins page listing the installed extensions, each marked as a server extension or UI enabled."></a><figcaption>Console → <i>Plugins</i> lists what the running app announced.</figcaption></figure>

## Providers

A provider fills a slot one extension defines. It is either installed under the host's entry-point group or handed to the host's factory:

| Host | Provider | How |
| --- | --- | --- |
| `auth` | Sign in with GitHub, Google, Slack | `rb2-auth-github`, `rb2-auth-google`, `rb2-auth-slack` under `rb2.auth.providers` |
| `voice` | Voxtral, ElevenLabs, VoxType | `rb2-voice-mistral`, `rb2-voice-elevenlabs`, `rb2-voice-voxtype` under `rb2.voice.providers` |
| `feedback` | a sink `async (request, principal) -> None` | `feedback(sinks=[...])` |
| `vector_store` | a `VectorStore` backend | `vector_store(store=...)` |
| `simulations` | a `SimulationTarget`, a `SimulationStore` | `simulations(*targets, store=...)` |
| `connections` | a credential resolver per connection | `conns.add(id, display_name=..., resolver=...)` |
| `skills` | a [publisher for company skill reviews](ext-skills.html#publishing) | `skills(publisher=...)` |

<div class="next">
  <a href="embed.html"><small>Previous</small>Embed the chat</a>
  <a class="fwd" href="ext-auth.html"><small>Next</small>auth →</a>
</div>
