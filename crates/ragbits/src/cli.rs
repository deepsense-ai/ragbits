//! CLI subcommands. `start`/`stop` act through the running server's admin API (the server owns
//! the process handles); `list`/`logs` work directly off the registry and log files so they are
//! useful whether or not `up` is running.

use std::io::{Seek, SeekFrom};
use std::path::PathBuf;

use anyhow::{bail, Context, Result};
use clap::{Args, Parser, Subcommand};

use crate::config::{self, agent_log_path};
use crate::provider::Timeouts;
use crate::remote::{self, Remote, RemoteClient};
use crate::{brand, proxy, upstream};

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
    /// Log in to a remote launcher (OAuth device-code flow at its edge); tokens land in
    /// credentials.toml.
    Login {
        /// A `[remotes.<name>]` entry or a URL; default: $RAGBITS_REMOTE, then `default_remote`.
        remote: Option<String>,
    },
    /// Forget the stored tokens for a remote launcher.
    Logout { remote: Option<String> },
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

/// `--remote [NAME|URL]` on every command that talks to a launcher (@nb/adr/0034). Absent: local —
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
    /// Upload this directory as the build context (tarred, honouring its .dockerignore) — only
    /// with --remote, and only to a launcher whose provider builds images.
    #[arg(long, value_name = "DIR", requires = "remote", conflicts_with = "image")]
    pub context: Option<PathBuf>,
    /// Register a pre-built image instead of a source to build: `source = {kind: "image", ref}`
    /// in the provider's half (ADR 0034). A tag is accepted; the launcher's provider resolves and
    /// records only its digest. Only with --remote; the CLI hands over the reference and never
    /// builds or pushes. With an image source you own the build: it is never rebuilt.
    #[arg(long, value_name = "REF", requires = "remote")]
    pub image: Option<String>,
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
/// (@nb/adr/0025). Narrowly a *connect* failure: a request that reaches a launcher and then fails is
/// an error, not an absent launcher, and treating it as one would send a caller off to write a
/// declaration the launcher will not see.
async fn admin_call(
    cfg: &config::Config,
    method: hyper::Method,
    path: &str,
    body: Option<serde_json::Value>,
) -> Result<Option<(hyper::StatusCode, Vec<u8>)>> {
    use http_body_util::BodyExt;

    let uri: hyper::Uri = format!("http://127.0.0.1:{}{path}", cfg.server.port).parse()?;
    let builder = hyper::Request::builder().method(method).uri(uri);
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
    Ok(Some((status, bytes)))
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
    let mut spec = args.add.into_spec()?;
    if let Some(reference) = &args.image {
        // Over whatever --spec/--set said: the flag *is* the source.
        spec.config["source"] = serde_json::json!({ "kind": "image", "ref": reference });
    }
    let mut body = serde_json::to_value(spec)?;
    body["start"] = serde_json::Value::Bool(!args.no_start);
    if let Some(remote) = remote {
        return submit_remote(remote, body, args.context).await;
    }
    if args.context.is_some() || args.image.is_some() {
        bail!(
            "--context and --image only apply with --remote: a local launcher runs the project \
             from its path"
        );
    }
    let client = proxy::http_client();
    let uri: hyper::Uri =
        format!("http://127.0.0.1:{}/ragbits/api/agents", cfg.server.port).parse()?;
    let request = hyper::Request::builder()
        .method(hyper::Method::POST)
        .uri(uri)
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

/// `ragbits submit --remote`: the same route through the edge, as JSON — or, with `--context`, as a
/// multipart upload of the spec plus the tarred context, preflighted against what the launcher
/// advertises (its provider must build, and a size cap when it states one).
async fn submit_remote(
    remote: Remote,
    body: serde_json::Value,
    context: Option<PathBuf>,
) -> Result<()> {
    let client = RemoteClient::open(remote)?;
    let answer = match context {
        None => client.post_json("/ragbits/api/agents", &body).await?,
        Some(dir) => {
            let provider = client.get("/ragbits/api/provider").await?;
            if !provider.status.is_success() {
                bail!(
                    "{}: the launcher answered {} for its provider",
                    client.remote.name,
                    provider.status
                );
            }
            let provider = provider.json()?;
            if provider["capabilities"]["build"] != serde_json::Value::Bool(true) {
                bail!(
                    "{} runs the {} provider, which does not build images — there is nothing to \
                     upload a context to; submit a spec that names a path on its host instead",
                    client.remote.name,
                    provider["info"]["name"].as_str().unwrap_or("?")
                );
            }
            let archive = remote::pack_context(&dir)?;
            if let Some(cap) = provider["context_upload"]["max_bytes"].as_u64() {
                if archive.len() as u64 > cap {
                    bail!(
                        "the context is {} bytes compressed, over {}'s cap of {cap} — tighten its \
                         .dockerignore",
                        archive.len(),
                        client.remote.name
                    );
                }
            }
            println!("uploading {} bytes of build context…", archive.len());
            let spec = serde_json::to_string(&body)?;
            client
                .send("/ragbits/api/agents", move |http, url| {
                    let form = reqwest::multipart::Form::new()
                        .part(
                            "spec",
                            reqwest::multipart::Part::text(spec.clone())
                                .mime_str("application/json")
                                .expect("static mime"),
                        )
                        .part(
                            "context",
                            reqwest::multipart::Part::bytes(archive.clone())
                                .file_name("context.tar.gz")
                                .mime_str("application/gzip")
                                .expect("static mime"),
                        );
                    http.post(url).multipart(form)
                })
                .await?
        }
    };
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
    // (@nb/adr/0031), and reporting a removal that did not happen would be worse than refusing.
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
    let client = proxy::http_client();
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
        // Direct health probe — accurate whether or not the launcher server is running. The
        // loopback budget is hard-coded because the CLI holds no provider to ask, and dialling a
        // project from here only works for one anyway (@nb/task/0082).
        let state =
            if upstream::probe_health(&client, &record.upstream(), Timeouts::LOOPBACK.health).await
            {
                "healthy"
            } else {
                "down"
            };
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
    let request = hyper::Request::builder()
        .method(hyper::Method::POST)
        .uri(uri)
        .body(axum::body::Body::empty())?;
    let response = client.request(request).await.with_context(|| {
        format!(
            "launcher server unreachable on port {} — run `{} up` first",
            cfg.server.port,
            brand::BRAND
        )
    })?;
    if response.status() == hyper::StatusCode::NOT_FOUND {
        bail!("no project named {name:?}");
    }
    if !response.status().is_success() {
        bail!("{action} {name}: server answered {}", response.status());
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
