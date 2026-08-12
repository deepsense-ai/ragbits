//! Launcher configuration: the agent registry in `config.toml`, plus the state dir for logs.
//!
//! Global by design — the launcher's job is "all my agents on this machine", and a registered
//! agent lives in an arbitrary directory. `RAGBITS_HOME` overrides both roots (repo-local dev).

use std::fs;
use std::net::{IpAddr, Ipv4Addr};
use std::path::{Path, PathBuf};

use anyhow::{bail, Context, Result};
use serde::{Deserialize, Serialize};

use crate::brand;

pub const DEFAULT_SERVER_PORT: u16 = 8000;
/// Agent ports are allocated sequentially from here at registration time.
pub const FIRST_AGENT_PORT: u16 = 8101;

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct Config {
    #[serde(default)]
    pub server: ServerConfig,
    /// Keyed by agent name (also the reverse-proxy route segment).
    #[serde(default)]
    pub agents: std::collections::BTreeMap<String, AgentRecord>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ServerConfig {
    #[serde(default = "default_bind")]
    pub bind: IpAddr,
    #[serde(default = "default_server_port")]
    pub port: u16,
    /// Browser-visible launcher origin (for example `https://ragbits.example.com`). Required by
    /// remote deployments so project links and OAuth callbacks do not point at loopback.
    #[serde(default)]
    pub public_url: Option<String>,
    /// Authentication for the operator console. Omit only for loopback-only local development.
    #[serde(default)]
    pub admin_auth: Option<AdminAuthConfig>,
}

/// A launcher-auth plugin declaration. `proxy_headers` is the first provider: an ingress,
/// oauth2-proxy, or Auth0 sidecar performs login and injects the asserted identity.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AdminAuthConfig {
    pub plugin: String,
    #[serde(default = "default_user_header")]
    pub user_header: String,
    #[serde(default = "default_name_header")]
    pub name_header: String,
    #[serde(default = "default_roles_header")]
    pub roles_header: String,
    #[serde(default = "default_admin_role")]
    pub admin_role: String,
    /// Peers allowed to assert identity headers. Always explicit: a remotely supplied header is
    /// not an identity unless it came from the deployment's authenticating proxy.
    pub trusted_proxies: Vec<ipnet::IpNet>,
}

impl AdminAuthConfig {
    pub fn validate(&self) -> Result<()> {
        if self.plugin != "proxy_headers" {
            bail!("unknown server.admin_auth plugin {:?}; available: proxy_headers", self.plugin);
        }
        if self.trusted_proxies.is_empty() {
            bail!("server.admin_auth.trusted_proxies must name at least one proxy network");
        }
        Ok(())
    }
}

impl Default for ServerConfig {
    fn default() -> Self {
        Self { bind: default_bind(), port: DEFAULT_SERVER_PORT, public_url: None, admin_auth: None }
    }
}

fn default_bind() -> IpAddr {
    IpAddr::V4(Ipv4Addr::LOCALHOST)
}

fn default_user_header() -> String {
    "x-auth-request-email".into()
}
fn default_name_header() -> String {
    "x-auth-request-user".into()
}
fn default_roles_header() -> String {
    "x-ragbits-roles".into()
}
fn default_admin_role() -> String {
    "admin".into()
}

fn default_server_port() -> u16 {
    DEFAULT_SERVER_PORT
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AgentRecord {
    /// Project root the agent's command runs in.
    pub path: PathBuf,
    /// Framework id, matching the Python side's adapter entry points
    /// (`pydantic_ai` | `claude_agent` | `openai_agents` | ...).
    pub framework: String,
    /// Command that starts the agent's own AG-UI server; defaults to `uv run server.py`.
    #[serde(default = "default_command")]
    pub command: Vec<String>,
    /// The port the agent server listens on. Written into the registry (no silent reallocation)
    /// and handed to the process as the PORT env var.
    pub port: u16,
    /// Unix socket the agent server listens on instead of the port (same-host transport only).
    /// When set, the launcher dials this socket and hands it down as AGUI_UDS; the port stays
    /// reserved in the registry so the record can drop back to TCP by clearing this field.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub socket: Option<PathBuf>,
    #[serde(default = "default_true")]
    pub autostart: bool,
    /// Optional env file (relative to `path`) merged over the inherited environment.
    #[serde(default)]
    pub env_file: Option<String>,
    /// Optional domain of its own (e.g. `support.acme.com`). When unset, the agent is reached
    /// at the launcher's path route `/{name}/`.
    #[serde(default)]
    pub domain: Option<String>,
    /// Explicit deployment revisions with per-revision replicas and traffic weights. Empty means
    /// today's single implicit revision: one process on `port`, all traffic. `skip_serializing_if`
    /// keeps the field out of every existing config.toml that never asked for revisions.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub revisions: Vec<RevisionRecord>,
}

/// One deployment revision of an agent: a traffic weight for cohort assignment and a replica
/// count, each replica its own process with its own port and its own state directory (the
/// embedded database admits exactly one owning process — see @nb/adr/0025 — so replicas never
/// share a file, and cohort-sticky routing is what keeps a user's data reachable).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RevisionRecord {
    /// Revision id, same charset as agent names (it becomes a file name and an instance id).
    pub id: String,
    /// Relative traffic weight for new cohort assignment. `0` keeps the revision running but
    /// assigns it no cohorts — the drain state of a rollout.
    #[serde(default = "default_weight")]
    pub weight: u32,
    #[serde(default = "default_replicas")]
    pub replicas: u16,
    /// Per-replica ports. Allocated and persisted at boot (no silent reallocation), exactly like
    /// `AgentRecord.port`; operators may also pin them by hand.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub ports: Vec<u16>,
    /// Overrides for the revision's code and startup; unset fields inherit the agent record.
    /// `path` is what makes an A/B of two checkouts possible.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub path: Option<PathBuf>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub command: Option<Vec<String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub env_file: Option<String>,
}

fn default_weight() -> u32 {
    1
}

fn default_replicas() -> u16 {
    1
}

impl AgentRecord {
    /// Where the launcher dials this agent: the unix socket when configured, else loopback TCP.
    pub fn upstream(&self) -> crate::upstream::Upstream {
        match &self.socket {
            Some(path) => crate::upstream::Upstream::Unix(path.clone()),
            None => crate::upstream::Upstream::Tcp(self.port),
        }
    }
}

fn default_command() -> Vec<String> {
    vec!["uv".into(), "run".into(), "server.py".into()]
}

fn default_true() -> bool {
    true
}

/// A registration request before resolution: what `add`/`submit` accept, with every optional
/// field still optional. One shape for both entry points — the CLI's offline `add` and the
/// running server's `POST /ragbits/api/agents` — so they cannot drift in how defaults are filled.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AgentSpec {
    pub name: String,
    pub path: PathBuf,
    #[serde(default)]
    pub framework: Option<String>,
    #[serde(default)]
    pub command: Option<Vec<String>>,
    #[serde(default)]
    pub port: Option<u16>,
    /// Explicit unix socket path for the agent server (implies the unix-socket transport).
    #[serde(default)]
    pub socket: Option<PathBuf>,
    /// Use the unix-socket transport at the default per-agent path (same-host only).
    #[serde(default)]
    pub uds: bool,
    #[serde(default = "default_true")]
    pub autostart: bool,
    #[serde(default)]
    pub env_file: Option<String>,
    #[serde(default)]
    pub domain: Option<String>,
}

/// Resolve a spec into a registry record against the current config: validate the name and path,
/// sniff the framework and allocate a port when unspecified, refuse duplicates.
pub fn resolve_record(config: &Config, spec: AgentSpec) -> Result<(String, AgentRecord)> {
    validate_name(&spec.name)?;
    if config.agents.contains_key(&spec.name) {
        bail!("agent {:?} is already registered", spec.name);
    }
    let path = spec
        .path
        .canonicalize()
        .with_context(|| format!("agent path {} does not exist", spec.path.display()))?;
    if !path.join("server.py").exists() && spec.command.is_none() {
        bail!(
            "{} has no server.py — pass a command if the agent starts differently",
            path.display()
        );
    }
    let framework = match spec.framework {
        Some(framework) => framework,
        None => sniff_framework(&path).with_context(|| {
            format!(
                "cannot sniff the framework from {}/pyproject.toml — pass a framework",
                path.display()
            )
        })?,
    };
    let port = match spec.port {
        Some(port) => port,
        None => allocate_port(config)?,
    };
    let socket = match (spec.socket, spec.uds) {
        (Some(path), _) => Some(path),
        (None, true) => Some(agent_socket_path(&spec.name)?),
        (None, false) => None,
    };
    if let Some(path) = &socket {
        validate_socket_path(path)?;
    }
    let record = AgentRecord {
        path,
        framework,
        command: spec.command.unwrap_or_else(default_command),
        port,
        socket,
        autostart: spec.autostart,
        env_file: spec.env_file,
        domain: spec.domain,
        // Registration always creates the implicit single revision; revisions are declared by
        // editing the record in config.toml afterwards.
        revisions: Vec::new(),
    };
    Ok((spec.name, record))
}

/// The address users chat with an agent at: its own domain when configured, otherwise the
/// launcher's path route — never the upstream port, which is an internal detail.
pub fn chat_url_at(
    name: &str,
    record: &AgentRecord,
    server_port: u16,
    public_url: Option<&str>,
) -> String {
    match &record.domain {
        Some(domain) => format!("http://{domain}/"),
        None => match public_url {
            Some(origin) => format!("{}/{name}/", origin.trim_end_matches('/')),
            None => format!("http://127.0.0.1:{server_port}/{name}/"),
        },
    }
}

/// Route-segment-safe agent names: they appear in URLs and file names.
pub fn validate_name(name: &str) -> Result<()> {
    if name.is_empty()
        || !name.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-')
    {
        bail!("agent name {name:?} must match [a-z0-9-]+ (it is a URL segment and a file name)");
    }
    Ok(())
}

/// The launcher's home: `$RAGBITS_HOME`, or the XDG config dir.
pub fn home_dir() -> Result<PathBuf> {
    if let Ok(home) = std::env::var(brand::ENV_HOME) {
        return Ok(PathBuf::from(home));
    }
    let dirs = directories::ProjectDirs::from("", "", brand::BRAND)
        .context("cannot resolve a config directory (no HOME?)")?;
    Ok(dirs.config_dir().to_path_buf())
}

pub fn config_path() -> Result<PathBuf> {
    Ok(home_dir()?.join("config.toml"))
}

/// Where per-agent logs land (`state/agents/<name>.log` under the home).
pub fn agent_log_path(name: &str) -> Result<PathBuf> {
    Ok(home_dir()?.join("state").join("agents").join(format!("{name}.log")))
}

/// Per-agent state directory (`state/agents/<name>/` under the home) — exported to the agent
/// server as `RAGBITS_STATE_DIR`; its embedded database file lives inside.
pub fn agent_state_dir(name: &str) -> Result<PathBuf> {
    Ok(home_dir()?.join("state").join("agents").join(name))
}

/// Default unix socket for an agent (`state/agents/<name>.sock` under the home).
pub fn agent_socket_path(name: &str) -> Result<PathBuf> {
    Ok(home_dir()?.join("state").join("agents").join(format!("{name}.sock")))
}

/// Refuse unusable socket paths at registration time, not with an obscure bind error at spawn.
/// The kernel's `sun_path` tops out around 108 bytes; stay under it with margin.
fn validate_socket_path(path: &Path) -> Result<()> {
    if !path.is_absolute() {
        bail!(
            "socket path {} must be absolute — the launcher and the agent resolve it from \
             different working directories",
            path.display()
        );
    }
    if path.as_os_str().len() > 100 {
        bail!(
            "socket path {} is too long for a unix socket (kernel limit ~108 bytes) — pass a \
             shorter --socket path",
            path.display()
        );
    }
    Ok(())
}

pub fn load() -> Result<Config> {
    let path = config_path()?;
    if !path.exists() {
        return Ok(Config::default());
    }
    let raw = fs::read_to_string(&path).with_context(|| format!("reading {}", path.display()))?;
    let config: Config =
        toml::from_str(&raw).with_context(|| format!("parsing {}", path.display()))?;
    if !config.server.bind.is_loopback() {
        if config.server.admin_auth.is_none() {
            bail!("a non-loopback server.bind requires server.admin_auth");
        }
        if config.server.public_url.is_none() {
            bail!("a non-loopback server.bind requires server.public_url");
        }
    }
    if let Some(auth) = &config.server.admin_auth {
        auth.validate()?;
    }
    validate_revisions(&config)?;
    Ok(config)
}

/// Refuse revision configurations that cannot route or would collide on disk. Checked at load,
/// so a bad hand-edit fails the next `ragbits` invocation with a message, not a spawn later.
pub fn validate_revisions(config: &Config) -> Result<()> {
    for (name, record) in &config.agents {
        if record.revisions.is_empty() {
            continue;
        }
        if record.socket.is_some() {
            bail!(
                "agent {name:?}: revisions require TCP upstreams — clear `socket` \
                 (each replica needs its own address)"
            );
        }
        let mut seen = std::collections::BTreeSet::new();
        for revision in &record.revisions {
            validate_name(&revision.id)
                .with_context(|| format!("agent {name:?} revision id {:?}", revision.id))?;
            if !seen.insert(revision.id.as_str()) {
                bail!("agent {name:?} declares revision {:?} twice", revision.id);
            }
            if revision.replicas == 0 {
                bail!("agent {name:?} revision {:?} has replicas = 0", revision.id);
            }
            // An instance id doubles as a supervisor key and a state-dir name; another agent
            // registered under that exact string would share both.
            for replica in 0..revision.replicas {
                let id = instance_id(name, &revision.id, replica);
                if config.agents.contains_key(&id) {
                    bail!(
                        "agent {name:?} revision {:?} collides with registered agent {id:?}",
                        revision.id
                    );
                }
            }
        }
        if record.revisions.iter().all(|r| r.weight == 0) {
            bail!("agent {name:?}: every revision has weight 0 — no cohort can be assigned");
        }
    }
    Ok(())
}

/// Stable id of one running instance: the agent itself for the implicit single revision, else
/// `{agent}--{revision}-{replica}`. It keys the supervisor's children and names the instance's
/// log file and state directory, so legacy agents keep their exact paths.
pub fn instance_id(agent: &str, revision: &str, replica: u16) -> String {
    format!("{agent}--{revision}-{replica}")
}

/// Give every revision replica a persisted port, mirroring `AgentRecord.port`'s "written into
/// the registry, no silent reallocation" rule. Returns whether the config changed (caller saves).
pub fn ensure_revision_ports(config: &mut Config) -> Result<bool> {
    let mut changed = false;
    let names: Vec<String> = config.agents.keys().cloned().collect();
    for name in names {
        for index in 0..config.agents[&name].revisions.len() {
            loop {
                let revision = &config.agents[&name].revisions[index];
                if revision.ports.len() >= revision.replicas as usize {
                    break;
                }
                let port = allocate_port(config)?;
                config.agents.get_mut(&name).expect("iterating existing keys").revisions[index]
                    .ports
                    .push(port);
                changed = true;
            }
        }
    }
    Ok(changed)
}

pub fn save(config: &Config) -> Result<()> {
    let path = config_path()?;
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    let raw = toml::to_string_pretty(config)?;
    fs::write(&path, raw).with_context(|| format!("writing {}", path.display()))?;
    Ok(())
}

/// Next free agent port: one past the highest registered (including every revision replica
/// port), probed for bindability.
pub fn allocate_port(config: &Config) -> Result<u16> {
    let first = config
        .agents
        .values()
        .flat_map(|a| {
            std::iter::once(a.port).chain(a.revisions.iter().flat_map(|r| r.ports.iter().copied()))
        })
        .max()
        .map_or(FIRST_AGENT_PORT, |p| p.max(FIRST_AGENT_PORT - 1) + 1);
    for candidate in first..first + 200 {
        if std::net::TcpListener::bind(("127.0.0.1", candidate)).is_ok() {
            return Ok(candidate);
        }
    }
    bail!("no free agent port found starting at {FIRST_AGENT_PORT}");
}

/// Sniff an existing project dir: does it look like a ragbits agent, and which framework?
/// Checks the project's dependency declarations first, then how server.py registers its agent —
/// workspace-member examples have no pyproject of their own.
pub fn sniff_framework(path: &Path) -> Option<String> {
    let pyproject = fs::read_to_string(path.join("pyproject.toml")).unwrap_or_default();
    let server = fs::read_to_string(path.join("server.py")).unwrap_or_default();
    for (needles, framework) in [
        (["rb2-adapters-pydantic", "pydantic_ai"].as_slice(), "pydantic_ai"),
        (["rb2-adapters-claude", "claude_agent"].as_slice(), "claude_agent"),
        (["rb2-adapters-openai", "openai_agents"].as_slice(), "openai_agents"),
        // ragbits v1 apps: the adapter shipped without an entry here, so `ragbits add` refused to
        // register one ("cannot sniff the framework") even though serving it works fine.
        (["rb2-adapters-ragbits", "ragbits"].as_slice(), "ragbits"),
    ] {
        if needles.iter().any(|n| pyproject.contains(n) || server.contains(n)) {
            return Some(framework.to_string());
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    fn record_on_port(port: u16, domain: Option<String>) -> AgentRecord {
        AgentRecord {
            path: PathBuf::from("/tmp/x"),
            framework: "pydantic_ai".into(),
            command: vec!["true".into()],
            port,
            socket: None,
            autostart: true,
            env_file: None,
            domain,
            revisions: Vec::new(),
        }
    }

    /// The supervisor exports this (trailing slash trimmed) as each agent's `BASE_URL`, and an agent
    /// builds its OAuth2 redirect_uri and scopes its session cookie from it. A trailing slash would
    /// make the redirect `//api/auth/callback/google` — a different string to the provider than the
    /// one registered, i.e. `redirect_uri_mismatch`.
    #[test]
    fn chat_url_is_the_proxied_agent_prefix() {
        let record = record_on_port(8102, None);

        assert_eq!(
            chat_url_at("trip-concierge", &record, 8000, None),
            "http://127.0.0.1:8000/trip-concierge/"
        );
        assert_eq!(
            chat_url_at("trip-concierge", &record, 8000, None).trim_end_matches('/'),
            "http://127.0.0.1:8000/trip-concierge"
        );
    }

    #[test]
    fn a_domain_backed_agent_keeps_its_own_origin() {
        let record = record_on_port(8102, Some("chat.example.com".into()));

        assert_eq!(
            chat_url_at("x", &record, 8000, None).trim_end_matches('/'),
            "http://chat.example.com"
        );
    }

    /// Configs round-trip through `save` on every submission, so a record that never asked for
    /// revisions must serialize without the field — otherwise every user's config.toml grows a
    /// `revisions = []` line on the next write.
    #[test]
    fn a_legacy_record_serializes_without_a_revisions_key() {
        let mut config = Config::default();
        config.agents.insert("travel".into(), record_on_port(8101, None));
        let raw = toml::to_string_pretty(&config).unwrap();
        assert!(!raw.contains("revisions"), "unexpected revisions key in:\n{raw}");
        let parsed: Config = toml::from_str(&raw).unwrap();
        assert!(parsed.agents["travel"].revisions.is_empty());
    }

    #[test]
    fn a_revisions_config_parses_with_weights_and_ports() {
        let raw = r#"
            [agents.travel]
            path = "/tmp/x"
            framework = "pydantic_ai"
            port = 8101

            [[agents.travel.revisions]]
            id = "stable"
            weight = 9
            replicas = 2
            ports = [8201, 8202]

            [[agents.travel.revisions]]
            id = "canary"
            path = "/tmp/x-canary"
        "#;
        let config: Config = toml::from_str(raw).unwrap();
        let revisions = &config.agents["travel"].revisions;
        assert_eq!(revisions[0].ports, vec![8201, 8202]);
        assert_eq!((revisions[1].weight, revisions[1].replicas), (1, 1)); // the defaults
        assert!(validate_revisions(&config).is_ok());
    }

    #[test]
    fn unroutable_revision_configs_are_refused() {
        let with = |revisions: Vec<RevisionRecord>| {
            let mut config = Config::default();
            let mut record = record_on_port(8101, None);
            record.revisions = revisions;
            config.agents.insert("travel".into(), record);
            config
        };
        let revision = |id: &str, weight: u32| RevisionRecord {
            id: id.into(),
            weight,
            replicas: 1,
            ports: Vec::new(),
            path: None,
            command: None,
            env_file: None,
        };

        let duplicate = with(vec![revision("v1", 1), revision("v1", 1)]);
        assert!(validate_revisions(&duplicate).unwrap_err().to_string().contains("twice"));

        let all_zero = with(vec![revision("v1", 0), revision("v2", 0)]);
        assert!(validate_revisions(&all_zero).unwrap_err().to_string().contains("weight 0"));

        let mut on_socket = with(vec![revision("v1", 1)]);
        on_socket.agents.get_mut("travel").unwrap().socket = Some(PathBuf::from("/tmp/x.sock"));
        assert!(validate_revisions(&on_socket).unwrap_err().to_string().contains("TCP"));
    }

    /// Boot gives every replica a persisted port past the highest registered one, and a second
    /// boot allocates nothing — the "no silent reallocation" rule extended to revisions.
    #[test]
    fn revision_replicas_get_persisted_ports_once() {
        let mut config = Config::default();
        let mut record = record_on_port(8101, None);
        record.revisions = vec![RevisionRecord {
            id: "v1".into(),
            weight: 1,
            replicas: 2,
            ports: Vec::new(),
            path: None,
            command: None,
            env_file: None,
        }];
        config.agents.insert("travel".into(), record);

        assert!(ensure_revision_ports(&mut config).unwrap());
        let ports = config.agents["travel"].revisions[0].ports.clone();
        assert_eq!(ports.len(), 2);
        assert!(ports.iter().all(|p| *p > 8101));

        assert!(!ensure_revision_ports(&mut config).unwrap());
        assert_eq!(config.agents["travel"].revisions[0].ports, ports);
    }

    /// `ragbits add` refuses a project it cannot classify, so a missing entry here is the difference
    /// between "register it" and "cannot sniff the framework — pass a framework".
    #[test]
    fn a_ragbits_v1_app_is_recognised() {
        let dir = std::env::temp_dir().join(format!("ragbits-sniff-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(
            dir.join("server.py"),
            "from ragbits_adapters_ragbits import serve_chat_interface\n",
        )
        .unwrap();

        assert_eq!(sniff_framework(&dir).as_deref(), Some("ragbits"));

        std::fs::remove_dir_all(&dir).ok();
    }
}
