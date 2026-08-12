//! CLI subcommands. `start`/`stop` act through the running server's admin API (the server owns
//! the process handles); `list`/`logs` work directly off the registry and log files so they are
//! useful whether or not `up` is running.

use std::io::{Seek, SeekFrom};
use std::path::PathBuf;

use anyhow::{bail, Context, Result};
use clap::{Args, Parser, Subcommand};

use crate::config::{self, agent_log_path};
use crate::{brand, proxy, supervisor};

#[derive(Parser)]
#[command(name = brand::BRAND, version, about = "Register, supervise, and proxy AG-UI agent servers")]
pub struct Cli {
    #[command(subcommand)]
    pub command: Option<Command>,
}

#[derive(Subcommand)]
pub enum Command {
    /// Start the launcher server and every autostart agent (default when configured).
    Up {
        /// Detach and run in the background (stop with `down`; logs land in the state dir).
        #[arg(short, long)]
        daemon: bool,
    },
    /// Stop a daemonized launcher server (and every agent it supervises).
    Down,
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
    /// Register an agent (an existing project directory).
    Add(AddArgs),
    /// Submit an agent to the running server: register it there and start it immediately.
    Submit(SubmitArgs),
    /// Registered agents and their live state.
    List,
    /// Remove an agent from the registry (does not touch its files).
    Remove { name: String },
    /// Start one agent (needs a running `up` server).
    Start { name: String },
    /// Stop one agent (needs a running `up` server).
    Stop { name: String },
    /// Print (or follow) one agent's log.
    Logs {
        name: String,
        #[arg(short, long)]
        follow: bool,
        #[arg(long, default_value_t = 200)]
        tail: usize,
    },
}

#[derive(Args)]
pub struct AddArgs {
    #[arg(long)]
    pub name: String,
    #[arg(long)]
    pub path: PathBuf,
    /// Framework id (pydantic_ai | claude_agent | openai_agents). Sniffed from pyproject.toml
    /// when omitted.
    #[arg(long)]
    pub framework: Option<String>,
    /// Command that starts the agent server (default: uv run server.py).
    #[arg(long)]
    pub command: Option<String>,
    /// Port for the agent server (default: allocated).
    #[arg(long)]
    pub port: Option<u16>,
    /// Talk to the agent over a unix socket instead of TCP (same-host only), at the default
    /// per-agent path under the state dir.
    #[arg(long)]
    pub uds: bool,
    /// Explicit unix socket path (implies --uds).
    #[arg(long)]
    pub socket: Option<PathBuf>,
    #[arg(long, default_value_t = true)]
    pub autostart: bool,
    /// Env file relative to the project dir, merged over the environment.
    #[arg(long)]
    pub env_file: Option<String>,
    /// Domain of its own (e.g. support.acme.com); default is the launcher path route /<name>/.
    #[arg(long)]
    pub domain: Option<String>,
}

#[derive(Args)]
pub struct SubmitArgs {
    #[command(flatten)]
    pub add: AddArgs,
    /// Register with the server but don't start the agent.
    #[arg(long)]
    pub no_start: bool,
}

impl AddArgs {
    fn into_spec(self) -> config::AgentSpec {
        config::AgentSpec {
            name: self.name,
            path: self.path,
            framework: self.framework,
            command: self.command.map(|raw| raw.split_whitespace().map(str::to_string).collect()),
            port: self.port,
            socket: self.socket,
            uds: self.uds,
            autostart: self.autostart,
            env_file: self.env_file,
            domain: self.domain,
        }
    }
}

pub fn add(args: AddArgs) -> Result<()> {
    let mut cfg = config::load()?;
    let (name, record) = config::resolve_record(&cfg, args.into_spec())?;
    let upstream = record.upstream();
    cfg.agents.insert(name.clone(), record);
    config::save(&cfg)?;
    println!("registered {name:?} on {upstream} — `{} up` serves it", brand::BRAND);
    Ok(())
}

/// Submit an agent to the running server (`POST /ragbits/api/agents`): the server registers it in
/// its live registry, persists the registry file, and starts it — no restart, which is the whole
/// point of running the launcher as a daemon.
pub async fn submit(args: SubmitArgs) -> Result<()> {
    use http_body_util::BodyExt;

    let cfg = config::load()?;
    let mut body = serde_json::to_value(args.add.into_spec())?;
    body["start"] = serde_json::Value::Bool(!args.no_start);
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

pub fn remove(name: &str) -> Result<()> {
    let mut cfg = config::load()?;
    if cfg.agents.remove(name).is_none() {
        bail!("no agent named {name:?}");
    }
    config::save(&cfg)?;
    println!("removed {name:?} from the registry (files untouched)");
    Ok(())
}

pub async fn list() -> Result<()> {
    let cfg = config::load()?;
    if cfg.agents.is_empty() {
        println!("no agents registered — `{} add --name <n> --path <dir>`", brand::BRAND);
        return Ok(());
    }
    let client = proxy::http_client();
    println!("{:<20} {:<15} {:<6} {:<9} {:<40} path", "NAME", "FRAMEWORK", "PORT", "STATE", "URL");
    for (name, record) in &cfg.agents {
        // Direct health probe — accurate whether or not the launcher server is running.
        let state = if supervisor::probe_health(&client, &record.upstream()).await {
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

/// POST the running server's admin API; a clear error when `up` isn't running.
pub async fn server_action(name: &str, action: &str) -> Result<()> {
    let cfg = config::load()?;
    if !cfg.agents.contains_key(name) {
        bail!("no agent named {name:?}");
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
    if !response.status().is_success() {
        bail!("{action} {name}: server answered {}", response.status());
    }
    println!("{action} {name}: ok");
    Ok(())
}

pub async fn logs(name: &str, follow: bool, tail: usize) -> Result<()> {
    let cfg = config::load()?;
    if !cfg.agents.contains_key(name) {
        bail!("no agent named {name:?}");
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

pub fn dev(name: &str, tool: Option<&str>) -> Result<()> {
    let cfg = config::load()?;
    let Some(record) = cfg.agents.get(name) else {
        bail!("no agent named {name:?}");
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
