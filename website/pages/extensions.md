---
title: Extensions
eyebrow: Extensions
lede: Every feature beyond the core is a package you install and list in one <code>app.configure([...])</code> call. This page is the catalog; each extension has a page of its own.
---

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
  <a class="card" id="connections" href="ext-connections.html"><span class="id">connections</span><p>Per-user and per-tenant credentials (OAuth2, API keys) and the tools that use them. Tokens never reach the model.</p><span class="cfg">rb2-connections · connections() + .add(...)</span><span class="more">Use case and setup →</span></a>
  <a class="card" id="skills" href="ext-skills.html"><span class="id">skills</span><p>Procedures as files the model opens by name with <code>skills__read_skill</code>, so the prompt doesn't grow per skill.</p><span class="cfg">rb2-skills · skills(directory)</span><span class="more">Use case and setup →</span></a>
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

Every extension page uses the same example: Acme Helpdesk, a support agent for a company that sells kitchen appliances, with all of the extensions configured. It lives in [`examples/extension_tour`](https://github.com/deepsense-ai/ragbits/tree/main/examples/extension_tour), and every screenshot on these pages is taken from it. From a checkout with `uv sync` done:

```bash
mise run dev extension_tour     # chat at http://localhost:8000/, console at /admin/
```

The launcher prints a one-time link that creates the owner account. Choose **Continue with Developer**, tick `admin` under roles, and sign in. The model is scripted, so it needs no API key and answers the same way every time; set `PYDANTIC_AI_MODEL` (and that provider's key) to talk to a real one.

<figure class="shot"><a href="assets/tour/chat-home.webp" target="_blank" rel="noopener" title="Open full size"><img src="assets/tour/chat-home.webp" width="1600" height="950" loading="lazy" alt="The Acme Helpdesk chat: a sidebar listing conversations and a workspace menu with Connections, Memory, What's new, Take a tour, Pets, Settings, Skills and Admin console; a welcome message and four conversation starters."></a><figcaption>The chat with everything installed. Each entry under <i>Workspace</i> comes from an extension.</figcaption></figure>

## Configure in one place {#configure-in-one-place}

Install with `uv add <distribution>`. Then state what this app runs in a single `app.configure([...])` call:

```python title="server.py"
import os

from rb2 import behind_feature_flag, disabled, in_debug
from rb2.auth import auth
from rb2.connections import GOOGLE, OAuth2Resolver, connections
from rb2.feedback import feedback
from rb2.memory import FernetMemoryCipher, memory
from rb2.skills import skills

conns = connections()
conns.add(
    "google-calendar",
    display_name="Google Calendar",
    resolver=OAuth2Resolver(
        provider=GOOGLE, scopes=["https://www.googleapis.com/auth/calendar.events"], scope_kind="user"
    ),
)
conns.tools("google-calendar")(GoogleCalendarTools)  # every public async method becomes a tool

app.configure(
    [
        conns,  # a feature object
        feedback(sinks=[post_to_slack]),  # a typed factory
        skills(HERE / "skills"),
        behind_feature_flag(memory(cipher=FernetMemoryCipher(os.environ["MEMORY_KEY"]))),
        disabled("search"),  # installed, but not here
        in_debug(auth(prod_providers), debug=auth(dev_providers)),  # one or the other
    ],
    debug=settings.debug,
)
```

- A zero-config extension that is installed and not listed runs with its defaults.
- One that needs configuration is inert until listed: no routes, no hooks, and `features[id]` reads `{"enabled": false}`.
- A listed entry replaces the installed default with the same id.
- `behind_feature_flag(entry, default=True)` lets an operator switch it from the console's Plugins page at runtime.

## What the operator controls

`RAGBITS_DISABLE_EXTENSIONS=search,pets` removes extensions at deploy, whatever the code says. A feature flag the app allowed is switched at runtime from the console. Neither can turn on something the app did not configure.

## The whole example in one call {#all-together}

Acme Helpdesk configures every extension in one list at the end of [`server.py`](https://github.com/deepsense-ai/ragbits/blob/main/examples/extension_tour/server.py). Drop an entry and that extension is inert for the app:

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
        breakdown(free="both", templates=[...]),
        permissions(scopes=[("reports:export", "Export support reports"), *conns.scopes()], roles={"team-lead": ["reports:export"]}),
        pets(achievements={"whale": Achievement("Ask about a refund", words=("refund",))}),
        voice(provider=SilentVoice()),
        vector_store(embedding_strategy=HashingEmbedder()),
        annotations(topic=..., sensitive=...),
        analytics(),
        evaluations(Metric("cites_source", "Cites a help-centre source", cites_a_source, version="1")),
        simulations(SimulationTarget(id="refund-fixture", ...)),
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
| `connections` | a credential resolver per connection | `conns.add(id, resolver=...)` |

<div class="next">
  <a href="embed.html"><small>Previous</small>Embed the chat</a>
  <a class="fwd" href="ext-auth.html"><small>Next</small>auth →</a>
</div>
