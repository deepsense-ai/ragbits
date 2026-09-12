//! Launcher configuration: the project registry in `config.toml`, plus the state dir for logs.
//!
//! A registry row is a **project** — the directory the launcher runs as a whole — not an *agent*,
//! which is a definition inside one (`launcher/CONTEXT.md`).
//!
//! Each deployment owns one project. Configuration and runtime state default to the project
//! directory; `RAGBITS_HOME` explicitly selects a different deployment home.

use std::fs;
use std::net::{IpAddr, Ipv4Addr};
use std::path::{Path, PathBuf};

use anyhow::{bail, Context, Result};
use serde::{Deserialize, Serialize};

use crate::brand;

pub const DEFAULT_SERVER_PORT: u16 = 8000;
/// Project ports are allocated sequentially from here at registration time.
pub const FIRST_PROJECT_PORT: u16 = 8101;

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct Config {
    /// Remote picked by a bare `--remote` (no name) and by the home menu's first section. Never
    /// applied implicitly: a command without `--remote` (or `RAGBITS_REMOTE`) stays local
    /// (ADR 0029). A plain value, so it serializes ahead of the tables below.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub default_remote: Option<String>,
    #[serde(default)]
    pub server: ServerConfig,
    /// Named launchers elsewhere: `[remotes.<name>] url = "https://…"` (ADR 0029).
    #[serde(default, skip_serializing_if = "std::collections::BTreeMap::is_empty")]
    pub remotes: std::collections::BTreeMap<String, RemoteConfig>,
    /// Which execution provider brings projects into existence (ADR 0026). Fixed for the
    /// process lifetime; absent means the in-process local provider.
    #[serde(default)]
    pub provider: ProviderConfig,
    /// The launcher-hosted aggregate (ADR 0031): off unless `[aggregate] enabled = true`.
    #[serde(default)]
    pub aggregate: AggregateConfig,
    /// Keyed by project name (also the reverse-proxy route segment).
    ///
    /// `alias = "agents"` keeps every `config.toml` written before the rename parsing unchanged;
    /// the launcher writes `projects` back, so a file it rewrites migrates itself on first save.
    #[serde(default, alias = "agents")]
    pub projects: std::collections::BTreeMap<String, ProjectRecord>,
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
    /// Redirect sign-in providers the launcher runs itself (ADR 0068) — one button each on the
    /// console's sign-in screen, beside the password form. Independent of `admin_auth`: that is
    /// an identity an edge asserts, these are ones this launcher establishes.
    #[serde(default)]
    pub console_auth: Option<ConsoleAuthConfig>,
}

/// `[server.console_auth]` — the redirect providers the console offers.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct ConsoleAuthConfig {
    #[serde(default)]
    pub providers: Vec<ConsoleProviderConfig>,
}

/// One OIDC issuer the console can sign in against. Only `name` and `issuer` shape the flow; the
/// rest of the endpoints come from the issuer's discovery document (ADR 0050's rule, in Rust).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ConsoleProviderConfig {
    /// One path-safe word; it is the `{provider}` in `/ragbits/api/login/{provider}`.
    pub name: String,
    /// What the button says. Defaults to `name`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub display_name: Option<String>,
    /// The issuer URL, e.g. `https://accounts.google.com` or a Cognito user-pool URL. Its
    /// `/.well-known/openid-configuration` names the rest, and must declare *this* issuer back.
    #[serde(default)]
    pub issuer: String,
    #[serde(default)]
    pub client_id: String,
    /// Omit for a public client: PKCE is then the whole proof of possession.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub client_secret: Option<String>,
    /// Defaults to `openid email profile` — the console needs an address and nothing more.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub scopes: Option<String>,
    /// What this issuer's ID tokens name as their `aud` (ADR 0072). Unset means the client id,
    /// which is what the overwhelming majority of issuers mint. Worth setting when an issuer is
    /// configured to mint for a named *resource* instead, where `aud` is that name and the client
    /// id appears only in `azp`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub audience: Option<String>,
    /// Clock tolerance on an ID token's `exp`/`nbf`/`iat`, in seconds. Defaults to a minute — the
    /// conventional relying-party allowance. For the host whose clock has genuinely drifted
    /// further; widening the default for everyone would be the wrong fix for one bad clock.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub clock_skew_secs: Option<u64>,
    /// How long the issuer's published keys are held before a refetch, in seconds (default an
    /// hour).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub jwks_cache_secs: Option<u64>,
    /// The floor under outbound key-set requests, in seconds (default 60). Lower it and an unknown
    /// `kid` — three attacker-chosen bytes in a token anyone can mint — becomes a proportionally
    /// sharper amplifier pointed at the issuer; raise it and an *unplanned* key rotation takes that
    /// much longer to be picked up.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub jwks_min_refetch_secs: Option<u64>,
}

/// `[aggregate]` — the record every instance replicates to (ADR 0031). Two engines:
/// `engine = "sqlite"` (the default) keeps the record in one file on the launcher's volume,
/// `path` defaulting to `state/aggregate.sqlite` beside the registry; `engine = "postgres"`
/// keeps it in an external Postgres — the swap ADR 0031 deferred — which makes the launcher's
/// volume expendable (the per-instance redb files are already just local-first caches of this
/// record). The Postgres DSN is `dsn` here, overridden by `RAGBITS_AGGREGATE_DSN` in the
/// environment — the place a deployment injects it so the credential never lands on the data
/// volume — falling back to the libpq `PGHOST`/`PGPORT`/`PGUSER`/`PGPASSWORD`/`PGDATABASE`
/// variables when neither names one.
///
/// The blob bytes live beside the record under `blobs_path` (default `state/blobs`), a directory
/// being the only blob engine — with Postgres they are the one thing still on the volume.
/// `max_blob_bytes` bounds one upload (default 64 MiB). `url` is how an *instance* reaches this
/// launcher — defaults to loopback on the server port, which is right for the local provider and
/// wrong for every other, so a remote deployment sets it (the launcher Service in a cluster).
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct AggregateConfig {
    #[serde(default)]
    pub enabled: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub engine: Option<AggregateEngine>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub path: Option<PathBuf>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub dsn: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub blobs_path: Option<PathBuf>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_blob_bytes: Option<usize>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub url: Option<String>,
}

/// Which store implements the aggregate seam.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum AggregateEngine {
    #[default]
    Sqlite,
    Postgres,
}

/// One blob upload may be this large unless `[aggregate] max_blob_bytes` says otherwise.
pub const DEFAULT_MAX_BLOB_BYTES: usize = 64 * 1024 * 1024;

impl AggregateConfig {
    pub fn engine(&self) -> AggregateEngine {
        self.engine.unwrap_or_default()
    }

    /// The Postgres DSN, resolved in the order the doc comment above promises: environment
    /// (`RAGBITS_AGGREGATE_DSN`), then `dsn` in the file, then the libpq variables. Only consulted
    /// when the engine is Postgres, and refusing to guess: no host anywhere is a config error,
    /// not a localhost default that would "work" in dev and dump the record somewhere surprising.
    pub fn resolved_dsn(&self) -> Result<String> {
        if let Ok(dsn) = std::env::var(brand::ENV_AGGREGATE_DSN) {
            if !dsn.trim().is_empty() {
                return Ok(dsn);
            }
        }
        if let Some(dsn) = &self.dsn {
            return Ok(dsn.clone());
        }
        let var = |name: &str| std::env::var(name).ok().filter(|v| !v.trim().is_empty());
        let Some(host) = var("PGHOST") else {
            bail!(
                "[aggregate] engine = \"postgres\" needs a DSN: set {} (preferred), \
                 [aggregate] dsn, or the libpq PGHOST/PGUSER/PGPASSWORD/PGDATABASE variables",
                brand::ENV_AGGREGATE_DSN
            );
        };
        let mut dsn = format!("host={host}");
        for (key, name) in [
            ("port", "PGPORT"),
            ("user", "PGUSER"),
            ("password", "PGPASSWORD"),
            ("dbname", "PGDATABASE"),
            ("sslmode", "PGSSLMODE"),
        ] {
            if let Some(value) = var(name) {
                // Keyword/value DSN form: quote so a password with spaces or quotes survives.
                let escaped = value.replace('\\', r"\\").replace('\'', r"\'");
                dsn.push_str(&format!(" {key}='{escaped}'"));
            }
        }
        Ok(dsn)
    }

    pub fn path(&self) -> Result<PathBuf> {
        match &self.path {
            Some(path) => Ok(path.clone()),
            None => Ok(home_dir()?.join("state").join("aggregate.sqlite")),
        }
    }

    pub fn blobs_path(&self) -> Result<PathBuf> {
        match &self.blobs_path {
            Some(path) => Ok(path.clone()),
            None => Ok(home_dir()?.join("state").join("blobs")),
        }
    }

    pub fn max_blob_bytes(&self) -> usize {
        self.max_blob_bytes.unwrap_or(DEFAULT_MAX_BLOB_BYTES)
    }

    pub fn url(&self, server_port: u16) -> String {
        self.url.clone().unwrap_or_else(|| format!("http://127.0.0.1:{server_port}"))
    }
}

impl Config {
    /// Where an instance reaches this launcher — for the aggregate, and for the per-project
    /// configuration it reads at boot (`crate::project_config`).
    ///
    /// `[aggregate] url` first, because a deployment that set it has already answered exactly this
    /// question; then `[server] public_url`, which a non-loopback bind must set anyway; then
    /// loopback, which is right for the local provider and the only honest guess elsewhere. The
    /// fallback chain matters because the second reader has nothing to do with replication: an
    /// operator running a remote provider with the aggregate off has no reason to have set the
    /// aggregate's URL, and reading it alone would silently point every instance at its own
    /// loopback.
    pub fn instance_facing_url(&self) -> String {
        self.aggregate
            .url
            .clone()
            .or_else(|| self.server.public_url.clone())
            .unwrap_or_else(|| format!("http://127.0.0.1:{}", self.server.port))
            .trim_end_matches('/')
            .to_string()
    }
}

/// One named remote launcher. The CLI reaches it through its authenticating edge with a bearer
/// token, which is why the URL has to be `https://` unless the entry says `insecure = true`
/// (a port-forward to a cluster, a LAN lab) — the token would otherwise travel in the clear.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RemoteConfig {
    pub url: String,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub insecure: bool,
}

/// The OAuth device-code parameters the launcher hands a CLI that wants to log in
/// (`[server.admin_auth.cli]`, served open at `/ragbits/cli-auth`). Nothing here is secret: the
/// client is public, and the edge — not the launcher — validates the token that comes back.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CliAuthConfig {
    /// OpenID issuer, e.g. `https://acme.eu.auth0.com/`; its discovery document names the
    /// device-authorization and token endpoints.
    pub issuer: String,
    /// A *native/public* OAuth client allowed the device-code grant and refresh tokens.
    pub client_id: String,
    /// Audience the access token is minted for — the value the edge checks (Auth0 API
    /// identifier, Keycloak client). Optional where the provider needs none.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub audience: Option<String>,
    /// Scopes requested; `offline_access` is what yields the refresh token.
    #[serde(default = "default_cli_scopes")]
    pub scopes: String,
}

fn default_cli_scopes() -> String {
    "openid profile email offline_access".into()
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
    /// Device-code login for the CLI (ADR 0029). Omit on a browser-only edge: the console
    /// and the loopback CLI keep working, `ragbits login` reports that this launcher offers none.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cli: Option<CliAuthConfig>,
}

impl AdminAuthConfig {
    pub fn validate(&self) -> Result<()> {
        if let Some(cli) = &self.cli {
            if !cli.issuer.starts_with("https://") {
                bail!("server.admin_auth.cli.issuer must be an https:// URL");
            }
            if cli.client_id.trim().is_empty() {
                bail!("server.admin_auth.cli.client_id is required");
            }
        }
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
        Self {
            bind: default_bind(),
            port: DEFAULT_SERVER_PORT,
            public_url: None,
            admin_auth: None,
            console_auth: None,
        }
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

/// The `[provider]` section: the in-process local provider, or one HTTP client speaking
/// `contract/execution-provider/v1.md` to a service at `url`.
///
/// A tagged enum rather than a struct with optional fields, so a remote provider without a URL is
/// a parse error rather than a boot-time surprise.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
#[serde(tag = "kind", rename_all = "lowercase")]
pub enum ProviderConfig {
    #[default]
    Local,
    Remote(RemoteProviderConfig),
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RemoteProviderConfig {
    /// The provider's base URL; the launcher appends `/v1/...` and never discovers providers.
    pub url: String,
    /// Sent unchanged as the `Authorization` header on every call. Prefer the environment
    /// variable [`crate::brand::ENV_PROVIDER_CREDENTIAL`], which wins when set, so the secret
    /// never has to live in `config.toml`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub credential: Option<String>,
    /// Allow plaintext `http://` to a non-loopback host and an absent credential. The contract
    /// requires an authenticated, encrypted transport anywhere but loopback — operator `env`
    /// declarations cross on `apply_project` — so this is for a development provider only.
    #[serde(default)]
    pub insecure: bool,
    /// Budgets for this provider's instances, overriding the cluster defaults field by field.
    #[serde(default)]
    pub timeouts: TimeoutsConfig,
}

/// Per-provider timeouts as `config.toml` spells them; `None` keeps the provider's default. The
/// loopback numbers are wrong by orders of magnitude for a pod across a cluster network, which is
/// why these are configuration (ADR 0026).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Default)]
pub struct TimeoutsConfig {
    /// Per-candidate pre-connect probe when the proxy picks among instances.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reachability_ms: Option<u64>,
    /// A single `/health` request.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub health_ms: Option<u64>,
    /// How long a freshly applied project has to converge before `start` reports failure.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub startup_s: Option<u64>,
    /// One control-plane call to the provider itself (`apply_project`, `list_instances`, ...).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub request_s: Option<u64>,
}

impl RemoteProviderConfig {
    /// The credential the launcher sends: the environment first, the file second.
    pub fn credential(&self) -> Option<String> {
        std::env::var(brand::ENV_PROVIDER_CREDENTIAL)
            .ok()
            .filter(|value| !value.is_empty())
            .or_else(|| self.credential.clone())
    }

    /// Refuse a configuration the contract's transport rule forbids, before a single call is made.
    pub fn validate(&self) -> Result<()> {
        let uri: hyper::Uri = self
            .url
            .parse()
            .with_context(|| format!("provider.url {:?} is not a URL", self.url))?;
        let host = uri.host().context("provider.url has no host")?;
        let loopback = matches!(host, "localhost" | "127.0.0.1" | "::1" | "[::1]");
        match uri.scheme_str() {
            Some("https") => {}
            Some("http") if loopback || self.insecure => {}
            Some("http") => bail!(
                "provider.url {:?} is plaintext to a non-loopback host; the execution-provider \
                 contract requires an encrypted transport off loopback — use https, or set \
                 provider.insecure = true for a development provider",
                self.url
            ),
            other => bail!("provider.url {:?}: unsupported scheme {other:?}", self.url),
        }
        if self.credential().is_none() && !self.insecure {
            bail!(
                "provider.kind = \"remote\" needs a credential: set {} or provider.credential \
                 (or provider.insecure = true for a development provider that requires none)",
                brand::ENV_PROVIDER_CREDENTIAL
            );
        }
        Ok(())
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ProjectRecord {
    /// Project root the command runs in. The local provider's; empty for a project the remote
    /// provider runs, which has no directory on this machine (see `config`).
    #[serde(default)]
    pub path: PathBuf,
    /// Framework id, matching the Python side's adapter entry points
    /// (`pydantic_ai` | `claude_agent` | `openai_agents` | ...). Empty for a remote project.
    #[serde(default)]
    pub framework: String,
    /// Command that starts the project's own AG-UI server; defaults to `uv run server.py`.
    #[serde(default = "default_command")]
    pub command: Vec<String>,
    /// The port the project's server listens on. Written into the registry (no silent reallocation)
    /// and handed to the process as the PORT env var. `0` for a remote project, whose addresses
    /// the provider chooses (#258 moves the local allocation behind the seam too).
    #[serde(default)]
    pub port: u16,
    /// Unix socket the project's server listens on instead of the port (same-host transport only).
    /// When set, the launcher dials this socket and hands it down as AGUI_UDS; the port stays
    /// reserved in the registry so the record can drop back to TCP by clearing this field.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub socket: Option<PathBuf>,
    #[serde(default = "default_true")]
    pub autostart: bool,
    /// Optional env file (relative to `path`) merged over the inherited environment.
    #[serde(default)]
    pub env_file: Option<String>,
    /// Environment variables for every instance of this project, applied over `env_file` — the
    /// file belongs to the checkout, this belongs to the deployment. Reserved names are refused
    /// at registration and at load (`provider::contract::RESERVED_ENV`).
    #[serde(default, skip_serializing_if = "std::collections::BTreeMap::is_empty")]
    pub env: std::collections::BTreeMap<String, String>,
    /// Optional domain of its own (e.g. `support.acme.com`). When unset, the project is reached
    /// at the launcher's path route `/{name}/`. A bare host becomes an `https://` origin (see
    /// [`chat_url_at`]); write a scheme to say otherwise.
    #[serde(default)]
    pub domain: Option<String>,
    /// Explicit deployment revisions with per-revision replicas and traffic weights. Empty means
    /// today's single implicit revision: one process on `port`, all traffic. `skip_serializing_if`
    /// keeps the field out of every existing config.toml that never asked for revisions.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub revisions: Vec<RevisionRecord>,
    /// The active provider's half of the registration, stored verbatim and never interpreted by
    /// the launcher (`contract/execution-provider/v1.md`). Project-wide default for every
    /// revision's `config`; the local provider resolves its half into the fields above instead and
    /// leaves this null.
    #[serde(default, skip_serializing_if = "serde_json::Value::is_null")]
    pub config: serde_json::Value,
}

/// One deployment revision of a project: a traffic weight for cohort assignment and a replica
/// count, each replica its own process with its own port and its own state directory (the
/// embedded database admits exactly one owning process — see ADR 0014 — so replicas never
/// share a file, and cohort-sticky routing is what keeps a user's data reachable).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct RevisionRecord {
    /// Revision id, same charset as project names (it becomes a file name and an instance id).
    pub id: String,
    /// Relative traffic weight for new cohort assignment. `0` keeps the revision running but
    /// assigns it no cohorts — the drain state of a rollout.
    #[serde(default = "default_weight")]
    pub weight: u32,
    #[serde(default = "default_replicas")]
    pub replicas: u16,
    /// Per-replica ports. Allocated and persisted at boot (no silent reallocation), exactly like
    /// `ProjectRecord.port`; operators may also pin them by hand.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub ports: Vec<u16>,
    /// Overrides for the revision's code and startup; unset fields inherit the project record.
    /// `path` is what makes an A/B of two checkouts possible.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub path: Option<PathBuf>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub command: Option<Vec<String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub env_file: Option<String>,
    /// This revision's provider half, when it differs from the project's `config` — an A/B of two
    /// images, where the local provider would use two `path`s.
    #[serde(default, skip_serializing_if = "serde_json::Value::is_null")]
    pub config: serde_json::Value,
}

fn default_weight() -> u32 {
    1
}

fn default_replicas() -> u16 {
    1
}

impl ProjectRecord {
    /// Where the launcher dials this project: the unix socket when configured, else loopback TCP.
    pub fn upstream(&self) -> crate::upstream::Upstream {
        match &self.socket {
            Some(path) => crate::upstream::Upstream::Unix(path.clone()),
            None => crate::upstream::Upstream::Tcp(self.port),
        }
    }
}

pub fn default_command() -> Vec<String> {
    vec!["uv".into(), "run".into(), "server.py".into()]
}

fn default_true() -> bool {
    true
}

/// A registration request: the launcher's own fields, plus the active provider's half.
///
/// One shape for both entry points — `ragbits add` and `POST /ragbits/api/agents` — so they cannot drift
/// in how defaults are filled. `config` is where every environment-shaped field lives; the launcher
/// passes it through without reading it, which is what keeps one environment's vocabulary out of this
/// binary (`contract/execution-provider/v1.md`).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProjectSpec {
    pub name: String,
    #[serde(default = "default_true")]
    pub autostart: bool,
    /// Optional domain of its own; unset means the launcher's path route `/{name}/`. A bare host
    /// becomes an `https://` origin (see [`chat_url_at`]); write a scheme to say otherwise.
    #[serde(default)]
    pub domain: Option<String>,
    #[serde(default)]
    pub env: std::collections::BTreeMap<String, String>,
    /// Shaped by the active provider's `get_registration_schema()` and interpreted only by it.
    #[serde(default)]
    pub config: serde_json::Value,
}

/// The launcher's own checks on a registration, before the provider is handed its half: a usable
/// name, no environment variable the launcher owns, and nothing registered under that name yet.
pub fn validate_spec(registry: &Config, spec: &ProjectSpec) -> Result<()> {
    validate_name(&spec.name)?;
    validate_project_names(registry.projects.keys().chain(std::iter::once(&spec.name)))?;
    crate::provider::contract::reject_reserved_env(&spec.env)?;
    crate::provider::contract::reject_addressing_env(&spec.env)?;
    if registry.projects.contains_key(&spec.name) {
        bail!("project {:?} is already registered", spec.name);
    }
    Ok(())
}

/// The address users chat with an agent at: its own domain when configured, otherwise the
/// launcher's path route — never the upstream port, which is an internal detail.
pub fn chat_url_at(
    name: &str,
    record: &ProjectRecord,
    server_port: u16,
    public_url: Option<&str>,
) -> String {
    if std::env::var("RAGBITS_ROOT_PROJECT").as_deref() == Ok(name) {
        return match public_url {
            Some(origin) => format!("{}/", origin.trim_end_matches('/')),
            None => format!("http://127.0.0.1:{server_port}/"),
        };
    }
    match &record.domain {
        // A registered domain is a real, externally-reachable origin, so it defaults to https.
        // Plain http was never serviceable there: a browser will not return a `Secure` session
        // cookie to it, Google refuses a non-localhost http `redirect_uri`, and ragbits refuses to
        // boot the no-auth escape hatch on one (ADR 0039) — a project on its own domain got a
        // BASE_URL that broke all three. An operator genuinely fronting a plain-http internal host
        // says so with an explicit scheme, which is honoured as written.
        Some(domain) if domain.contains("://") => format!("{}/", domain.trim_end_matches('/')),
        Some(domain) => format!("https://{domain}/"),
        None => match public_url {
            Some(origin) => format!("{}/{name}/", origin.trim_end_matches('/')),
            None => format!("http://127.0.0.1:{server_port}/{name}/"),
        },
    }
}

/// The CORS allowlist to hand an agent whose chat URL a browser reaches from somewhere other than
/// the developer's own machine — `None` on a local one, where the serve layer's dev default is
/// already right and nothing needs saying.
///
/// The launcher proxies every agent onto one origin, so same-origin is the whole truth here and the
/// answer is that origin. ragbits refuses to boot with the allowlist left at its localhost dev default
/// off a local `BASE_URL` (ADR 0052) — credential-allowing two ports anything on a signed-in user's
/// machine can bind — and this is the launcher answering for the deployment whose URL it just
/// computed, rather than handing every domain-backed agent a boot error. Exported before the
/// project's env file merges, like `BASE_URL` itself, so a project that also embeds its widget on
/// another origin replaces it with the full list.
pub fn same_origin_allowlist_for(chat_url: &str) -> Option<String> {
    let uri: hyper::Uri = chat_url.parse().ok()?;
    let host = uri.host()?;
    if host_is_local(host) {
        return None;
    }
    let scheme = uri.scheme_str()?;
    // An ORIGIN, not the URL: scheme, host and a port only when it is not the scheme's default.
    // `Uri::port_u16` reports the port as written and normalizes nothing, so a domain registered as
    // `https://host:443` would otherwise be allowlisted as `https://host:443` while the browser
    // sends `Origin: https://host` — no match, a rejected preflight, and a page that is told
    // nothing at all. The path is dropped for the same reason: an origin has none.
    let port =
        uri.port_u16().filter(|port| !matches!((scheme, port), ("https", 443) | ("http", 80)));
    Some(match port {
        Some(port) => format!("{scheme}://{host}:{port}"),
        None => format!("{scheme}://{host}"),
    })
}

/// Whether a chat URL's host is one only this machine can reach.
///
/// The same question — and the same answer — as `_LOCAL_HOSTS`/`_host_is_local` in
/// `core/rb2/src/rb2/config.py`, which decides whether the agent refuses to boot on a defaulted
/// CORS allowlist (ADR 0052). The two are coupled: this side deciding "local" where the Python side
/// decides "not local" means the launcher exports no allowlist to an agent that then refuses to
/// start. Edit them together — `the_two_locality_judgements_agree`, on both sides, is what notices.
fn host_is_local(host: &str) -> bool {
    // Every loopback address, not `127.0.0.1` alone (browsers trust all of 127.0.0.0/8 and ::1).
    // `Uri::host` keeps an IPv6 host's brackets; `IpAddr` will not parse them.
    host == "localhost"
        || host
            .trim_start_matches('[')
            .trim_end_matches(']')
            .parse::<std::net::IpAddr>()
            .is_ok_and(|ip| ip.is_loopback())
}

/// The longest a registry name may be: charset and length together make it a DNS label, because an
/// execution provider maps a registered name onto workload resources named that way (ADR 0026).
/// Enforced at registration so an over-long name fails here rather than later, as an opaque
/// rejection from the environment. Environments differ in their own limits, so this is the floor —
/// a stricter one refuses the name through its own registration schema.
pub const MAX_NAME_LEN: usize = 63;

/// Route-segment-safe project names: they appear in URLs, file names, and — once a provider
/// places them in an environment — resource names.
pub fn validate_name(name: &str) -> Result<()> {
    if name.is_empty()
        || !name.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-')
    {
        bail!("project name {name:?} must match [a-z0-9-]+ (it is a URL segment and a file name)");
    }
    // A DNS label carries hyphens only between other characters, never at either end (RFC 1123).
    if name.starts_with('-') || name.ends_with('-') {
        bail!("project name {name:?} must start and end with a letter or digit, not a hyphen");
    }
    if name.len() > MAX_NAME_LEN {
        bail!(
            "project name {name:?} is {} characters; the limit is {MAX_NAME_LEN} (the name becomes a \
             DNS label when a deployment maps it onto workload resources)",
            name.len()
        );
    }
    Ok(())
}

/// Create a directory (and its parents) that only its owner may enter.
///
/// The launcher's home holds files worth guarding — the registry database with the signing seed
/// and every project's declared `env`, each agent's state dir with the embedded database of every
/// conversation it ever recorded. `create_dir_all`'s default 0755 lets every other account on the
/// host list and traverse it, so the mode is set explicitly. Existing directories keep whatever
/// mode they have (an operator may have widened one deliberately); this only governs directories
/// we create.
pub fn create_private_dir(path: &Path) -> std::io::Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        fs::DirBuilder::new().recursive(true).mode(0o700).create(path)
    }
    #[cfg(not(unix))]
    {
        fs::create_dir_all(path)
    }
}

/// Restrict an existing file to its owner (0600). Same rule as [`create_private_dir`], for the
/// files whose creation we do not control — redb creates the registry database itself, with the
/// process umask deciding the mode.
pub fn restrict_to_owner(path: &Path) -> std::io::Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(path, fs::Permissions::from_mode(0o600))
    }
    #[cfg(not(unix))]
    {
        let _ = path;
        Ok(())
    }
}

/// Resolve a project-local deployment home, including invocations from a subdirectory.
pub fn home_dir() -> Result<PathBuf> {
    let cwd = std::env::current_dir()?;
    if let Some(home) = std::env::var_os(brand::ENV_HOME) {
        if home.is_empty() {
            bail!("RAGBITS_HOME must not be empty");
        }
        let path = cwd.join(home);
        return Ok(path.canonicalize().unwrap_or(path));
    }
    Ok(project_home(&cwd))
}

fn project_home(cwd: &Path) -> PathBuf {
    for dir in cwd.ancestors() {
        if dir.join(".ragbits").is_dir()
            || dir.join("pyproject.toml").is_file()
            || dir.join("Cargo.toml").is_file()
            || dir.join(".git").exists()
        {
            return dir.join(".ragbits");
        }
    }
    cwd.join(".ragbits")
}

/// Validate the complete set, including declarations and persisted registrations, before writes.
pub fn validate_project_names<'a>(names: impl IntoIterator<Item = &'a String>) -> Result<()> {
    let names: std::collections::BTreeSet<_> = names.into_iter().collect();
    if names.len() > 1 {
        bail!(
            "a deployment serves only one project; use separate RAGBITS_HOME directories and \
               server ports, and ragbits-hub to manage their servers centrally (found: {names:?})"
        );
    }
    Ok(())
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

/// Where the operator console's saved dashboard layouts live (`state/analytics-layouts.json`
/// under the home). Console state, not operator-edited configuration, so it stays out of
/// `config.toml` — see `analytics_layout`.
pub fn analytics_layouts_path() -> Result<PathBuf> {
    Ok(home_dir()?.join("state").join("analytics-layouts.json"))
}

/// Default unix socket for an agent (`state/agents/<name>.sock` under the home).
pub fn agent_socket_path(name: &str) -> Result<PathBuf> {
    Ok(home_dir()?.join("state").join("agents").join(format!("{name}.sock")))
}

/// Refuse unusable socket paths at registration time, not with an obscure bind error at spawn.
/// The kernel's `sun_path` tops out around 108 bytes; stay under it with margin.
pub fn validate_socket_path(path: &Path) -> Result<()> {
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

/// `[provider.context_store]` named the registry the launcher stored uploaded build contexts in
/// (ADR 0026). The launcher no longer builds or stores anything (ADR 0028): the
/// developer's `ragbits submit` builds and pushes to the *provider's* registry. A file that still
/// carries the section is refused rather than silently ignored, so the operator learns where the
/// setting went.
fn refuse_context_store(raw: &str) -> Result<()> {
    let table: toml::Table = toml::from_str(raw)?;
    let present = table
        .get("provider")
        .and_then(toml::Value::as_table)
        .is_some_and(|provider| provider.contains_key("context_store"));
    if present {
        bail!(
            "[provider.context_store] is no longer a setting: the launcher does not store build \
             contexts — `{} submit` builds on the developer's machine and pushes to the registry \
             the execution provider reports ({} on the provider); remove the section",
            brand::BRAND,
            "RAGBITS_REGISTRY"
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
    refuse_context_store(&raw).with_context(|| format!("parsing {}", path.display()))?;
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
    if let ProviderConfig::Remote(remote) = &config.provider {
        remote.validate()?;
    }
    validate_project_names(config.projects.keys())?;
    validate_revisions(&config)?;
    validate_env(&config)?;
    validate_ports(&config)?;
    Ok(config)
}

/// Refuse a registry that declares an environment variable the launcher owns. Checked at load like
/// `validate_revisions`, so a hand-edit fails the next `ragbits` invocation with a message rather
/// than handing a project a forged claim about its own deployment.
pub fn validate_env(config: &Config) -> Result<()> {
    for (name, record) in &config.projects {
        crate::provider::contract::reject_reserved_env(&record.env)
            .with_context(|| format!("project {name:?}"))?;
        crate::provider::contract::reject_addressing_env(&record.env)
            .with_context(|| format!("project {name:?}"))?;
    }
    Ok(())
}

/// Refuse revision configurations that cannot route or would collide on disk. Checked at load,
/// so a bad hand-edit fails the next `ragbits` invocation with a message, not a spawn later.
pub fn validate_revisions(config: &Config) -> Result<()> {
    for (name, record) in &config.projects {
        if record.revisions.is_empty() {
            continue;
        }
        if record.socket.is_some() {
            bail!(
                "project {name:?}: revisions require TCP upstreams — clear `socket` \
                 (each replica needs its own address)"
            );
        }
        let mut seen = std::collections::BTreeSet::new();
        for revision in &record.revisions {
            validate_name(&revision.id)
                .with_context(|| format!("project {name:?} revision id {:?}", revision.id))?;
            if !seen.insert(revision.id.as_str()) {
                bail!("project {name:?} declares revision {:?} twice", revision.id);
            }
            if revision.replicas == 0 {
                bail!("project {name:?} revision {:?} has replicas = 0", revision.id);
            }
            // An instance id doubles as a supervisor key and a state-dir name; another agent
            // registered under that exact string would share both.
            for replica in 0..revision.replicas {
                let id = instance_id(name, &revision.id, replica);
                if config.projects.contains_key(&id) {
                    bail!(
                        "project {name:?} revision {:?} collides with registered project {id:?}",
                        revision.id
                    );
                }
                // The instance id, not the project name, is what a provider turns into a
                // resource name, so capping the name alone would let a long project plus a long
                // revision through.
                if id.len() > MAX_NAME_LEN {
                    bail!(
                        "project {name:?} revision {:?} produces instance id {id:?} of {} characters; \
                         the limit is {MAX_NAME_LEN} — shorten the project name or the revision id",
                        revision.id,
                        id.len()
                    );
                }
            }
        }
        if record.revisions.iter().all(|r| r.weight == 0) {
            bail!("project {name:?}: every revision has weight 0 — no cohort can be assigned");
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

/// Give every revision replica a persisted port, mirroring `ProjectRecord.port`'s "written into
/// the registry, no silent reallocation" rule. Returns whether the config changed (caller saves).
pub fn ensure_revision_ports(config: &mut Config) -> Result<bool> {
    let mut changed = false;
    let names: Vec<String> = config.projects.keys().cloned().collect();
    for name in names {
        for index in 0..config.projects[&name].revisions.len() {
            loop {
                let revision = &config.projects[&name].revisions[index];
                if revision.ports.len() >= revision.replicas as usize {
                    break;
                }
                let port = allocate_port(config)?;
                config.projects.get_mut(&name).expect("iterating existing keys").revisions[index]
                    .ports
                    .push(port);
                changed = true;
            }
        }
    }
    Ok(changed)
}

pub fn save(config: &Config) -> Result<()> {
    validate_project_names(config.projects.keys())?;
    let path = config_path()?;
    if let Some(parent) = path.parent() {
        create_private_dir(parent)?;
    }
    let raw = toml::to_string_pretty(config)?;
    fs::write(&path, raw).with_context(|| format!("writing {}", path.display()))?;
    // Declarations carry `env`, which legitimately holds credentials the project needs.
    restrict_to_owner(&path).with_context(|| format!("restricting {}", path.display()))?;
    Ok(())
}

/// Next free agent port: one past the highest registered (including every revision replica
/// port), probed for bindability.
/// Every TCP port a record reserves: the project's own, plus one per revision replica. The same set
/// `allocate_port` walks, so "already taken" means one thing everywhere. A project on a unix socket
/// keeps its port reserved too — the record can drop back to TCP by clearing `socket`.
pub fn reserved_ports(record: &ProjectRecord) -> impl Iterator<Item = u16> + '_ {
    // Port 0 is "the provider chooses": a remote project reserves nothing on this machine.
    std::iter::once(record.port)
        .chain(record.revisions.iter().flat_map(|revision| revision.ports.iter().copied()))
        .filter(|port| *port != 0)
}

/// Refuse a registry in which two projects reserve the same port.
///
/// A collision does not announce itself. The second server to start cannot bind and exits, but the
/// launcher's `/health` probe then reaches the *other* project's process on that port and reports the
/// dead one healthy — so requests to one project are served from another project's database. Failing
/// to boot is the mild outcome.
pub fn validate_ports(config: &Config) -> Result<()> {
    let mut owner: std::collections::BTreeMap<u16, &str> = std::collections::BTreeMap::new();
    for (name, record) in &config.projects {
        for port in reserved_ports(record) {
            if let Some(other) = owner.insert(port, name) {
                bail!(
                    "projects {other:?} and {name:?} both reserve port {port} — one of their \
                     servers cannot bind, and the launcher would serve it from the other's process"
                );
            }
        }
    }
    Ok(())
}

pub fn allocate_port(config: &Config) -> Result<u16> {
    let first = config
        .projects
        .values()
        .flat_map(|a| {
            std::iter::once(a.port).chain(a.revisions.iter().flat_map(|r| r.ports.iter().copied()))
        })
        .max()
        .map_or(FIRST_PROJECT_PORT, |p| p.max(FIRST_PROJECT_PORT - 1) + 1);
    for candidate in first..first + 200 {
        if std::net::TcpListener::bind(("127.0.0.1", candidate)).is_ok() {
            return Ok(candidate);
        }
    }
    bail!("no free project port found starting at {FIRST_PROJECT_PORT}");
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
    #[test]
    fn project_homes_are_separate_and_stable_from_subdirectories() {
        let tmp = tempfile::tempdir().unwrap();
        for name in ["one", "two"] {
            let project = tmp.path().join(name);
            std::fs::create_dir_all(project.join("src/nested")).unwrap();
            std::fs::write(project.join("pyproject.toml"), "").unwrap();
            assert_eq!(super::project_home(&project), project.join(".ragbits"));
            assert_eq!(super::project_home(&project.join("src/nested")), project.join(".ragbits"));
        }
        assert_ne!(
            super::project_home(&tmp.path().join("one")),
            super::project_home(&tmp.path().join("two"))
        );
    }

    #[test]
    fn declaration_and_registry_must_identify_the_same_project() {
        let one = "one".to_string();
        let two = "two".to_string();
        assert!(super::validate_project_names([&one, &one]).is_ok());
        assert!(super::validate_project_names([&one, &two]).is_err());
        assert!(super::validate_project_names(std::iter::empty()).is_ok());
        let mut config = super::Config::default();
        config.projects.insert(one.clone(), record_on_port(8101, None));
        let spec: super::ProjectSpec =
            serde_json::from_value(serde_json::json!({"name": two})).unwrap();
        assert!(super::validate_spec(&config, &spec)
            .unwrap_err()
            .to_string()
            .contains("only one project"));
    }

    use super::*;

    /// Two projects reserving one port is the collision nothing else catches: the second server
    /// exits unable to bind, and the launcher's probe reaches the first one's process instead.
    #[test]
    fn two_projects_may_not_reserve_one_port() {
        let mut config = Config::default();
        config.projects.insert("travel".into(), record_on_port(8101, None));
        assert!(validate_ports(&config).is_ok());

        config.projects.insert("aaa".into(), record_on_port(8101, None));
        let err = validate_ports(&config).unwrap_err().to_string();
        assert!(err.contains("8101") && err.contains("travel") && err.contains("aaa"), "{err}");
    }

    /// A revision replica's port is in the same pool as a project's own.
    #[test]
    fn a_revision_port_collides_with_another_project_s_port() {
        let mut config = Config::default();
        let mut revisioned = record_on_port(8101, None);
        revisioned.revisions.push(RevisionRecord {
            config: serde_json::Value::Null,
            id: "canary".into(),
            weight: 1,
            replicas: 1,
            ports: vec![8102],
            path: None,
            command: None,
            env_file: None,
        });
        config.projects.insert("travel".into(), revisioned);
        config.projects.insert("other".into(), record_on_port(8102, None));
        assert!(validate_ports(&config).unwrap_err().to_string().contains("8102"));
    }

    /// The URL an instance dials for its own configuration has to work for a deployment that has
    /// no aggregate and no reason to have set the aggregate's URL — the case the fallback exists for.
    #[test]
    fn the_instance_facing_url_falls_back_from_aggregate_to_public_to_loopback() {
        let mut config = Config::default();
        config.server.port = 9001;
        assert_eq!(config.instance_facing_url(), "http://127.0.0.1:9001");

        config.server.public_url = Some("https://ragbits.example.com/".into());
        assert_eq!(
            config.instance_facing_url(),
            "https://ragbits.example.com",
            "trailing slash dropped"
        );

        config.aggregate.url = Some("http://launcher.rb2.svc:8000".into());
        assert_eq!(
            config.instance_facing_url(),
            "http://launcher.rb2.svc:8000",
            "a deployment that answered this question for the aggregate answered it for everyone"
        );
    }

    fn record_on_port(port: u16, domain: Option<String>) -> ProjectRecord {
        ProjectRecord {
            config: serde_json::Value::Null,
            path: PathBuf::from("/tmp/x"),
            framework: "pydantic_ai".into(),
            command: vec!["true".into()],
            port,
            socket: None,
            autostart: true,
            env_file: None,
            env: Default::default(),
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

    /// A bare domain is https. It is the address a browser reaches the project at, and plain http
    /// there breaks the `Secure` session cookie, Google's `redirect_uri` check, and the no-auth
    /// hatch's boot refusal all at once.
    #[test]
    fn a_domain_backed_agent_keeps_its_own_origin() {
        let record = record_on_port(8102, Some("chat.example.com".into()));

        assert_eq!(
            chat_url_at("x", &record, 8000, None).trim_end_matches('/'),
            "https://chat.example.com"
        );
    }

    /// ...unless the operator wrote a scheme, which is the escape hatch for a plain-http internal
    /// host. Stated explicitly, so it cannot be arrived at by forgetting to configure TLS.
    #[test]
    fn an_explicit_scheme_on_a_domain_is_honoured_as_written() {
        for (domain, expected) in [
            ("http://box.internal:9000", "http://box.internal:9000"),
            ("https://chat.example.com", "https://chat.example.com"),
            ("http://box.internal/", "http://box.internal"),
        ] {
            let record = record_on_port(8102, Some(domain.into()));
            assert_eq!(chat_url_at("x", &record, 8000, None).trim_end_matches('/'), expected);
        }
    }

    /// The allowlist rides the same computed URL: nothing on a laptop, this origin off one. Without
    /// it every domain-backed agent would meet ADR 0052's boot refusal on the launcher's own
    /// `BASE_URL`, which is the one address the launcher knows is right.
    #[test]
    fn the_cors_allowlist_answers_only_for_a_reachable_chat_url() {
        for local in LOCAL_CHAT_URLS {
            assert_eq!(same_origin_allowlist_for(local), None, "{local}");
        }
        for (url, expected) in [
            ("https://chat.example.com/", "https://chat.example.com"),
            ("https://acme.example.com/travel/", "https://acme.example.com"),
            ("http://box.internal:9000/x/", "http://box.internal:9000"),
            // A default port is stripped: the browser never puts one in `Origin`, so keeping it
            // would allowlist a string no request can match — invisibly, from the page's side.
            ("https://chat.example.com:443/", "https://chat.example.com"),
            ("http://box.internal:80/x/", "http://box.internal"),
            // ...and a non-default one is preserved, or the entry names a different origin.
            ("https://chat.example.com:8443/", "https://chat.example.com:8443"),
            ("http://box.internal:8080/", "http://box.internal:8080"),
        ] {
            assert_eq!(same_origin_allowlist_for(url).as_deref(), Some(expected), "{url}");
        }
        // not a URL at all: say nothing rather than guess an origin
        assert_eq!(same_origin_allowlist_for("not a url"), None);
    }

    /// The chat URLs this side must judge local, and `tests/test_history_config.py` must judge
    /// local too. Two implementations of one question (see `host_is_local`): this side deciding
    /// "local" where the Python side decides "not local" hands an agent no allowlist and then
    /// refuses its boot, so the sets are pinned here and asserted there against the same strings.
    pub(crate) const LOCAL_CHAT_URLS: [&str; 5] = [
        "http://127.0.0.1:8000/trip-concierge/",
        "http://localhost:8000/x/",
        "http://[::1]:8000/x/",
        "http://127.0.0.2:8000/x/",
        "http://127.1.2.3:8000/x/",
    ];

    /// ...and the ones both must judge reachable. `0.0.0.0` is every interface, not the loopback
    /// one, and a LAN address is reachable by everyone on that LAN — neither is a laptop.
    pub(crate) const REACHABLE_CHAT_URLS: [&str; 5] = [
        "https://chat.example.com/",
        "http://staging.internal:8100/",
        "http://0.0.0.0:8000/x/",
        "http://192.168.1.10:8000/x/",
        "http://10.0.0.7:8000/x/",
    ];

    /// The coupling made mechanical: every URL in both tables, run through this side. The Python
    /// suite reads these same two lists out of this file and runs them through its own predicate.
    #[test]
    fn the_two_locality_judgements_agree() {
        for url in LOCAL_CHAT_URLS {
            assert_eq!(same_origin_allowlist_for(url), None, "expected local: {url}");
        }
        for url in REACHABLE_CHAT_URLS {
            assert!(same_origin_allowlist_for(url).is_some(), "expected reachable: {url}");
        }
    }

    /// Configs round-trip through `save` on every submission, so a record that never asked for
    /// revisions must serialize without the field — otherwise every user's config.toml grows a
    /// `revisions = []` line on the next write.
    #[test]
    fn a_legacy_record_serializes_without_a_revisions_key() {
        let mut config = Config::default();
        config.projects.insert("travel".into(), record_on_port(8101, None));
        let raw = toml::to_string_pretty(&config).unwrap();
        assert!(!raw.contains("revisions"), "unexpected revisions key in:\n{raw}");
        let parsed: Config = toml::from_str(&raw).unwrap();
        assert!(parsed.projects["travel"].revisions.is_empty());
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
        let revisions = &config.projects["travel"].revisions;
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
            config.projects.insert("travel".into(), record);
            config
        };
        let revision = |id: &str, weight: u32| RevisionRecord {
            config: serde_json::Value::Null,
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
        on_socket.projects.get_mut("travel").unwrap().socket = Some(PathBuf::from("/tmp/x.sock"));
        assert!(validate_revisions(&on_socket).unwrap_err().to_string().contains("TCP"));
    }

    /// Boot gives every replica a persisted port past the highest registered one, and a second
    /// boot allocates nothing — the "no silent reallocation" rule extended to revisions.
    #[test]
    fn revision_replicas_get_persisted_ports_once() {
        let mut config = Config::default();
        let mut record = record_on_port(8101, None);
        record.revisions = vec![RevisionRecord {
            config: serde_json::Value::Null,
            id: "v1".into(),
            weight: 1,
            replicas: 2,
            ports: Vec::new(),
            path: None,
            command: None,
            env_file: None,
        }];
        config.projects.insert("travel".into(), record);

        assert!(ensure_revision_ports(&mut config).unwrap());
        let ports = config.projects["travel"].revisions[0].ports.clone();
        assert_eq!(ports.len(), 2);
        assert!(ports.iter().all(|p| *p > 8101));

        assert!(!ensure_revision_ports(&mut config).unwrap());
        assert_eq!(config.projects["travel"].revisions[0].ports, ports);
    }

    /// Every `config.toml` on disk — including the one the Helm chart renders — still says
    /// `[agents.*]`, so the alias is what keeps existing deployments booting; writing `projects`
    /// back is what migrates them.
    #[test]
    fn a_pre_rename_config_still_parses_and_is_written_back_renamed() {
        let raw = r#"
            [agents.travel]
            path = "/tmp/x"
            framework = "pydantic_ai"
            port = 8101
        "#;
        let config: Config = toml::from_str(raw).unwrap();
        assert_eq!(config.projects["travel"].port, 8101);

        let written = toml::to_string_pretty(&config).unwrap();
        assert!(written.contains("[projects.travel]"), "expected the new key in:\n{written}");
        assert!(!written.contains("[agents."), "old key survived in:\n{written}");
    }

    /// Hyphens are legal inside a name but not at either end, so the charset check alone would let
    /// through something no environment can use as a DNS label.
    #[test]
    fn a_name_may_not_begin_or_end_with_a_hyphen() {
        assert!(validate_name("trip-concierge").is_ok());

        for bad in ["-travel", "travel-", "-"] {
            let err = validate_name(bad).unwrap_err().to_string();
            assert!(err.contains("hyphen"), "unhelpful message for {bad:?}: {err}");
        }
    }

    /// The rejection has to name both the length and the reason — it is all an operator gets.
    #[test]
    fn a_name_longer_than_a_dns_label_is_refused() {
        assert!(validate_name(&"a".repeat(MAX_NAME_LEN)).is_ok());

        let err = validate_name(&"a".repeat(MAX_NAME_LEN + 1)).unwrap_err().to_string();
        assert!(
            err.contains(&format!("{} characters", MAX_NAME_LEN + 1)),
            "unhelpful message: {err}"
        );
        assert!(err.contains("DNS label"), "unhelpful message: {err}");
    }

    /// Two individually legal parts can still make an illegal whole: the instance id carries the
    /// revision id and the replica index on top of the name.
    #[test]
    fn a_revision_whose_instance_id_overflows_the_label_limit_is_refused() {
        let mut config = Config::default();
        // Derived from the cap rather than hand-picked: a name sitting exactly on it leaves room
        // for no revision id at all, so this keeps testing what its name claims if MAX_NAME_LEN
        // ever moves.
        let name = "a".repeat(MAX_NAME_LEN);
        let mut record = record_on_port(8101, None);
        record.revisions = vec![RevisionRecord {
            config: serde_json::Value::Null,
            id: "b".into(),
            weight: 1,
            replicas: 1,
            ports: vec![8201],
            path: None,
            command: None,
            env_file: None,
        }];
        config.projects.insert(name.clone(), record);

        // Both parts are individually legal; only their combination breaks the limit.
        assert!(validate_name(&name).is_ok());
        assert!(validate_name("b").is_ok());
        let err = validate_revisions(&config).unwrap_err().to_string();
        assert!(err.contains("instance id"), "unhelpful message: {err}");
        assert!(err.contains("characters"), "unhelpful message: {err}");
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
