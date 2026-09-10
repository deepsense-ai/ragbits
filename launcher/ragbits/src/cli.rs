//! CLI subcommands. `start`/`stop` act through the running server's admin API (the server owns
//! the process handles); `list`/`logs` work directly off the registry and log files so they are
//! useful whether or not `up` is running.

use std::io::{Seek, SeekFrom};
use std::path::PathBuf;

use anyhow::{bail, Context, Result};
use clap::{Args, Parser, Subcommand};

use crate::config::{self, agent_log_path};
use crate::remote::{self, Remote, RemoteClient};
use crate::{agent_image, brand, proxy};

#[derive(Parser)]
#[command(name = brand::BRAND, version, about = "Register, supervise, and proxy AG-UI agent servers")]
pub struct Cli {
    #[command(subcommand)]
    pub command: Option<Command>,
}

#[derive(Subcommand)]
pub enum Command {
    /// Start the launcher server and every autostart project (default when configured).
    Up {
        /// Detach and run in the background (stop with `down`; logs land in the state dir).
        #[arg(short, long)]
        daemon: bool,
    },
    /// Stop a daemonized launcher server (and every project it supervises).
    Down,
    /// Print what this deployment's execution provider accepts in a registration spec.
    Schema,
    /// Interactive wizard: create a new agent or register an existing one.
    New {
        /// Non-interactive: agent name (requires --framework; skips the wizard).
        #[arg(long)]
        name: Option<String>,
        /// pydantic_ai | claude_agent | openai_agents
        #[arg(long)]
        framework: Option<String>,
        /// Target directory (default: ./<name>).
        #[arg(long)]
        dir: Option<PathBuf>,
    },
    /// Open your coding agent in an agent's project dir, with skills refreshed.
    Dev {
        name: String,
        /// claude | codex | pi (default: first one found on PATH)
        #[arg(long)]
        tool: Option<String>,
    },
    /// Install coding-agent guidance (CLAUDE.md / AGENTS.md / skills) into a project dir.
    Skills {
        /// Project directory (default: current dir).
        #[arg(long)]
        path: Option<PathBuf>,
        /// claude | codex | pi | all (default: all)
        #[arg(long)]
        tool: Option<String>,
    },
    /// Register a project (an existing project directory).
    Add(AddArgs),
    /// Submit a project to the running server: register it there and start it immediately.
    Submit(SubmitArgs),
    /// Registered projects and their live state.
    #[command(alias = "ps")]
    List {
        #[command(flatten)]
        remote: RemoteArg,
    },
    /// Remove a project from the registry (does not touch its files).
    #[command(alias = "delete")]
    Remove {
        name: String,
        #[command(flatten)]
        remote: RemoteArg,
    },
    /// Start one project (needs a running `up` server).
    Start {
        name: String,
        #[command(flatten)]
        remote: RemoteArg,
    },
    /// Stop one project (needs a running `up` server).
    Stop {
        name: String,
        #[command(flatten)]
        remote: RemoteArg,
    },
    /// Print (or follow) one project's log.
    Logs {
        name: String,
        #[arg(short, long)]
        follow: bool,
        #[arg(long, default_value_t = 200)]
        tail: usize,
        #[command(flatten)]
        remote: RemoteArg,
    },
    /// Log in to a launcher; the session lands in credentials.toml.
    ///
    /// With `--local`, signs in to the launcher on this host with a console account
    /// (ADR 0067) — the same accounts the console at `/ragbits/admin` uses. Without it, runs the
    /// remote launcher's OAuth device-code flow at its edge.
    Login {
        /// A `[remotes.<name>]` entry or a URL; default: $RAGBITS_REMOTE, then `default_remote`.
        remote: Option<String>,
        /// Sign in to the launcher on this host instead of a remote one.
        #[arg(long, conflicts_with = "remote")]
        local: bool,
        /// With --local: the console subject to sign in as; prompted when omitted. The password
        /// comes from $RAGBITS_CONSOLE_PASSWORD or a prompt — never an argument, which `ps` shows.
        #[arg(long, requires = "local")]
        subject: Option<String>,
    },
    /// Forget a stored session: a remote launcher's tokens, or `--local` for this host's.
    Logout {
        remote: Option<String>,
        #[arg(long, conflicts_with = "remote")]
        local: bool,
    },
    /// Lock an operator out of this launcher now, without waiting for the identity provider.
    ///
    /// For a stolen `credentials.toml`: the launcher never sees the token (the edge validates it
    /// and asserts an identity), so this denies the *subject* — every session they hold, on every
    /// device. Runs only against the launcher on this host.
    Revoke {
        /// The subject as the edge asserts it — what `ragbits login` printed, and what
        /// `/ragbits/api/me` reports.
        subject: Option<String>,
        /// Let a previously revoked subject back in.
        #[arg(long)]
        undo: bool,
        /// Show who is currently revoked.
        #[arg(long)]
        list: bool,
    },
}

/// `--remote [NAME|URL]` on every command that talks to a launcher (ADR 0029). Absent: local —
/// unless `RAGBITS_REMOTE` is set. Bare: `RAGBITS_REMOTE`, then `default_remote`. Never implicit from
/// `default_remote` alone.
#[derive(Args, Clone, Default)]
pub struct RemoteArg {
    /// Act on a remote launcher instead of the local one: a `[remotes.<name>]` entry or a URL.
    /// Bare `--remote` uses $RAGBITS_REMOTE, then config.toml's `default_remote`.
    #[arg(long, value_name = "NAME|URL", num_args = 0..=1, default_missing_value = "")]
    pub remote: Option<String>,
}

impl RemoteArg {
    pub fn resolve(&self, cfg: &config::Config) -> Result<Option<Remote>> {
        let flag = match self.remote.as_deref() {
            None => None,
            Some("") => Some(None),
            Some(value) => Some(Some(value)),
        };
        remote::resolve(cfg, flag)
    }
}

#[derive(Args)]
pub struct AddArgs {
    #[arg(long)]
    pub name: String,
    /// Spec file holding the provider's half of the registration (`.json` or `.toml`). What a
    /// deployment accepts is the provider's to say — `ragbits schema` prints it.
    #[arg(long, short = 'f', value_name = "FILE")]
    pub spec: Option<PathBuf>,
    /// One field of the provider's half, repeatable and merged over --spec:
    /// `--set path=. --set resources.cpu=500m`. A value that parses as JSON is taken as JSON,
    /// anything else as a string.
    #[arg(long = "set", value_name = "KEY=VALUE")]
    pub set: Vec<String>,
    #[arg(long, default_value_t = true)]
    pub autostart: bool,
    /// Domain of its own (e.g. support.acme.com); default is the launcher path route /<name>/.
    #[arg(long)]
    pub domain: Option<String>,
    /// Environment variable for the project, repeatable: --env KEY=VALUE. Applied over whatever env
    /// source the provider has of its own; the launcher's own variables cannot be set this way.
    #[arg(long = "env", value_name = "KEY=VALUE")]
    pub env: Vec<String>,
}

/// Set one dotted path in the provider's half: `resources.cpu=500m` becomes
/// `{"resources": {"cpu": "500m"}}`. Values that parse as JSON keep their type, so `port=8100` is a
/// number and `command=["uv","run","x.py"]` is an array — which is what makes a flat flag able to
/// describe a nested spec at all.
fn apply_set(target: &mut serde_json::Value, assignment: &str) -> Result<()> {
    let (path, raw) = assignment
        .split_once('=')
        .with_context(|| format!("--set {assignment:?} is not KEY=VALUE"))?;
    let value =
        serde_json::from_str(raw).unwrap_or_else(|_| serde_json::Value::String(raw.to_string()));
    let mut node = target;
    let mut keys = path.split('.').peekable();
    while let Some(key) = keys.next() {
        if !node.is_object() {
            *node = serde_json::json!({});
        }
        let map = node.as_object_mut().expect("just made it an object");
        if keys.peek().is_none() {
            map.insert(key.to_string(), value);
            return Ok(());
        }
        node = map.entry(key.to_string()).or_insert_with(|| serde_json::json!({}));
    }
    bail!("--set {assignment:?} has an empty key")
}

/// Read a spec file. The format follows the extension, because guessing between JSON and TOML by
/// content produces confusing errors for a file that is simply malformed.
fn read_spec(path: &std::path::Path) -> Result<serde_json::Value> {
    let raw = std::fs::read_to_string(path)
        .with_context(|| format!("reading the spec {}", path.display()))?;
    match path.extension().and_then(|ext| ext.to_str()) {
        Some("json") => serde_json::from_str(&raw)
            .with_context(|| format!("parsing {} as JSON", path.display())),
        Some("toml") => {
            toml::from_str(&raw).with_context(|| format!("parsing {} as TOML", path.display()))
        }
        _ => bail!("{}: a spec file must end in .json or .toml", path.display()),
    }
}

#[derive(Args)]
pub struct SubmitArgs {
    #[command(flatten)]
    pub add: AddArgs,
    /// Register with the server but don't start the agent.
    #[arg(long)]
    pub no_start: bool,
    #[command(flatten)]
    pub remote: RemoteArg,
    /// Register an image built elsewhere (a CI pipeline, your own Dockerfile) instead of building
    /// one here: `source = {kind: "image", ref}` in the provider's half (ADR 0028). A tag is
    /// accepted; the launcher's provider resolves and records only its digest. Only with --remote.
    #[arg(long, value_name = "REF", requires = "remote")]
    pub image: Option<String>,
    /// Project root to build the image from (with --remote, without --image). The reference
    /// Dockerfile the binary carries is used unless this directory has a `Dockerfile` of its own.
    #[arg(long, value_name = "DIR", default_value = ".", conflicts_with = "image")]
    pub path: PathBuf,
    /// Skip the conformance gate: register the built image without running `ragbits-conform`.
    #[arg(long, conflicts_with = "image")]
    pub no_conform: bool,
}

impl AddArgs {
    fn into_spec(self) -> Result<config::ProjectSpec> {
        let mut config = match &self.spec {
            Some(path) => read_spec(path)?,
            None => serde_json::json!({}),
        };
        for assignment in &self.set {
            apply_set(&mut config, assignment)?;
        }
        let mut env = std::collections::BTreeMap::new();
        for pair in self.env {
            let (key, value) =
                pair.split_once('=').with_context(|| format!("--env {pair:?} is not KEY=VALUE"))?;
            env.insert(key.to_string(), value.to_string());
        }
        Ok(config::ProjectSpec {
            name: self.name,
            autostart: self.autostart,
            domain: self.domain,
            env,
            config,
        })
    }
}

/// `ragbits schema`: what the active provider accepts in the `--spec` half of a registration.
///
/// Asked of the running launcher when one answers, because the provider is its to know. Without one
/// the answer is the local provider's own schema — the only one reachable from this binary alone.
pub async fn schema() -> Result<()> {
    let cfg = config::load()?;
    let schema = match admin_call(&cfg, hyper::Method::GET, "/ragbits/api/provider", None).await? {
        Some((status, bytes)) if status.is_success() => {
            let answer: serde_json::Value = serde_json::from_slice(&bytes)?;
            answer["registration_schema"]["config_schema"].clone()
        }
        Some((status, _)) => bail!("the launcher answered {status}"),
        None => crate::provider::local::LocalProvider::registration_schema().config_schema,
    };
    println!("{}", serde_json::to_string_pretty(&schema)?);
    Ok(())
}

/// One call to the running launcher's own API. `Ok(None)` means nothing was listening — and only
/// then is the registry file free for this process to open, since it admits one process at a time
/// (ADR 0014). Narrowly a *connect* failure: a request that reaches a launcher and then fails is
/// an error, not an absent launcher, and treating it as one would send a caller off to write a
/// declaration the launcher will not see.
async fn admin_call(
    cfg: &config::Config,
    method: hyper::Method,
    path: &str,
    body: Option<serde_json::Value>,
) -> Result<Option<(hyper::StatusCode, Vec<u8>)>> {
    use http_body_util::BodyExt;

    if crate::deployment::probe(cfg.server.port).await?.is_none() {
        return Ok(None);
    }
    let uri: hyper::Uri = format!("http://127.0.0.1:{}{path}", cfg.server.port).parse()?;
    let builder =
        local_session_header(hyper::Request::builder().method(method).uri(uri), cfg.server.port)?;
    let request = match &body {
        Some(json) => builder
            .header(hyper::header::CONTENT_TYPE, "application/json")
            .body(axum::body::Body::from(serde_json::to_vec(json)?))?,
        None => builder.body(axum::body::Body::empty())?,
    };
    let response = match proxy::http_client().request(request).await {
        Ok(response) => response,
        Err(err) if err.is_connect() => return Ok(None),
        Err(err) => {
            return Err(err)
                .with_context(|| format!("calling the launcher on port {}", cfg.server.port))
        }
    };
    let status = response.status();
    let bytes = response.into_body().collect().await?.to_bytes().to_vec();
    if status == hyper::StatusCode::UNAUTHORIZED {
        bail!("{}", sign_in_hint());
    }
    Ok(Some((status, bytes)))
}

/// Attach the console session this host holds for `port`, if any.
///
/// A connection is no longer a credential (ADR 0067): the launcher refuses an unauthenticated
/// caller whatever address it came from, so the CLI presents the session `ragbits login --local`
/// stored, exactly as a browser presents its cookie.
fn local_session_header(
    builder: hyper::http::request::Builder,
    port: u16,
) -> Result<hyper::http::request::Builder> {
    let builder = builder.header(crate::deployment::HEADER, crate::deployment::id()?);
    match remote::local_session(port)? {
        Some(stored) => Ok(builder.header(
            hyper::header::COOKIE,
            format!("{}={}", crate::admin_accounts::SESSION_COOKIE, stored.session),
        )),
        None => Ok(builder),
    }
}

/// What to tell someone the launcher just refused. One sentence and the command that fixes it.
fn sign_in_hint() -> String {
    format!(
        "this launcher refused the call — sign in with `{} login --local` (the console at \
         /ragbits/admin uses the same accounts)",
        brand::BRAND
    )
}

/// What the CLI can see of the launcher's projects.
pub struct Known {
    pub projects: std::collections::BTreeMap<String, config::ProjectRecord>,
    /// Names actually in the registry. The rest are declarations in `config.toml` that no launcher
    /// has imported yet — real, but not registered until the next `up`.
    pub registered: std::collections::BTreeSet<String>,
}

/// Read the project map from the running launcher's API, or from the registry when none answers.
///
/// Declarations the registry does not hold yet are included, because the next `up` will register them
/// and hiding them would make `list` look like the declaration had been lost.
pub async fn known(cfg: &config::Config) -> Result<Known> {
    if let Some((status, bytes)) =
        admin_call(cfg, hyper::Method::GET, "/ragbits/api/registry", None).await?
    {
        if !status.is_success() {
            bail!("the launcher answered {status} for the registry");
        }
        let mut projects: std::collections::BTreeMap<String, config::ProjectRecord> =
            serde_json::from_slice(&bytes).context("parsing the registry")?;
        let registered = projects.keys().cloned().collect();
        // Same rule as the offline branch below: a declaration the launcher has not consumed yet
        // (the wizard writes one even while a launcher runs) is still a known project.
        for (name, record) in &cfg.projects {
            projects.entry(name.clone()).or_insert_with(|| record.clone());
        }
        return Ok(Known { projects, registered });
    }
    let mut projects = match crate::registry::Registry::open_existing()? {
        Some(registry) => registry.list()?,
        // Nothing has ever run here, so every declaration is still just a declaration.
        None => std::collections::BTreeMap::new(),
    };
    let registered: std::collections::BTreeSet<String> = projects.keys().cloned().collect();
    for (name, record) in &cfg.projects {
        projects.entry(name.clone()).or_insert_with(|| record.clone());
    }
    Ok(Known { projects, registered })
}

pub async fn add(args: AddArgs) -> Result<()> {
    let mut cfg = config::load()?;
    let spec = args.into_spec()?;

    // A running launcher owns the registry, so registration goes through it — which is also what
    // makes the project run now instead of at the next boot.
    let mut body = serde_json::to_value(&spec)?;
    body["start"] = serde_json::Value::Bool(true);
    if let Some((status, bytes)) =
        admin_call(&cfg, hyper::Method::POST, "/ragbits/api/agents", Some(body)).await?
    {
        if !status.is_success() {
            bail!(
                "add: the launcher answered {status}: {}",
                String::from_utf8_lossy(&bytes).trim_end()
            );
        }
        let answer: serde_json::Value = serde_json::from_slice(&bytes)?;
        println!(
            "registered {} ({}, {}) — chat at {}",
            answer["name"].as_str().unwrap_or("?"),
            answer["upstream"].as_str().unwrap_or("?"),
            answer["state"].as_str().unwrap_or("unknown"),
            answer["chat_url"].as_str().unwrap_or("?"),
        );
        return Ok(());
    }

    // Nothing answered, so write the declaration `config.toml` exists for; the next `up` registers
    // it. Resolved against the registry as well as the declaration, so a name or a port already
    // taken by a registered project is refused here rather than at boot.
    let known = known(&cfg).await?;
    let mut against = cfg.clone();
    against.projects = known.projects;
    // No launcher means the local provider: the only registration schema reachable without one is the
    // one compiled into this binary, and a project a remote provider runs is not on this machine to
    // resolve anyway.
    use crate::provider::local::LocalProvider;
    config::validate_spec(&against, &spec)?;
    crate::provider::contract::check_against(
        &LocalProvider::registration_schema().config_schema,
        &spec.config,
    )?;
    let (name, record) = LocalProvider::resolve(&against, spec)?;
    let upstream = record.upstream();
    cfg.projects.insert(name.clone(), record);
    config::save(&cfg)?;
    println!("declared {name:?} on {upstream} — `{} up` registers and serves it", brand::BRAND);
    Ok(())
}

/// Submit an agent to the running server (`POST /ragbits/api/agents`): the server registers it in
/// its live registry, persists the registry file, and starts it — no restart, which is the whole
/// point of running the launcher as a daemon.
pub async fn submit(args: SubmitArgs) -> Result<()> {
    use http_body_util::BodyExt;

    let cfg = config::load()?;
    let remote = args.remote.resolve(&cfg)?;
    let name = args.add.name.clone();
    let mut spec = args.add.into_spec()?;
    if let Some(reference) = &args.image {
        // Over whatever --spec/--set said: the flag *is* the source.
        spec.config["source"] = serde_json::json!({ "kind": "image", "ref": reference });
    }
    let mut body = serde_json::to_value(spec)?;
    body["start"] = serde_json::Value::Bool(!args.no_start);
    if let Some(remote) = remote {
        let build = args.image.is_none().then_some(BuildArgs {
            path: args.path,
            name,
            conform: !args.no_conform,
        });
        return submit_remote(remote, body, build).await;
    }
    if args.image.is_some() {
        bail!(
            "--image only applies with --remote: a local launcher runs the project from its path"
        );
    }
    let client = proxy::http_client();
    let uri: hyper::Uri =
        format!("http://127.0.0.1:{}/ragbits/api/agents", cfg.server.port).parse()?;
    crate::deployment::require(cfg.server.port).await?;
    let request = local_session_header(
        hyper::Request::builder().method(hyper::Method::POST).uri(uri),
        cfg.server.port,
    )?
    .header(hyper::header::CONTENT_TYPE, "application/json")
    .body(axum::body::Body::from(serde_json::to_vec(&body)?))?;
    let response = client.request(request).await.with_context(|| {
        format!(
            "launcher server unreachable on port {} — run `{} up -d` first",
            cfg.server.port,
            brand::BRAND
        )
    })?;
    let status = response.status();
    let bytes = response.into_body().collect().await?.to_bytes();
    if !status.is_success() {
        if status == hyper::StatusCode::UNAUTHORIZED {
            bail!("{}", sign_in_hint());
        }
        bail!("submit: server answered {status}: {}", String::from_utf8_lossy(&bytes).trim_end());
    }
    let answer: serde_json::Value =
        serde_json::from_slice(&bytes).context("parsing the server's answer")?;
    println!(
        "submitted {} ({}, {}) — chat at {}",
        answer["name"].as_str().unwrap_or("?"),
        answer["upstream"].as_str().unwrap_or("?"),
        answer["state"].as_str().unwrap_or("unknown"),
        answer["chat_url"].as_str().unwrap_or("?"),
    );
    Ok(())
}

/// What `submit_remote` builds when no `--image` was given.
struct BuildArgs {
    path: PathBuf,
    name: String,
    conform: bool,
}

/// `ragbits submit --remote`: against a remote launcher the project is an image (ADR 0028). Without
/// `--image`, build it here from the embedded Dockerfile and wheelhouse, push it to the registry
/// the launcher's provider names, and register the digest; with `--image`, register that
/// reference and build nothing. Either way the registration is the same route through the edge.
async fn submit_remote(
    remote: Remote,
    mut body: serde_json::Value,
    build: Option<BuildArgs>,
) -> Result<()> {
    let client = RemoteClient::open(remote)?;
    if let Some(build) = build {
        let info = client.get("/ragbits/api/provider").await?;
        if !info.status.is_success() {
            bail!("{}: {}: {}", client.remote.name, info.status, info.text());
        }
        let info = info.json()?;
        let Some(registry) = info["registry"].as_str().filter(|r| !r.is_empty()) else {
            bail!(
                "{}'s provider ({}) names no registry to push to — `ragbits submit --remote` \
                 builds and pushes an image, which needs one; pass --image to register an image \
                 some other registry already holds",
                client.remote.name,
                info["provider"].as_str().unwrap_or("?")
            );
        };
        let reference = agent_image::build_and_push(agent_image::BuildRequest {
            project: &build.path,
            registry,
            name: &build.name,
            conform: build.conform,
        })
        .await?;
        body["config"]["source"] = serde_json::json!({ "kind": "image", "ref": reference });
    }
    let answer = client.post_json("/ragbits/api/agents", &body).await?;
    if !answer.status.is_success() {
        bail!("submit to {}: {}: {}", client.remote.name, answer.status, answer.text());
    }
    let answer = answer.json()?;
    println!(
        "submitted {} to {} ({}, {}) — chat at {}",
        answer["name"].as_str().unwrap_or("?"),
        client.remote.name,
        answer["upstream"].as_str().unwrap_or("?"),
        answer["state"].as_str().unwrap_or("unknown"),
        answer["chat_url"].as_str().unwrap_or("?"),
    );
    Ok(())
}

pub async fn remove(name: &str, remote: &RemoteArg) -> Result<()> {
    let mut cfg = config::load()?;
    if let Some(remote) = remote.resolve(&cfg)? {
        let client = RemoteClient::open(remote)?;
        let answer = client.delete(&format!("/ragbits/api/agents/{name}")).await?;
        if answer.status == reqwest::StatusCode::NOT_FOUND {
            bail!("no project named {name:?} on {}", client.remote.name);
        }
        if !answer.status.is_success() {
            bail!("remove on {}: {}: {}", client.remote.name, answer.status, answer.text());
        }
        println!("removed {name:?} from {}", client.remote.name);
        return Ok(());
    }
    if let Some((status, bytes)) =
        admin_call(&cfg, hyper::Method::DELETE, &format!("/ragbits/api/agents/{name}"), None).await?
    {
        if status == hyper::StatusCode::NOT_FOUND {
            bail!("no project named {name:?}");
        }
        if !status.is_success() {
            bail!(
                "remove: the launcher answered {status}: {}",
                String::from_utf8_lossy(&bytes).trim_end()
            );
        }
        println!("removed {name:?} from the registry (files untouched)");
        return Ok(());
    }

    // No launcher, so only the declaration can be withdrawn here. A project the launcher already
    // registered stays registered: absence from a declaration never unregisters anything
    // (ADR 0026), and reporting a removal that did not happen would be worse than refusing.
    let declared = cfg.projects.remove(name).is_some();
    let registered = match crate::registry::Registry::open_existing()? {
        Some(registry) => registry.list()?.contains_key(name),
        None => false,
    };
    match (declared, registered) {
        (false, false) => bail!("no project named {name:?}"),
        (false, true) => bail!(
            "{name:?} is registered, not declared — start the launcher and remove it there, so it \
             is stopped as well"
        ),
        (true, true) => {
            config::save(&cfg)?;
            println!(
                "withdrew the declaration for {name:?}; it stays registered until removed with \
                 the launcher running"
            );
        }
        (true, false) => {
            config::save(&cfg)?;
            println!("withdrew the declaration for {name:?} (files untouched)");
        }
    }
    Ok(())
}

pub async fn list(remote: &RemoteArg) -> Result<()> {
    let cfg = config::load()?;
    if let Some(remote) = remote.resolve(&cfg)? {
        return list_remote(RemoteClient::open(remote)?).await;
    }
    let known = known(&cfg).await?;
    if known.projects.is_empty() {
        println!("no projects registered — `{} add --name <n> --path <dir>`", brand::BRAND);
        return Ok(());
    }
    // Only the deployment can attest to process ownership. An unrelated listener on a
    // stored port must not make a stopped project appear healthy in the CLI either.
    let live = match admin_call(&cfg, hyper::Method::GET, "/ragbits/api/agents", None).await? {
        Some((status, body)) if status.is_success() => {
            serde_json::from_slice::<serde_json::Value>(&body)?
        }
        Some((status, _)) => bail!("the launcher answered {status} while reading project status"),
        None => serde_json::Value::Null,
    };
    println!("{:<20} {:<15} {:<6} {:<9} {:<40} path", "NAME", "FRAMEWORK", "PORT", "STATE", "URL");
    for (name, record) in &known.projects {
        if !known.registered.contains(name) {
            // Declared in config.toml and not registered yet — no instance exists to probe.
            println!(
                "{:<20} {:<15} {:<6} {:<9} {:<40} {}",
                name,
                record.framework,
                record.port,
                "declared",
                config::chat_url_at(
                    name,
                    record,
                    cfg.server.port,
                    cfg.server.public_url.as_deref()
                ),
                record.path.display()
            );
            continue;
        }
        let state = live["agents"]
            .as_array()
            .and_then(|agents| {
                agents.iter().find(|agent| agent["name"].as_str() == Some(name.as_str()))
            })
            .and_then(|agent| agent["state"].as_str())
            .unwrap_or("unknown");
        println!(
            "{:<20} {:<15} {:<6} {:<9} {:<40} {}",
            name,
            record.framework,
            record.port,
            state,
            config::chat_url_at(name, record, cfg.server.port, cfg.server.public_url.as_deref()),
            record.path.display()
        );
    }
    Ok(())
}

/// `ragbits list --remote`: what the launcher's own console sees (`GET /ragbits/api/agents`), with the
/// state the provider reports — no health probes from here, the projects are not on this machine.
pub async fn list_remote(client: RemoteClient) -> Result<()> {
    let answer = client.get("/ragbits/api/agents").await?;
    if !answer.status.is_success() {
        bail!("{}: {}: {}", client.remote.name, answer.status, answer.text());
    }
    let answer = answer.json()?;
    let agents = answer["agents"].as_array().cloned().unwrap_or_default();
    if agents.is_empty() {
        println!("no projects registered on {}", client.remote.name);
        return Ok(());
    }
    println!("{:<20} {:<15} {:<9} url", "NAME", "FRAMEWORK", "STATE");
    for agent in agents {
        println!(
            "{:<20} {:<15} {:<9} {}",
            agent["name"].as_str().unwrap_or("?"),
            agent["framework"].as_str().unwrap_or("?"),
            agent["state"].as_str().unwrap_or("unknown"),
            agent["chat_url"].as_str().unwrap_or("?"),
        );
    }
    Ok(())
}

/// POST the running server's admin API; a clear error when `up` isn't running.
pub async fn server_action(name: &str, action: &str, remote: &RemoteArg) -> Result<()> {
    let cfg = config::load()?;
    if let Some(remote) = remote.resolve(&cfg)? {
        let client = RemoteClient::open(remote)?;
        let answer = client.post(&format!("/ragbits/api/agents/{name}/{action}")).await?;
        if answer.status == reqwest::StatusCode::NOT_FOUND {
            bail!("no project named {name:?} on {}", client.remote.name);
        }
        if !answer.status.is_success() {
            bail!(
                "{action} {name} on {}: {}: {}",
                client.remote.name,
                answer.status,
                answer.text()
            );
        }
        println!("{action} {name} on {}: ok", client.remote.name);
        return Ok(());
    }
    let client = proxy::http_client();
    let uri: hyper::Uri =
        format!("http://127.0.0.1:{}/ragbits/api/agents/{name}/{action}", cfg.server.port).parse()?;
    crate::deployment::require(cfg.server.port).await?;
    let request = local_session_header(
        hyper::Request::builder().method(hyper::Method::POST).uri(uri),
        cfg.server.port,
    )?
    .body(axum::body::Body::empty())?;
    let response = client.request(request).await.with_context(|| {
        format!(
            "launcher server unreachable on port {} — run `{} up` first",
            cfg.server.port,
            brand::BRAND
        )
    })?;
    if response.status() == hyper::StatusCode::UNAUTHORIZED {
        bail!("{}", sign_in_hint());
    }
    if response.status() == hyper::StatusCode::NOT_FOUND {
        bail!("no project named {name:?}");
    }
    if !response.status().is_success() {
        // The body names the refusal — a Viewer's role 403 says which role it needs, and hiding
        // that behind a bare status leaves the operator with an unactionable 403.
        use http_body_util::BodyExt;
        let status = response.status();
        let body = response
            .into_body()
            .collect()
            .await
            .map(|collected| collected.to_bytes())
            .unwrap_or_default();
        let detail = String::from_utf8_lossy(&body);
        let detail = detail.trim();
        if detail.is_empty() {
            bail!("{action} {name}: server answered {status}");
        }
        bail!("{action} {name}: server answered {status}: {detail}");
    }
    println!("{action} {name}: ok");
    Ok(())
}

pub async fn logs(name: &str, follow: bool, tail: usize, remote: &RemoteArg) -> Result<()> {
    let cfg = config::load()?;
    if let Some(remote) = remote.resolve(&cfg)? {
        return logs_remote(RemoteClient::open(remote)?, name, follow, tail).await;
    }
    if !known(&cfg).await?.projects.contains_key(name) {
        bail!("no project named {name:?}");
    }
    let path = agent_log_path(name)?;
    let content = std::fs::read_to_string(&path)
        .with_context(|| format!("no log yet at {}", path.display()))?;
    let lines: Vec<&str> = content.lines().collect();
    for line in lines.iter().skip(lines.len().saturating_sub(tail)) {
        println!("{line}");
    }
    if follow {
        // Poll-based follow: simple, and fine for a dev tool.
        let mut file = std::fs::File::open(&path)?;
        let mut position = file.seek(SeekFrom::End(0))?;
        loop {
            tokio::time::sleep(std::time::Duration::from_millis(500)).await;
            let len = file.metadata()?.len();
            if len > position {
                use std::io::Read;
                file.seek(SeekFrom::Start(position))?;
                let mut buf = String::new();
                file.read_to_string(&mut buf)?;
                print!("{buf}");
                position = len;
            }
        }
    }
    Ok(())
}

/// `ragbits logs --remote` reads the admin route's tail. `--follow` re-reads it every two seconds and
/// prints what was appended since — the route serves a tail, not a stream, so a burst longer than
/// `tail` lines between two polls is abbreviated to its last `tail` lines.
async fn logs_remote(client: RemoteClient, name: &str, follow: bool, tail: usize) -> Result<()> {
    async fn fetch(client: &RemoteClient, name: &str, n: usize) -> Result<Vec<String>> {
        let answer = client.get(&format!("/ragbits/api/agents/{name}/logs?tail={n}")).await?;
        if answer.status == reqwest::StatusCode::NOT_FOUND {
            bail!("no project named {name:?} on {}", client.remote.name);
        }
        if !answer.status.is_success() {
            bail!("logs on {}: {}: {}", client.remote.name, answer.status, answer.text());
        }
        Ok(answer.text().lines().map(str::to_owned).collect())
    }
    let mut seen = fetch(&client, name, tail).await?;
    for line in &seen {
        println!("{line}");
    }
    if !follow {
        return Ok(());
    }
    loop {
        tokio::time::sleep(std::time::Duration::from_secs(2)).await;
        let fresh = fetch(&client, name, tail.max(200)).await?;
        // The longest suffix of what we printed that is a prefix of the new tail marks where the
        // new lines begin.
        let overlap = (0..=seen.len().min(fresh.len()))
            .rev()
            .find(|&k| seen[seen.len() - k..] == fresh[..k])
            .unwrap_or(0);
        for line in &fresh[overlap..] {
            println!("{line}");
        }
        seen = fresh;
    }
}

/// `ragbits login --local`: sign in to the launcher on this host and keep the session.
///
/// The counterpart to `ragbits login <remote>`, which runs the *edge's* device-code flow. Here the
/// launcher itself holds the account (ADR 0067), so this is the same POST the console's sign-in
/// form makes, with the returned session kept in `credentials.toml` (0600) beside the remote
/// tokens. `ragbits revoke` denies the subject if the file is ever lifted.
pub async fn login_local(subject: Option<String>) -> Result<()> {
    use http_body_util::BodyExt;

    let cfg = config::load()?;
    let port = cfg.server.port;
    // Promptable, but never *only* promptable: a launcher driven by a script or a CI job has no
    // terminal to answer, and `inquire` fails there with "not a TTY" rather than anything useful.
    let subject = match subject {
        Some(subject) => subject,
        None => inquire::Text::new("Subject").prompt()?,
    };
    let password = match std::env::var(PASSWORD_ENV) {
        Ok(password) if !password.is_empty() => password,
        _ => inquire::Password::new("Password").without_confirmation().prompt()?,
    };

    crate::deployment::require(port).await?;
    let uri: hyper::Uri = format!("http://127.0.0.1:{port}/ragbits/api/login").parse()?;
    let body = serde_json::json!({ "subject": subject, "password": password });
    let request = hyper::Request::builder()
        .method(hyper::Method::POST)
        .uri(uri)
        .header(crate::deployment::HEADER, crate::deployment::id()?)
        .header(hyper::header::CONTENT_TYPE, "application/json")
        .body(axum::body::Body::from(serde_json::to_vec(&body)?))?;
    let response = proxy::http_client().request(request).await.with_context(|| {
        format!("launcher server unreachable on port {port} — run `{} up -d` first", brand::BRAND)
    })?;
    let status = response.status();
    // Read the cookie before the body: the session *is* the Set-Cookie value, and the JSON only
    // describes who signed in.
    let session = response
        .headers()
        .get_all(hyper::header::SET_COOKIE)
        .iter()
        .filter_map(|value| value.to_str().ok())
        .find_map(|value| {
            let pair = value.split(';').next()?.trim();
            let (name, session) = pair.split_once('=')?;
            // Skip the empty legacy-clear cookie the login response also sends: relying on header
            // order to pick the real one is a latent trap.
            (name == crate::admin_accounts::SESSION_COOKIE && !session.is_empty())
                .then(|| session.to_owned())
        });
    let bytes = response.into_body().collect().await?.to_bytes();
    match status {
        hyper::StatusCode::OK => {}
        hyper::StatusCode::UNAUTHORIZED => bail!("wrong subject or password"),
        hyper::StatusCode::FORBIDDEN => bail!("that console account is disabled"),
        hyper::StatusCode::TOO_MANY_REQUESTS => {
            bail!("too many failed sign-ins — wait a few minutes")
        }
        status => bail!("the launcher answered {status}: {}", String::from_utf8_lossy(&bytes)),
    }
    let Some(session) = session else {
        bail!("the launcher accepted the login but sent no session cookie");
    };
    let answer: serde_json::Value = serde_json::from_slice(&bytes).unwrap_or_default();
    remote::store_local_session(
        port,
        remote::LocalSession { session, subject: Some(subject.clone()) },
    )?;
    println!("signed in to the launcher on port {port} as {subject}");
    if answer["must_change_password"].as_bool().unwrap_or(false) {
        println!(
            "this password was set for you — change it at http://127.0.0.1:{port}/ragbits/admin \
             before anything else answers"
        );
    }
    Ok(())
}

/// Where a non-interactive `ragbits login --local` reads the password from. An environment variable
/// rather than a flag: an argument is visible in `ps` and lands in shell history.
const PASSWORD_ENV: &str = "RAGBITS_CONSOLE_PASSWORD";

/// `ragbits logout --local`: end this host's console session, then forget it.
///
/// Both halves, in that order. The launcher minted this session and holds the row; dropping only
/// the local copy would leave it live for its full 24-hour TTL, so a `credentials.toml` lifted
/// after the operator "logged out" would still administer the launcher. That is the difference
/// from `ragbits logout <remote>`, where the token is the IdP's and there is nothing local to
/// revoke.
///
/// The local entry goes whatever the launcher answers. A stopped or erroring launcher must never
/// be a reason to keep a bearer on disk — and the session it could not be told about expires on
/// its own.
pub async fn logout_local() -> Result<()> {
    let cfg = config::load()?;
    let port = cfg.server.port;
    let stored = remote::local_session(port)?;
    if let Some(session) = &stored {
        if let Err(err) = end_local_session(port, &session.session).await {
            eprintln!(
                "could not tell the launcher on port {port} to end the session ({err:#}) — \
                 forgetting it locally; it expires on its own within a day"
            );
        }
    }
    if remote::forget_local_session(port)? {
        println!("signed out of the launcher on port {port}");
    } else {
        println!("no stored console session for port {port}");
    }
    Ok(())
}

/// `POST /ragbits/api/logout` as the browser would send it: the session in the console's cookie.
/// Deliberately outside the admin gate, so a must-change or expired session still signs out.
async fn end_local_session(port: u16, session: &str) -> Result<()> {
    crate::deployment::require(port).await?;
    let uri: hyper::Uri = format!("http://127.0.0.1:{port}/ragbits/api/logout").parse()?;
    let request = hyper::Request::builder()
        .method(hyper::Method::POST)
        .uri(uri)
        .header(crate::deployment::HEADER, crate::deployment::id()?)
        .header(
            hyper::header::COOKIE,
            format!("{}={session}", crate::admin_accounts::SESSION_COOKIE),
        )
        .body(axum::body::Body::empty())?;
    let response = proxy::http_client()
        .request(request)
        .await
        .with_context(|| format!("launcher server unreachable on port {port}"))?;
    let status = response.status();
    if !status.is_success() {
        bail!("the launcher answered {status}");
    }
    Ok(())
}

/// `ragbits login [remote]`.
pub async fn login(selector: Option<&str>) -> Result<()> {
    let cfg = config::load()?;
    let remote = remote::resolve_required(&cfg, selector)?;
    remote::login(&remote).await
}

pub async fn logout(selector: Option<&str>) -> Result<()> {
    let cfg = config::load()?;
    let remote = remote::resolve_required(&cfg, selector)?;
    if remote::forget_credential(&remote)? {
        println!("logged out of {}", remote.name);
    } else {
        println!("no stored session for {}", remote.name);
    }
    Ok(())
}

pub async fn dev(name: &str, tool: Option<&str>) -> Result<()> {
    let cfg = config::load()?;
    let known = known(&cfg).await?;
    let Some(record) = known.projects.get(name) else {
        bail!("no project named {name:?}");
    };
    let tool = match tool {
        Some(raw) => {
            crate::skills::Tool::parse(raw).with_context(|| format!("unknown tool {raw:?}"))?
        }
        None => crate::skills::Tool::all()
            .into_iter()
            .find(|t| crate::coding_agent::available(*t))
            .context("no coding agent (claude/codex/pi) found on PATH — pass --tool")?,
    };
    crate::skills::install(&record.path, &record.framework, tool)?;
    crate::coding_agent::launch_interactive(
        tool,
        &record.path,
        &crate::coding_agent::kickoff_prompt(crate::scaffold::framework_display(&record.framework)),
    )
}

pub fn skills_install(path: Option<PathBuf>, tool: Option<&str>) -> Result<()> {
    let dir = match path {
        Some(path) => path,
        None => std::env::current_dir()?,
    };
    let framework = config::sniff_framework(&dir).unwrap_or_else(|| "pydantic_ai".into());
    let tools: Vec<crate::skills::Tool> = match tool {
        None | Some("all") => crate::skills::Tool::all().to_vec(),
        Some(raw) => {
            vec![crate::skills::Tool::parse(raw).with_context(|| format!("unknown tool {raw:?}"))?]
        }
    };
    for tool in tools {
        for file in crate::skills::install(&dir, &framework, tool)? {
            println!("installed {file}");
        }
    }
    Ok(())
}

// --- admin revocation ---------------------------------------------------------------------------

/// `ragbits revoke [--undo|--list] <subject>` — the break-glass control of `crate::revocation`.
///
/// Talks to the running launcher over loopback when there is one, and opens the registry directly
/// when there is not: redb admits a single process, so while the daemon holds the file the CLI
/// cannot, and an operator revoking access at 3am should not have to know which case they are in.
pub async fn revoke(subject: Option<&str>, undo: bool, list: bool) -> Result<()> {
    let cfg = config::load()?;
    if list {
        return match admin_call(&cfg, hyper::Method::GET, "/ragbits/api/revocations", None).await? {
            Some((status, body)) => print_revoked(status, &body),
            None => {
                print_subjects(crate::revocation::denied(&open_registry()?)?.into_iter().collect())
            }
        };
    }
    let subject = subject.context("a subject is required — see `ragbits revoke --list`")?;
    if undo {
        // The subject rides the body, never the path: an OIDC `sub` is opaque and often
        // URL-shaped, and a slash in it would miss the route and land in the agent proxy — whose
        // 404 would then be reported as "your launcher is too old", sending an operator to
        // restart a healthy launcher mid-incident.
        return match admin_call(
            &cfg,
            hyper::Method::DELETE,
            "/ragbits/api/revocations",
            Some(serde_json::json!({"subject": subject})),
        )
        .await?
        {
            Some((status, body)) => report(status, &body, subject, "restored", "was not revoked"),
            None => {
                let changed = crate::revocation::restore(&open_registry()?, subject)?;
                announce_local(subject, changed, "restored", "was not revoked")
            }
        };
    }
    match admin_call(
        &cfg,
        hyper::Method::POST,
        "/ragbits/api/revocations",
        Some(serde_json::json!({"subject": subject})),
    )
    .await?
    {
        Some((status, body)) => report(status, &body, subject, "revoked", "was already revoked"),
        None => {
            let changed = crate::revocation::revoke(&open_registry()?, subject)?;
            announce_local(subject, changed, "revoked", "was already revoked")
        }
    }
}

/// The offline branch, which names where the write landed.
///
/// `admin_call` only ever dials `127.0.0.1:<config port>` and reports a connect error the same way
/// it reports "no launcher": as `None`. On a laptop pointed at a remote launcher, or when the
/// running one is bound to a port `config.toml` no longer names, a bare "revoked" would be a lie
/// about the launcher the operator cares about. Say which registry changed and let them judge.
fn announce_local(subject: &str, changed: bool, did: &str, already: &str) -> Result<()> {
    announce(subject, changed, did, already);
    if changed {
        println!(
            "(no launcher answered on 127.0.0.1 — wrote {} directly. A launcher running \
             elsewhere, or on another port, is unaffected.)",
            crate::registry::path()?.display()
        );
    }
    Ok(())
}

fn open_registry() -> Result<crate::registry::Registry> {
    crate::registry::Registry::open_existing()?
        .context("this launcher has no registry yet — nothing has ever run here")
}

fn announce(subject: &str, changed: bool, did: &str, already: &str) {
    if changed {
        println!("{subject} {did}.");
        if did == "revoked" {
            println!(
                "Their sessions stop working immediately. Deprovision them at the identity \
                 provider too — this only binds to launchers that read this registry."
            );
        }
    } else {
        println!("{subject} {already}; nothing changed.");
    }
}

fn report(
    status: hyper::StatusCode,
    body: &[u8],
    subject: &str,
    did: &str,
    already: &str,
) -> Result<()> {
    if !status.is_success() {
        return Err(launcher_refused(status, body));
    }
    // Not `unwrap_or_default()`: a 2xx whose body will not parse would then read as
    // `changed: false` and print "was already revoked" for a revocation that did happen — telling
    // the operator the opposite of the truth, during the one operation where that matters.
    let answer: serde_json::Value =
        serde_json::from_slice(body).context("parsing the launcher's answer")?;
    let changed = answer["changed"]
        .as_bool()
        .context("the launcher's answer did not say whether anything changed")?;
    announce(subject, changed, did, already);
    Ok(())
}

/// A running launcher that has never heard of these routes is an old binary, not a broken call —
/// and saying "404" alone sends an operator hunting for a typo during an incident.
fn launcher_refused(status: hyper::StatusCode, body: &[u8]) -> anyhow::Error {
    if status == hyper::StatusCode::NOT_FOUND {
        return anyhow::anyhow!(
            "the running launcher has no revocation API — it predates this command. Restart it \
             with a build that has `{} revoke`, or stop it and run this again to write the \
             registry directly.",
            brand::BRAND
        );
    }
    anyhow::anyhow!("the launcher answered {status}: {}", String::from_utf8_lossy(body).trim())
}

fn print_revoked(status: hyper::StatusCode, body: &[u8]) -> Result<()> {
    if !status.is_success() {
        return Err(launcher_refused(status, body));
    }
    let answer: serde_json::Value =
        serde_json::from_slice(body).context("parsing the launcher's answer")?;
    let subjects = answer["revoked"]
        .as_array()
        .map(|values| {
            values.iter().filter_map(|v| v.as_str().map(str::to_owned)).collect::<Vec<_>>()
        })
        .unwrap_or_default();
    print_subjects(subjects)
}

fn print_subjects(subjects: Vec<String>) -> Result<()> {
    if subjects.is_empty() {
        println!("nobody is revoked on this launcher.");
        return Ok(());
    }
    println!("revoked on this launcher:");
    for subject in subjects {
        println!("  {subject}");
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A flat flag has to be able to describe a nested spec, or the provider's half could only ever
    /// be one level deep — which `resources: {cpu}` and `secrets: [{name, ref}]` already are not.
    #[test]
    fn set_builds_nested_json_and_keeps_types() {
        let mut config = serde_json::json!({});
        for assignment in [
            "path=examples/travel",
            "port=8100",
            "uds=true",
            r#"command=["uv","run","server.py"]"#,
            "resources.cpu=500m",
            "resources.memory=2Gi",
        ] {
            apply_set(&mut config, assignment).unwrap();
        }
        assert_eq!(
            config,
            serde_json::json!({
                "path": "examples/travel",
                "port": 8100,
                "uds": true,
                "command": ["uv", "run", "server.py"],
                "resources": { "cpu": "500m", "memory": "2Gi" },
            })
        );
        assert!(apply_set(&mut config, "nokeyvalue").is_err());
    }
}
