# Serving & Ops

The launcher, execution providers and deployment, and the served instance's operational face.
Home of `launcher/`; also speaks for `contract/`, `infra/` and `docker/`.

## Language

### The launcher

**Launcher**:
The resident Rust process for one project. It supervises that project through one execution
provider, fronts its requests, authenticates operators and schedules its agent runtimes.
Configuration and state are project-local by default. The optional `extensions/ragbits-hub` executable registers
independent server addresses and centrally manages them through authenticated remote APIs.
_Avoid_: server, orchestrator, control plane, daemon (bare)

**Site**:
Where the product is installed from (ADR 0277): for now the website, served by
`bin/serve_website.py` with `install.sh`, the launcher binaries, the wheel index, the prebuilt chat
UI and the extension catalog beside its pages. The installer records its URL; `RAGBITS_DIST_URL`
overrides it. A project made outside a checkout resolves its packages from it.
_Avoid_: CDN, registry, distribution server, docs site (that is `docs.old/`)

**Installer**:
`install.sh` on the site: puts `ragbits` on the PATH and the chat UI beside it, and installs uv.
_Avoid_: bootstrap script, setup script

**Wheel index**:
The PEP 503 `simple/` index on the site, covering every workspace distribution. A scaffolded
project names it as the `ragbits` uv index.
_Avoid_: package registry, PyPI mirror

**Sample project**:
What `ragbits init` writes: a main file, an agent, `.env.example`, a `pyproject.toml` whose package
sources point at a checkout or the wheel index, the skills, and `.ragbits/config.toml`.
_Avoid_: template project, starter (bare)

**Project directory**:
The nearest ancestor of the working directory holding `ragbits.toml`, `pyproject.toml`, `server.py`,
`.ragbits/`, `Cargo.toml` or `.git`. Its `ragbits.toml` is the configuration file when `RAGBITS_CONFIG`
names none; one with a `server.py` is a project with no configuration at all (ADR 0194).
_Avoid_: project root, workspace

**Project configuration**:
The single `[project]` table in the launcher's configuration file. Read on every start, never
consumed or copied into durable operator state. It names the project, its command, environment
file and provider settings; every field has a default for a local project, and the table itself
may be absent (ADR 0194). The project's stable name still scopes its history and permissions.
_Avoid_: registration, declaration, submission, project registry

**App config**:
The application's own values, declared once in a `rb2.AppConfig` class with their defaults in code
and served by `app.set_app_config(config)` ([ADR 0279](../docs/adr/0279-a-project-declares-its-values-in-an-app-config-class-and-its-extensions-one-file-each.md)).
A field reads the environment only through `rb2.Env`; one bound to a `RAGBITS_*` setting is what
ragbits reads for it while the server runs. Not the project configuration, which is the launcher's.
A **config group** (`rb2.ConfigGroup`) is a named section of it: a field annotated with one
(`limits: Limits`) is read as `config.limits.<name>`, addressed by its path `limits.<name>`, and
listed under its own heading on the console.
_Avoid_: settings (a user's answers to the settings form), feature config, config (bare), `.env`
defaults

**Editable value**:
An app config field marked `rb2.Editable()`: an operator with `config.manage` sets or resets it on
the console's App config page while the project runs. The set value is its **console value**, stored
in `app_config/console_values` and winning over the environment and the default until reset. A
`rb2.Secret()` field is never editable and never shown.
_Avoid_: override, runtime setting, feature flag (that switches an extension)

**Agent image**:
An OCI image containing the project's code, dependencies, frontend and HTTP server.
_Avoid_: registration image

**Operator state store**:
The launcher's accounts, sessions, signing keys and runtime metadata, kept in the deployment's
store (ADR 0239): `state/registry.redb` for a file backend, the `<schema>_launcher` schema for
PostgreSQL. Historical project rows are ignored; retaining it preserves operator identity.
_Avoid_: project registry

**Deployment store**:
What `[storage] backend` selects — `redb` (default), `sqlite` or `postgres` — holding both the
project host's record and the operator state store. One per deployment.
_Avoid_: aggregate, shared database

**Image registry**:
The OCI registry an agent image is pushed to and pulled from.
_Avoid_: registry (bare), repository

**Revision**:
One named image (or path) of an agent with a routing weight, declared in the project
configuration; a weight change is an edit of the file and a restart.
_Avoid_: version, release, deployment

**Instance**:
One running process of an agent, named `{agent}--{revision}-{replica}` and identified by
`RAGBITS_INSTANCE_ID` as the launcher set it.
_Avoid_: workload, pod, process, replica (bare)

**Replica**:
One of the N instances a revision runs; the ordinal in an instance name.
_Avoid_: copy, node

**Cohort**:
The routing key a request carries — cookie, session id, authorization header, or one the proxy
mints — hashed into a weighted revision bucket and a replica so one user keeps landing on one
instance.
_Avoid_: session, sticky session, affinity

**Agent URL**:
The public origin of the project: the launcher's root, `{public_url}/` (or
`http://127.0.0.1:<port>/` on loopback) — the launcher serves its one project there, at no path
prefix.
_Avoid_: `chat_url` (the code name), endpoint address

**Deployment**:
One launcher installation with its one execution provider, fixed at boot.
_Avoid_: environment, cluster, redeploy (the home menu's stop-and-start), deploy (placing an
image)

**Remote**:
A named launcher a developer's CLI addresses over the network in place of the local one; the
remote's edge decides who may act.
_Avoid_: remote execution provider, remote server

**Console**:
The launcher's operator UI — one project's standing, analytics, conversations, reports and
workflows, its configuration, and the launcher's own users and roles — served by the launcher and
gated by the administrator. It presents the one configured project (ADR 0130).
_Avoid_: admin panel, dashboard (Analytics' word for a layout), admin UI, fleet view

**Console relay**:
The launcher's call into the project on the console's behalf: a fixed project route, a signed token
for one scope, the operator stamped into the body where the route takes one. **Collected** by
default — the project's answer is read whole and passed on (`relay_raw`); **streamed** for a
sub-agent run — passed on frame by frame for at most its limit, ending with an `interrupted` frame
when the launcher cuts it (`relay_stream`, ADR 0252).
_Avoid_: proxy (that one forwards the browser's own request untouched), passthrough, tunnel

**Triage status**:
Where a filed report stands with the team — `new`, `accepted`, `in-progress`, `done` or `declined`.
The launcher's own record beside its copy of the report
([ADR 0146](../docs.old/adr/0146-report-triage-is-the-launchers-record-beside-the-projects-report.md)),
moved by an operator holding `reports.triage`; a rated message has none, because a thumb is nothing
to accept or decline.
_Avoid_: report state, ticket status, workflow state

**Signed token**:
The short-lived, scoped, Ed25519-signed token every call the launcher makes into an agent
carries; it answers "did this come from the launcher", never "who is asking".
_Avoid_: launcher token, bearer (bare), API key

**Project token**:
The long-lived, project-scoped, Ed25519-signed token an instance presents *to* the launcher to read
its own project's configuration; it answers "which project is asking", never "who". The one
credential of its direction that crosses the execution-provider seam.
_Avoid_: signed token (that one goes the other way), project credential, config token

### Execution providers

**Execution provider**:
What answers *where* an agent's instances run — asked by the launcher, never described by it;
one per deployment, chosen by `[provider] kind`.
_Avoid_: provider (bare), backend, environment; *runtime* bare, which since execution-provider
contract version 3 means an **agent runtime** (below) and not the provider

**Local execution provider**:
The built-in execution provider that runs instances as child processes on the launcher's host.
_Avoid_: local mode, dev provider

**Remote execution provider**:
An execution provider reached over the execution-provider contract; `kubernetes` is what one
reports about itself, never a launcher-side kind.
_Avoid_: remote (a named launcher), kubernetes provider (as a kind)

**Kubernetes provider**:
The shipped remote execution provider, which materialises instances as StatefulSets.
_Avoid_: k8s backend, cluster provider

**Contract**:
A versioned, fixture-backed document both sides test against — the execution-provider contract
and the agent-image contract; a behaviour outside it is not promised.
_Avoid_: spec (bare), API, interface

**Shutdown budget**:
How long an instance has between SIGTERM and being killed, *as the instance is told it* — stated
by whoever runs it, because only they know. The same duration seen from the other side is the
grace period the environment grants; the budget is what the instance sizes its teardown against.
_Avoid_: grace period (the granting side of the same duration), timeout, shutdown window

### Runtime scheduling

The vocabulary of execution-provider contract version 3 and [ADR 0127](../docs.old/adr/0127-the-host-owns-persistence-and-a-conversation-session-scopes-the-runtime.md),
as `launcher/ragbits/src/scheduler` uses it.

**Host**:
The long-lived instance of a project that authenticates, admits, claims, commits and serves every
read — the only workload holding a database credential. What `list_instances` lists and what the
proxy dials.
_Avoid_: worker, server, backend instance

**Agent runtime**:
A disposable process or container that executes turns and holds no durable state and no database
credential. Never listed by `list_instances`; never dialled by the launcher.
_Avoid_: worker, instance, pod

**Scope**:
The unit a runtime is ensured for: the revision's pool (`pooled`), one conversation
(`conversation`) or one principal (`user`). Named on the wire by a **scope id**
`{project}--{revision}--{mode}--{key prefix}`.
_Avoid_: session, slot, shard

**Scope key**:
The opaque, host-derived, salted digest that identifies a scope — of
`(project, tenant, conversation)` or `(project, tenant, principal)`. Never a conversation id, a
user id or an e-mail, so nothing a provider logs identifies a person.
_Avoid_: conversation key, user key, cohort key (the routing one)

**Generation**:
The fence between two lifetimes of one scope. Claimed durably by the launcher before the runtime
is ensured, carried in the runtime's identity and in its bootstrap token, and checked by the host
on every scoped write — so a replaced runtime cannot commit past its successor. It grants nothing.
_Avoid_: version, epoch, incarnation

**Runtime ownership**:
Which runtime serves a scope, at which generation — the launcher's, recorded durably so two
launchers or a restart never produce two live dedicated runtimes for one scope. **Not** a
conversation claim: a claim admits one producer to one conversation in the record store, is the
host's, and lasts one turn.
_Avoid_: lease, lock, claim (the conversation one)

**Placement**:
The launcher's answer to a host that has admitted a turn: a runtime's address and generation, or
a typed refusal. A fact about where a process is — it carries no database scope and no capability.
_Avoid_: routing, scheduling decision, dispatch (which is the host's, afterwards)

**Claim budget**:
How many turns a project may have in flight at once, from `[storage] pool_size` per host times its
ready hosts — the record-store connections a turn's claim leases. Exhausting it is host capacity,
never a busy conversation.
_Avoid_: rate limit, concurrency limit (which is `max_active_turns`, per runtime)
