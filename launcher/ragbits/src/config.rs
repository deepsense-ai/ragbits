//! Launcher configuration: one project in `config.toml`, plus the state dir for logs.
//!
//! The configured **project** is the directory the launcher runs as a whole, not an *agent*,
//! which is a definition inside one (`launcher/CONTEXT.md`).
//!
//! Each deployment owns one project. Configuration and runtime state default to the project
//! directory; `RAGBITS_HOME` explicitly selects a different deployment home.

use std::fs;
use std::net::{IpAddr, Ipv4Addr};
use std::path::{Path, PathBuf};
use std::time::Duration;

use anyhow::{bail, Context, Result};
use serde::{Deserialize, Serialize};

use crate::brand;

pub const DEFAULT_SERVER_PORT: u16 = 8000;
/// Default local upstream port.
pub const FIRST_PROJECT_PORT: u16 = 8101;
/// How long a launcher sign-in lasts when `[server.console_auth] session_ttl_hours` is unset: the
/// same day `rb2-auth` gives a project session by default.
pub const DEFAULT_SESSION_TTL_HOURS: u32 = 24;
/// [`DEFAULT_SESSION_TTL_HOURS`] as a [`Duration`].
pub const DEFAULT_SESSION_TTL: Duration =
    Duration::from_secs(DEFAULT_SESSION_TTL_HOURS as u64 * 60 * 60);
/// The ceiling on `session_ttl_hours`: ninety days. A longer-lived cookie is a standing credential
/// rather than a session, and revocation is then the only thing that ends it.
pub const MAX_SESSION_TTL_HOURS: u32 = 90 * 24;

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
    /// `[storage]` — the deployment's one store (ADR 0239): the project host's record and the
    /// launcher's own state. Absent means redb files behind one host.
    #[serde(default, skip_serializing_if = "is_default")]
    pub storage: StorageConfig,
    /// `[execution]` — the project's execution policy, sent to the provider as each revision's
    /// `execution` (`contract/execution-provider/v3.md`). Absent means pooled, one worker, no
    /// budgets.
    #[serde(default, skip_serializing_if = "is_default")]
    pub execution: ExecutionConfig,
    /// The deployment's one project, read from configuration on every start. `None` for a file
    /// with no `[project]` outside a project directory — the CLI against a remote launcher, a
    /// home that has not been set up; `server::up` refuses to start without one.
    #[serde(default, rename = "project", skip_serializing_if = "Option::is_none")]
    pub project: Option<Project>,
}

impl Config {
    /// Whether the deployment's project withholds conversation content (ADR 0231).
    pub fn withholds_conversations(&self) -> bool {
        self.project.as_ref().is_some_and(|project| project.record.withhold_conversations)
    }

    /// The project's name, when there is one.
    pub fn project_name(&self) -> Option<&str> {
        self.project.as_ref().map(|project| project.name.as_str())
    }

    /// The project's record, when `name` is the project's name: a path or a token naming another
    /// project names nothing this launcher serves.
    pub fn record(&self, name: &str) -> Option<&ProjectRecord> {
        self.project.as_ref().filter(|project| project.name == name).map(|project| &project.record)
    }

    /// Whether `name` is this launcher's project.
    pub fn serves(&self, name: &str) -> bool {
        self.record(name).is_some()
    }

    /// Make `record` the project, under `name`.
    pub fn set_project(&mut self, name: impl Into<String>, record: ProjectRecord) {
        self.project = Some(Project { name: name.into(), record });
    }
}

/// The `[project]` table: its name and everything else about it.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Project {
    /// Optional for a local project: `load_at` names an unnamed one after its directory
    /// (`infer_name`); until then it is the empty string.
    #[serde(default, deserialize_with = "project_name")]
    pub name: String,
    #[serde(flatten)]
    pub record: ProjectRecord,
}

fn project_name<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> std::result::Result<String, D::Error> {
    let name = String::deserialize(deserializer)?;
    if !name.is_empty() {
        validate_name(&name).map_err(serde::de::Error::custom)?;
    }
    Ok(name)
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

/// `[server.console_auth]` — the redirect providers the console offers, and how long a sign-in
/// lasts.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ConsoleAuthConfig {
    #[serde(default)]
    pub allowed_domains: Vec<String>,
    #[serde(default)]
    pub providers: Vec<ConsoleProviderConfig>,
    /// The lifetime of every launcher session, in hours — password and redirect sign-ins alike,
    /// and the application's session too, since it is the same one. Both the
    /// session row's expiry and every session cookie's `Max-Age` are this value, so the two cannot
    /// disagree. Defaults to [`DEFAULT_SESSION_TTL_HOURS`]; at most [`MAX_SESSION_TTL_HOURS`].
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub session_ttl_hours: Option<u32>,
}

impl ConsoleAuthConfig {
    pub fn validate(&self) -> Result<()> {
        if let Some(hours) = self.session_ttl_hours {
            if hours == 0 || hours > MAX_SESSION_TTL_HOURS {
                bail!(
                    "server.console_auth.session_ttl_hours must be between 1 and \
                     {MAX_SESSION_TTL_HOURS} (90 days), got {hours}"
                );
            }
        }
        Ok(())
    }
}

impl ServerConfig {
    /// How long a session minted now lives: the row's expiry and the cookie's `Max-Age` alike.
    pub fn session_ttl(&self) -> Duration {
        self.console_auth
            .as_ref()
            .and_then(|auth| auth.session_ttl_hours)
            .map_or(DEFAULT_SESSION_TTL, |hours| Duration::from_secs(u64::from(hours) * 60 * 60))
    }
}

/// What kind of sign-in a `[[server.console_auth.providers]]` entry is.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum ConsoleProviderKind {
    /// An OIDC issuer the launcher runs the redirect flow against (ADR 0068).
    #[default]
    Oidc,
    /// The developer sign-in (ADR 0167): no issuer, the person is whoever the sign-in page says.
    /// Refused at boot unless the launcher is bound to and served on loopback.
    Developer,
    /// Sign in with GitHub (ADR 0276): OAuth 2.0 with no ID token, so identity is read from
    /// GitHub's API with the access token the exchange bought. Takes a client and no issuer.
    Github,
}

/// One OIDC issuer the console can sign in against. Only `name` and `issuer` shape the flow; the
/// rest of the endpoints come from the issuer's discovery document (ADR 0050's rule, in Rust).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ConsoleProviderConfig {
    /// One path-safe word; it is the `{provider}` in `/api/auth/login/{provider}`.
    pub name: String,
    /// `oidc` (the default), `developer` (ADR 0167), which takes no issuer or client, or `github`
    /// (ADR 0276), which takes a client and no issuer.
    #[serde(default, skip_serializing_if = "is_oidc")]
    pub kind: ConsoleProviderKind,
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
    /// The ID-token claim that names the person, instead of `sub` (ADR 0237). For an issuer whose
    /// `sub` is not the stable id — Entra's is pairwise per app registration, so it is `oid` there.
    /// The claim must be a non-empty string, or the sign-in is refused.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub subject_claim: Option<String>,
    /// Address domains this issuer's administrator controls, whose addresses count as verified when
    /// the token does not say so itself (ADR 0237). For an issuer that never emits `email_verified`
    /// (Entra) — a domain listed here is a statement that this issuer cannot mint an address in it
    /// for somebody who does not hold it.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub verified_email_domains: Vec<String>,
    /// Verified ID-token claims handed to the application's login hook as `forwarded_claims`
    /// (ADR 0237): a tenant id, an object id, groups or app roles the application maps. Only the
    /// named claims, and never into a launcher session.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub forward_claims: Vec<String>,
    /// `kind = "github"` only (ADR 0276): the one GitHub organization whose active members this
    /// provider admits. The launcher then asks for `read:org`, checks the membership itself and
    /// forwards the organization to the application's hook as the `organization` claim.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub organization: Option<String>,
}

fn is_oidc(kind: &ConsoleProviderKind) -> bool {
    *kind == ConsoleProviderKind::Oidc
}

/// The developer sign-in is for a laptop (ADR 0167): it signs anyone in as anyone, so a
/// deployment that declares it must be one only this machine can reach — a loopback bind, and no
/// `public_url` naming another host. Refused at boot rather than hidden, so the operator who wrote
/// the entry learns why it is not on the sign-in page.
pub fn refuse_remote_developer_sign_in(server: &ServerConfig) -> Result<()> {
    let Some(auth) = &server.console_auth else {
        return Ok(());
    };
    for provider in auth.providers.iter().filter(|p| p.kind == ConsoleProviderKind::Developer) {
        let name = provider.name.trim();
        if !server.bind.is_loopback() {
            bail!(
                "console sign-in provider {name:?} is a developer sign-in, which is served on \
                 loopback only; server.bind is {}",
                server.bind
            );
        }
        if let Some(url) = &server.public_url {
            let host = url.parse::<hyper::Uri>().ok().and_then(|uri| uri.host().map(str::to_owned));
            if !host.as_deref().is_some_and(host_is_local) {
                bail!(
                    "console sign-in provider {name:?} is a developer sign-in, which is served on \
                     loopback only; server.public_url is {url:?}"
                );
            }
        }
        if !provider.issuer.trim().is_empty()
            || !provider.client_id.trim().is_empty()
            || provider.client_secret.is_some()
            || provider.scopes.is_some()
            || provider.audience.is_some()
        {
            bail!(
                "console sign-in provider {name:?} is a developer sign-in and takes no issuer, \
                 client_id, client_secret, scopes or audience"
            );
        }
    }
    Ok(())
}

/// A GitHub sign-in (ADR 0276) has fixed endpoints and no ID token, so every setting that shapes
/// discovery or token verification is meaningless on it. Refused at boot rather than ignored, so
/// an operator who set `audience` or `subject_claim` learns it does nothing here. `organization`
/// is the reverse: it means something on a GitHub entry only.
pub fn refuse_misplaced_github_settings(server: &ServerConfig) -> Result<()> {
    let Some(auth) = &server.console_auth else {
        return Ok(());
    };
    for provider in &auth.providers {
        let name = provider.name.trim();
        if provider.kind != ConsoleProviderKind::Github {
            if provider.organization.is_some() {
                bail!(
                    "console sign-in provider {name:?} sets organization, which only a \
                     kind = \"github\" provider takes"
                );
            }
            continue;
        }
        if !provider.issuer.trim().is_empty()
            || provider.audience.is_some()
            || provider.subject_claim.is_some()
            || provider.clock_skew_secs.is_some()
            || provider.jwks_cache_secs.is_some()
            || provider.jwks_min_refetch_secs.is_some()
            || !provider.verified_email_domains.is_empty()
            || !provider.forward_claims.is_empty()
        {
            bail!(
                "console sign-in provider {name:?} is a GitHub sign-in, which has no ID token: it \
                 takes no issuer, audience, subject_claim, clock_skew_secs, jwks_cache_secs, \
                 jwks_min_refetch_secs, verified_email_domains or forward_claims"
            );
        }
        if let Some(organization) = provider.organization.as_deref() {
            if !crate::console_github::organization_login_ok(organization.trim()) {
                bail!(
                    "console sign-in provider {name:?}: {organization:?} is not a GitHub \
                     organization login"
                );
            }
        }
    }
    Ok(())
}

impl Config {
    /// Where a browser reaches this launcher: `[server] public_url`, else [`loopback_origin`].
    pub fn browser_url(&self) -> String {
        self.server
            .public_url
            .clone()
            .unwrap_or_else(|| loopback_origin(self.server.port))
            .trim_end_matches('/')
            .to_string()
    }

    /// Where an instance reaches this launcher — for the per-project configuration it reads at boot
    /// (`crate::project_config`) and the placement handoff its host calls (`crate::scheduler::api`).
    ///
    /// `[server] public_url`, which a non-loopback bind must set anyway; else loopback, which is
    /// right for the local provider and the only honest guess elsewhere.
    pub fn instance_facing_url(&self) -> String {
        self.server
            .public_url
            .clone()
            .unwrap_or_else(|| format!("http://127.0.0.1:{}", self.server.port))
            .trim_end_matches('/')
            .to_string()
    }
}

/// The environment variable a deployment injects the record-store DSN through, so the credential
/// never lands in `config.toml` (`[storage] dsn` is the fallback for a development file).
pub const ENV_STORAGE_DSN: &str = "RAGBITS_DB_DSN";
/// The rest of `[storage]` as a project host reads it (`rb2.config.StorageConfig.from_env`).
pub const ENV_STORAGE_BACKEND: &str = "RAGBITS_DB_BACKEND";
pub const ENV_STORAGE_PATH: &str = "RAGBITS_DB_PATH";
pub const ENV_STORAGE_SCHEMA: &str = "RAGBITS_POSTGRES_SCHEMA";
pub const ENV_STORAGE_POOL_SIZE: &str = "RAGBITS_DB_POOL_SIZE";
pub const ENV_STORAGE_AUTHORITY: &str = "RAGBITS_STORAGE_AUTHORITY";
/// The default connection budget one host holds against PostgreSQL when the deployment states none.
pub const DEFAULT_DB_POOL_SIZE: u32 = 8;
/// The design's idle timeout for a dedicated runtime: fifteen minutes with no turn running.
pub const DEFAULT_IDLE_TIMEOUT_S: u64 = 900;

/// `[storage]` — the deployment's one store (ADR 0239): which engine holds the project host's
/// record (ADR 0127; `rb2.config.StorageConfig` is the same table on the Python side) and the
/// launcher's own state beside it.
///
/// - `backend = "redb"` (the default when the table is absent) is the embedded engine: the host's
///   record in `state/ragbits.redb`, the launcher's state in `state/registry.redb`. One host on this
///   machine; a revision with more than one host replica, or a remote provider, is refused.
/// - `"sqlite"` is the same shape with the record in a SQLite file (`state/ragbits.sqlite`).
/// - `"postgres"` is the shared store: the record in `schema`, the launcher's state in
///   `launcher_schema` of the same database, and nothing durable on the launcher's volume. Its DSN
///   comes from `RAGBITS_DB_DSN` in the environment, else `dsn` here.
#[derive(Debug, Clone, PartialEq, Default, Serialize, Deserialize)]
pub struct StorageConfig {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub backend: Option<StorageBackend>,
    /// The record file of a file backend. Host paths only: an agent runtime never receives one.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub path: Option<PathBuf>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub dsn: Option<String>,
    /// The PostgreSQL schema of the host's record (`ragbits` when unset).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub schema: Option<String>,
    /// The PostgreSQL schema of the launcher's own state (`<schema>_launcher` when unset).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub launcher_schema: Option<String>,
    /// Connections one host may hold against PostgreSQL. Required off loopback.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pool_size: Option<u32>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum StorageBackend {
    #[default]
    Redb,
    Sqlite,
    Postgres,
}

impl StorageBackend {
    pub fn as_str(self) -> &'static str {
        match self {
            StorageBackend::Redb => "redb",
            StorageBackend::Sqlite => "sqlite",
            StorageBackend::Postgres => "postgres",
        }
    }

    /// The record file's name in `state/` for a file backend.
    fn file_name(self) -> Option<&'static str> {
        match self {
            StorageBackend::Redb => Some("ragbits.redb"),
            StorageBackend::Sqlite => Some("ragbits.sqlite"),
            StorageBackend::Postgres => None,
        }
    }
}

impl StorageConfig {
    pub fn backend(&self) -> StorageBackend {
        self.backend.unwrap_or_default()
    }

    /// How many host processes may open this store at once: one for a file, no bound for Postgres.
    pub fn max_host_owners(&self) -> Option<u16> {
        match self.backend() {
            StorageBackend::Postgres => None,
            StorageBackend::Redb | StorageBackend::Sqlite => Some(1),
        }
    }

    /// The Postgres DSN: the environment first, the file second. `Err` names both.
    pub fn resolved_dsn(&self) -> Result<String> {
        if let Ok(dsn) = std::env::var(ENV_STORAGE_DSN) {
            if !dsn.trim().is_empty() {
                return Ok(dsn);
            }
        }
        match &self.dsn {
            Some(dsn) if !dsn.trim().is_empty() => Ok(dsn.clone()),
            _ => bail!(
                "[storage] backend = \"postgres\" needs a DSN: set {ENV_STORAGE_DSN} (preferred) or [storage] dsn"
            ),
        }
    }

    /// The host record's PostgreSQL schema.
    pub fn record_schema(&self) -> &str {
        self.schema.as_deref().unwrap_or("ragbits")
    }

    /// The launcher's PostgreSQL schema: stated, else the record schema's with `_launcher`, so two
    /// deployments sharing a database with different record schemas never share launcher state.
    pub fn launcher_schema(&self) -> String {
        self.launcher_schema.clone().unwrap_or_else(|| format!("{}_launcher", self.record_schema()))
    }

    /// Read by the scheduler as the deployment's claim budget per host (`crate::scheduler`).
    pub fn pool_size(&self) -> u32 {
        self.pool_size.unwrap_or(DEFAULT_DB_POOL_SIZE)
    }

    /// The record file a file deployment opens: `path`, else `state/ragbits.<engine>` in the home.
    /// Always absolute — a relative `path` is the launcher's working directory's, like `RAGBITS_HOME`
    /// — since the project host is started in its own project directory and must open this file.
    pub fn file_path(&self) -> Result<Option<PathBuf>> {
        let Some(name) = self.backend().file_name() else { return Ok(None) };
        Ok(Some(match &self.path {
            Some(path) => std::path::absolute(path)?,
            None => home_dir()?.join("state").join(name),
        }))
    }

    /// Keep an existing deployment on the engine its record was written with. redb is the default
    /// for a *new* deployment; a home that already holds the SQLite record an earlier default
    /// wrote — `state/ragbits.sqlite`, or the per-project `state/ragbits.<project>.sqlite` from when a
    /// launcher could front several — stays on SQLite and keeps reading that file.
    pub fn settle(&mut self, project: &str) -> Result<()> {
        if self.path.is_some() || !matches!(self.backend, None | Some(StorageBackend::Sqlite)) {
            return Ok(());
        }
        let state = home_dir()?.join("state");
        if self.backend.is_none() && state.join("ragbits.redb").exists() {
            return Ok(());
        }
        let found = [state.join("ragbits.sqlite"), state.join(format!("ragbits.{project}.sqlite"))]
            .into_iter()
            .find(|file| file.exists());
        if let Some(file) = found {
            if self.backend.is_none() {
                tracing::info!(file = %file.display(), "keeping the existing SQLite record store");
            }
            self.backend = Some(StorageBackend::Sqlite);
            self.path = Some(file);
        }
        Ok(())
    }

    /// The environment the project host needs to open this deployment's record store (ADR 0127).
    pub fn host_env(&self) -> Result<Vec<(&'static str, String)>> {
        let backend = self.backend();
        let mut env = vec![(ENV_STORAGE_BACKEND, backend.as_str().to_owned())];
        match backend {
            StorageBackend::Redb | StorageBackend::Sqlite => {
                if let Some(path) = self.file_path()? {
                    env.push((ENV_STORAGE_PATH, path.to_string_lossy().into_owned()));
                }
                // The host owns the record whichever engine holds it; redb alone would otherwise
                // be read as the retired per-instance mode.
                env.push((ENV_STORAGE_AUTHORITY, "host".to_owned()));
            }
            StorageBackend::Postgres => {
                env.push((ENV_STORAGE_DSN, self.resolved_dsn()?));
                if let Some(schema) = &self.schema {
                    env.push((ENV_STORAGE_SCHEMA, schema.clone()));
                }
                env.push((ENV_STORAGE_POOL_SIZE, self.pool_size().to_string()));
            }
        }
        Ok(env)
    }
}

/// What engine wrote the file at `path`, from its first bytes: `Some("redb")`, `Some("sqlite")`,
/// `Some("empty")`, `Some("unknown")`, or `None` when there is no file.
pub fn sniff_file_engine(path: &Path) -> Option<&'static str> {
    use std::io::Read;
    let mut file = fs::File::open(path).ok()?;
    let mut head = [0u8; 16];
    let n = file.read(&mut head).ok()?;
    Some(if n == 0 {
        "empty"
    } else if head.starts_with(b"SQLite format 3\0") {
        "sqlite"
    } else if head.starts_with(b"redb") {
        "redb"
    } else {
        "unknown"
    })
}

/// `[execution]` — the project's execution policy (its agents share one policy at the launcher; a
/// finer per-agent split is the Python side's `rb2.config.execution_policy(overrides)`).
#[derive(Debug, Clone, PartialEq, Default, Serialize, Deserialize)]
pub struct ExecutionConfig {
    #[serde(flatten)]
    pub defaults: ExecutionPolicy,
    /// `[execution.projects.<name>]`, from when one launcher fronted several projects. Read only to
    /// be refused with the fix (`validate_storage_execution`), never applied.
    #[serde(default, rename = "projects", skip_serializing)]
    pub retired_projects: Option<toml::Table>,
}

/// One execution policy as `config.toml` spells it; `None` inherits (from the deployment default,
/// and for the deployment default from the contract's own defaults).
#[derive(Debug, Clone, PartialEq, Default, Serialize, Deserialize)]
pub struct ExecutionPolicy {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mode: Option<ExecutionMode>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub idle_timeout_s: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pool_size: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_runtimes: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_active_turns: Option<u32>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum ExecutionMode {
    #[default]
    Pooled,
    Conversation,
    User,
}

impl ExecutionMode {
    /// Every mode, in the order the operator surface shows them. The scheduler counts runtimes
    /// per mode over this, so a mode with none reads as zero rather than as absent.
    pub const ALL: [ExecutionMode; 3] =
        [ExecutionMode::Pooled, ExecutionMode::Conversation, ExecutionMode::User];

    pub fn as_str(self) -> &'static str {
        match self {
            ExecutionMode::Pooled => "pooled",
            ExecutionMode::Conversation => "conversation",
            ExecutionMode::User => "user",
        }
    }

    pub fn is_dedicated(self) -> bool {
        !matches!(self, ExecutionMode::Pooled)
    }
}

/// A fully resolved policy: what the provider is sent as a revision's `execution`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct ResolvedExecutionPolicy {
    pub mode: ExecutionMode,
    pub idle_timeout_s: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pool_size: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub max_runtimes: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub max_active_turns: Option<u32>,
}

impl ExecutionConfig {
    /// The project's policy: what `[execution]` states over the contract's defaults.
    pub fn resolve(&self) -> ResolvedExecutionPolicy {
        let stated = &self.defaults;
        let mode = stated.mode.unwrap_or_default();
        ResolvedExecutionPolicy {
            mode,
            idle_timeout_s: stated.idle_timeout_s.unwrap_or(DEFAULT_IDLE_TIMEOUT_S),
            pool_size: if mode.is_dedicated() { None } else { Some(stated.pool_size.unwrap_or(1)) },
            max_runtimes: stated.max_runtimes,
            max_active_turns: stated.max_active_turns,
        }
    }
}

/// Refuse a `[storage]` / `[execution]` configuration that cannot work, before anything is applied
/// (migration plan T04). `provider_modes` is what the active provider advertised in
/// `get_capabilities().modes` once it is known; `None` skips that one check (a registration made
/// before boot), and the boot re-runs this with the answer. `production` is the same question the
/// admin-auth rule asks — is the server reachable off loopback — and is what makes an unstated
/// budget an error rather than a default.
/// `skip_serializing_if` for tables a `config.toml` never asked for.
fn is_default<T: Default + PartialEq>(value: &T) -> bool {
    *value == T::default()
}

pub fn validate_storage_execution(
    config: &Config,
    provider_modes: Option<&[ExecutionMode]>,
) -> Result<()> {
    let storage = &config.storage;
    let backend = storage.backend();
    let production = !config.server.bind.is_loopback();
    let remote_provider = matches!(config.provider, ProviderConfig::Remote(_));

    match backend {
        StorageBackend::Postgres => {
            if storage.path.is_some() {
                bail!("[storage] backend = \"postgres\" cannot be combined with [storage] path");
            }
            storage.resolved_dsn()?;
            crate::store::validate_schema(storage.record_schema()).context("[storage] schema")?;
            let launcher = storage.launcher_schema();
            crate::store::validate_schema(&launcher).context("[storage] launcher_schema")?;
            if launcher == storage.record_schema() {
                bail!(
                    "[storage] launcher_schema and schema are both {launcher:?}; the launcher's state \
                     and the project's record each need their own schema"
                );
            }
            if production && storage.pool_size.is_none() {
                bail!(
                    "a non-loopback server.bind must state the host connection budget: set [storage] pool_size \
                     (the local default is {DEFAULT_DB_POOL_SIZE})"
                );
            }
        }
        StorageBackend::Redb | StorageBackend::Sqlite => {
            if storage.dsn.is_some()
                || storage.schema.is_some()
                || storage.launcher_schema.is_some()
                || storage.pool_size.is_some()
            {
                bail!(
                    "[storage] dsn / schema / launcher_schema / pool_size require backend = \"postgres\""
                );
            }
            if remote_provider {
                bail!(
                    "[storage] backend = \"{}\" is one file behind one host on this machine; a remote execution \
                     provider runs hosts elsewhere — use backend = \"postgres\"",
                    backend.as_str()
                );
            }
            if let Some(path) = storage.file_path()? {
                match sniff_file_engine(&path) {
                    Some(engine) if engine == backend.as_str() || engine == "empty" => {}
                    Some("unknown") => bail!(
                        "{} exists and is not a {} database; refusing to overwrite it",
                        path.display(),
                        backend.as_str()
                    ),
                    Some(engine) => bail!(
                        "{} is an existing {engine} file offered to the {} backend; ragbits never converts a store in \
                         place — set backend = \"{engine}\", or import it into a new file and point [storage] path at that",
                        path.display(),
                        backend.as_str()
                    ),
                    None => {}
                }
            }
            if let (Some(max), Some(Project { name, record })) =
                (storage.max_host_owners(), &config.project)
            {
                for revision in &record.revisions {
                    if revision.replicas > max {
                        bail!(
                            "project {name:?} revision {:?}: [storage] backend = \"{}\" admits one host owner, \
                             the revision asks for {} host replicas — use backend = \"postgres\"",
                            revision.id,
                            backend.as_str(),
                            revision.replicas
                        );
                    }
                }
            }
        }
    }
    if config.execution.retired_projects.is_some() {
        bail!(
            "[execution.projects.<name>] is retired: a launcher runs one project — move its settings \
             into [execution]"
        );
    }
    {
        let policy = config.execution.resolve();
        let label = "[execution]";
        if policy.idle_timeout_s == 0 {
            bail!("{label} idle_timeout_s must be at least 1");
        }
        if let Some(0) = policy.pool_size {
            bail!("{label} pool_size must be at least 1");
        }
        if policy.mode.is_dedicated() {
            // A dedicated override inherits nothing from a pooled deployment default's pool_size;
            // only a pool_size stated on this very policy is a contradiction.
            if matches!(config.execution.defaults.pool_size, Some(n) if n != 1) {
                bail!(
                    "{label} pool_size applies to pooled execution only; mode is \"{}\"",
                    policy.mode.as_str()
                );
            }
        }
        if matches!(policy.max_runtimes, Some(0)) || matches!(policy.max_active_turns, Some(0)) {
            bail!("{label} max_runtimes and max_active_turns must be at least 1");
        }
        if let Some(modes) = provider_modes {
            if !modes.contains(&policy.mode) {
                let advertised: Vec<&str> = modes.iter().map(|m| m.as_str()).collect();
                bail!(
                    "{label} mode = \"{}\" is not supported by the active execution provider (it advertises {advertised:?}); \
                     a provider must reject a mode it cannot honour, so the launcher does first",
                    policy.mode.as_str()
                );
            }
        }
        if policy.mode == ExecutionMode::User && config.server.admin_auth.is_none() && production {
            bail!(
                "{label} mode = \"user\" keys a runtime by the authenticated user and needs a stable authenticated \
                 principal; a non-loopback launcher without server.admin_auth has none"
            );
        }
        if production && (policy.max_runtimes.is_none() || policy.max_active_turns.is_none()) {
            bail!(
                "a non-loopback server.bind must state its execution budgets: set {label} max_runtimes and max_active_turns"
            );
        }
    }
    Ok(())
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
    /// `withhold_conversations = true`: this deployment keeps conversation content from the
    /// console (ADR 0231). No route reading transcripts, blobs, conversation indexes or history
    /// tables is answered, `admin:conversations:read` leaves the catalogue, and every principal —
    /// `admin:*`, an edge-asserted administrator and break-glass included — carries a deny for it.
    /// Declared here so the launcher holds without the application; the application's own
    /// `withhold_conversations()` is the guarantee at the host.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub withhold_conversations: bool,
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

/// The address users chat with the project at: the launcher's root, where it is always served —
/// never the upstream port, which is an internal detail.
pub fn chat_url_at(server_port: u16, public_url: Option<&str>) -> String {
    match public_url {
        Some(origin) => format!("{}/", origin.trim_end_matches('/')),
        None => format!("{}/", loopback_origin(server_port)),
    }
}

/// The origin a browser reaches a launcher at when the deployment states no `public_url`.
///
/// One spelling of loopback, because `localhost` and `127.0.0.1` are two cookie jars: a session set
/// on one is never sent to the other, and a redirect URI built on one returns the browser to the
/// other without its state cookie. `localhost`, because that is the spelling OAuth clients register
/// for local development. Requests that navigate to another spelling are sent here
/// (`admin::canonical_loopback`); calls from processes on this machine keep using `127.0.0.1`
/// ([`Config::instance_facing_url`]), the address the launcher actually binds.
pub fn loopback_origin(server_port: u16) -> String {
    format!("http://localhost:{server_port}")
}

/// The CORS allowlist to hand a project whose chat URL a browser reaches from somewhere other than
/// the developer's own machine — `None` on a local one, where the serve layer's dev default is
/// already right and nothing needs saying.
///
/// The launcher serves its one project at its own root, so same-origin is the whole truth here and
/// the answer is that origin. ragbits refuses to boot with the allowlist left at its localhost dev
/// default off a local `BASE_URL` (ADR 0052) — credential-allowing two ports anything on a
/// signed-in user's machine can bind — and this is the launcher answering for the deployment whose
/// URL it just computed, rather than handing every publicly-reached project a boot error. Exported before the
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
    // `Uri::port_u16` reports the port as written and normalizes nothing, so a public URL written as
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
/// and the project's declared `env`, each agent's state dir with the embedded database of every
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
    project_dir_from(cwd).join(".ragbits")
}

/// The project directory the launcher was started in: the nearest ancestor of the working
/// directory that holds a project, or the working directory itself.
pub fn project_dir() -> Result<PathBuf> {
    Ok(project_dir_from(&std::env::current_dir()?))
}

fn project_dir_from(cwd: &Path) -> PathBuf {
    for dir in cwd.ancestors() {
        if dir.join(".ragbits").is_dir()
            || dir.join(PROJECT_CONFIG_FILE).is_file()
            || dir.join("pyproject.toml").is_file()
            || dir.join(IMPLICIT_MAIN_FILE).is_file()
            || dir.join("Cargo.toml").is_file()
            || dir.join(".git").exists()
        {
            return dir.to_path_buf();
        }
    }
    cwd.to_path_buf()
}

/// The configuration a project checks in beside its code, found without `RAGBITS_CONFIG`.
pub const PROJECT_CONFIG_FILE: &str = "ragbits.toml";
/// The main file whose presence makes a directory a project with no configuration at all: the
/// default `command` runs it.
const IMPLICIT_MAIN_FILE: &str = "server.py";

/// Validate the complete set, including declarations and persisted registrations, before writes.
/// `RAGBITS_CONFIG` when set, else the project's own `ragbits.toml`, else `$RAGBITS_HOME/config.toml`.
/// None of them has to exist (`load`).
pub fn config_path() -> Result<PathBuf> {
    match std::env::var_os("RAGBITS_CONFIG") {
        Some(path) if path.is_empty() => bail!("RAGBITS_CONFIG must not be empty"),
        Some(path) => Ok(std::env::current_dir()?.join(path)),
        None => {
            let checked_in = project_dir()?.join(PROJECT_CONFIG_FILE);
            if checked_in.is_file() {
                return Ok(checked_in);
            }
            Ok(home_dir()?.join("config.toml"))
        }
    }
}

/// Where per-agent logs land (`state/agents/<name>.log` under the home).
pub fn agent_log_path(name: &str) -> Result<PathBuf> {
    Ok(home_dir()?.join("state").join("agents").join(format!("{name}.log")))
}

/// Where the local provider records an instance's process group (`state/agents/<name>.pid`
/// under the home), so the next launcher can reclaim a group an unclean exit left behind.
pub fn agent_pid_path(name: &str) -> Result<PathBuf> {
    Ok(home_dir()?.join("state").join("agents").join(format!("{name}.pid")))
}

/// Per-agent state directory (`state/agents/<name>/` under the home) — exported to the agent
/// server as `RAGBITS_STATE_DIR`; its embedded database file lives inside.
pub fn agent_state_dir(name: &str) -> Result<PathBuf> {
    Ok(home_dir()?.join("state").join("agents").join(name))
}

/// Where earlier launchers kept the console's saved dashboard layouts
/// (`state/analytics-layouts.json` under the home), imported into the store once — see
/// `analytics_layout`.
pub fn analytics_layouts_path() -> Result<PathBuf> {
    Ok(home_dir()?.join("state").join("analytics-layouts.json"))
}

/// Default unix socket for an agent (`state/agents/<name>.sock` under the home).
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
/// (ADR 0026). Images are built outside the launcher and pushed to the *provider's* registry
/// (ADR 0028, ADR 0130). A file that still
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

/// The configuration, with its project. A local launcher needs no file to have one: with no
/// `[project]`, a project directory holding a `server.py` is the project (`implicit_project`).
pub fn load() -> Result<Config> {
    let mut config = load_at(&config_path()?)?;
    if config.project.is_none() && matches!(config.provider, ProviderConfig::Local) {
        if let Some((name, record)) = implicit_project(&project_dir()?)? {
            config.set_project(name, record);
        }
    }
    apply_port_overrides(&mut config, |key| std::env::var(key).ok())?;
    Ok(config)
}

/// `RAGBITS_PORT` and `RAGBITS_PROJECT_PORT` over the file's ports. Read in `load`, so every command
/// run in the same environment — `up`, `status`, `stop` — agrees on where the launcher is.
fn apply_port_overrides(config: &mut Config, var: impl Fn(&str) -> Option<String>) -> Result<()> {
    let port = |key: &str| -> Result<Option<u16>> {
        match var(key).filter(|v| !v.is_empty()) {
            None => Ok(None),
            Some(raw) => match raw.parse::<u16>() {
                Ok(port) if port != 0 => Ok(Some(port)),
                _ => bail!("{key}={raw:?} is not a port"),
            },
        }
    };
    if let Some(server) = port(brand::ENV_SERVER_PORT)? {
        config.server.port = server;
    }
    if let Some(project) = port(brand::ENV_PROJECT_PORT)? {
        if !matches!(config.provider, ProviderConfig::Local) {
            bail!("{} applies to a local project only", brand::ENV_PROJECT_PORT);
        }
        if let Some(p) = &mut config.project {
            p.record.port = project;
        }
        validate_ports(config)?;
    }
    Ok(())
}

/// The project a directory is on its own: every `[project]` field at its default, which runs
/// `uv run server.py` there. `None` when it has no `server.py` — then the defaults would start
/// nothing, and only a configured `command` can say what does.
fn implicit_project(dir: &Path) -> Result<Option<(String, ProjectRecord)>> {
    if !dir.join(IMPLICIT_MAIN_FILE).is_file() {
        return Ok(None);
    }
    // An empty table: every field at its serde default, exactly as an empty `[project]` reads.
    let mut record: ProjectRecord = toml::from_str("")?;
    record.path = dir.canonicalize().context("resolving the project directory")?;
    complete_local_project(&mut record);
    let name = infer_name(&record.path)?;
    Ok(Some((name, record)))
}

/// Fill the local `[project]` fields left unset with what the directory says: the framework its
/// dependencies name, its `.env` when there is one, the first upstream port.
fn complete_local_project(record: &mut ProjectRecord) {
    if record.framework.is_empty() {
        record.framework = sniff_framework(&record.path).unwrap_or_default();
    }
    if record.env_file.is_none() && record.path.join(".env").is_file() {
        record.env_file = Some(".env".into());
    }
    if record.port == 0 {
        record.port = FIRST_PROJECT_PORT;
    }
}

/// An unnamed project's name: its `pyproject.toml`'s `[project] name`, else its directory's, both
/// folded into the name charset (`internal_rag` → `internal-rag`).
fn infer_name(dir: &Path) -> Result<String> {
    let declared = fs::read_to_string(dir.join("pyproject.toml"))
        .ok()
        .and_then(|raw| toml::from_str::<toml::Table>(&raw).ok())
        .and_then(|table| table.get("project")?.get("name")?.as_str().map(str::to_owned));
    let raw = declared
        .or_else(|| dir.file_name().map(|name| name.to_string_lossy().into_owned()))
        .unwrap_or_default();
    let mut name = String::new();
    for c in raw.to_ascii_lowercase().chars() {
        let c = if c.is_ascii_lowercase() || c.is_ascii_digit() { c } else { '-' };
        if !(c == '-' && (name.is_empty() || name.ends_with('-'))) {
            name.push(c);
        }
    }
    name.truncate(MAX_NAME_LEN);
    let name = name.trim_end_matches('-').to_string();
    validate_name(&name)
        .with_context(|| format!("naming the project in {} — set [project] name", dir.display()))?;
    Ok(name)
}

fn load_at(path: &Path) -> Result<Config> {
    if !path.exists() {
        return Ok(Config::default());
    }
    let raw = fs::read_to_string(path).with_context(|| format!("reading {}", path.display()))?;
    let table: toml::Table = toml::from_str(&raw)?;
    if table.contains_key("projects") || table.contains_key("agents") {
        bail!(
            "{}: replace [projects.<name>] / [agents.<name>] with [project] and name = \"<name>\"; \
             project registration is no longer supported",
            path.display()
        );
    }
    let mut config: Config =
        toml::from_str(&raw).with_context(|| format!("parsing {}", path.display()))?;
    refuse_context_store(&raw).with_context(|| format!("parsing {}", path.display()))?;
    if let Some(auth) = &config.server.console_auth {
        auth.validate()?;
    }
    refuse_remote_developer_sign_in(&config.server)?;
    refuse_misplaced_github_settings(&config.server)?;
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
    if matches!(config.provider, ProviderConfig::Local) {
        let base = path.parent().context("config file has no parent")?;
        if let Some(project) = &mut config.project {
            let record = &mut project.record;
            record.path =
                base.join(&record.path).canonicalize().context("resolving project.path")?;
            if let Some(socket) = &record.socket {
                let socket = record.path.join(socket);
                validate_socket_path(&socket)?;
                record.socket = Some(socket);
            }
            complete_local_project(record);
            if project.name.is_empty() {
                project.name = infer_name(&project.record.path)?;
            }
        }
    } else if config.project_name() == Some("") {
        bail!("[project] name is required: a remote project has no directory to be named after");
    }
    validate_revisions(&config)?;
    validate_env(&config)?;
    validate_ports(&config)?;
    Ok(config)
}

/// Refuse a registry that declares an environment variable the launcher owns. Checked at load like
/// `validate_revisions`, so a hand-edit fails the next `ragbits` invocation with a message rather
/// than handing a project a forged claim about its own deployment.
pub fn validate_env(config: &Config) -> Result<()> {
    if let Some(Project { name, record }) = &config.project {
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
    if let Some(Project { name, record }) = &config.project {
        if record.revisions.is_empty() {
            return Ok(());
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
            for replica in 0..revision.replicas {
                let id = instance_id(name, &revision.id, replica);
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
    let revisions = config.project.as_ref().map_or(0, |project| project.record.revisions.len());
    for index in 0..revisions {
        loop {
            let record = &config.project.as_ref().expect("counted above").record;
            let revision = &record.revisions[index];
            if revision.ports.len() >= revision.replicas as usize {
                break;
            }
            let port = allocate_port(config)?;
            config.project.as_mut().expect("counted above").record.revisions[index]
                .ports
                .push(port);
            changed = true;
        }
    }
    Ok(changed)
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

/// Refuse a project that reserves one port twice — its own and a revision replica's, or two
/// replicas'.
///
/// A collision does not announce itself. The second server to start cannot bind and exits, but the
/// launcher's `/health` probe then reaches the *other* process on that port and reports the dead
/// one healthy — so its requests are served from another process. Failing to boot is the mild
/// outcome.
pub fn validate_ports(config: &Config) -> Result<()> {
    let Some(Project { name, record }) = &config.project else { return Ok(()) };
    let mut seen = std::collections::BTreeSet::new();
    for port in reserved_ports(record) {
        if !seen.insert(port) {
            bail!(
                "project {name:?} reserves port {port} twice — one of its servers cannot bind, \
                 and the launcher would serve it from the other's process"
            );
        }
    }
    Ok(())
}

pub fn allocate_port(config: &Config) -> Result<u16> {
    let first = config
        .project
        .iter()
        .map(|project| &project.record)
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
        // ragbits v1 apps: a project that leaves `framework` unset is recognised by this entry.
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
    fn deployment(storage: &str, execution: &str, projects: &str) -> Config {
        let raw = format!("{storage}\n{execution}\n{projects}");
        toml::from_str(&raw).unwrap()
    }

    #[test]
    fn storage_and_execution_tables_default_to_one_host_owned_file() {
        let config: Config = toml::from_str("").unwrap();
        assert_eq!(config.storage.backend(), StorageBackend::Redb);
        assert_eq!(config.storage.pool_size(), DEFAULT_DB_POOL_SIZE);
        let policy = config.execution.resolve();
        assert_eq!(policy.mode, ExecutionMode::Pooled);
        assert_eq!(policy.idle_timeout_s, DEFAULT_IDLE_TIMEOUT_S);
        assert_eq!(policy.pool_size, Some(1));
        validate_storage_execution(&config, None).unwrap();
        // Round-trips without writing the tables into a file that never asked for them.
        let raw = toml::to_string_pretty(&config).unwrap();
        assert!(!raw.contains("[storage]") && !raw.contains("[execution]"), "{raw}");
    }

    #[test]
    fn port_overrides_replace_the_files_ports_and_refuse_a_non_port() {
        fn vars<'a>(pairs: &'a [(&'a str, &'a str)]) -> impl Fn(&str) -> Option<String> + 'a {
            move |key| pairs.iter().find(|(k, _)| *k == key).map(|(_, v)| v.to_string())
        }
        let ports = |c: &Config| (c.server.port, c.project.as_ref().unwrap().record.port);
        let mut config =
            deployment("", "", "[project]\nname = \"travel\"\npath = \"/tmp/x\"\nport = 8101");
        apply_port_overrides(&mut config, vars(&[])).unwrap();
        assert_eq!(ports(&config), (8000, 8101));

        apply_port_overrides(
            &mut config,
            vars(&[("RAGBITS_PORT", "8001"), ("RAGBITS_PROJECT_PORT", "8102")]),
        )
        .unwrap();
        assert_eq!(ports(&config), (8001, 8102));

        for bad in
            [("RAGBITS_PORT", "0"), ("RAGBITS_PORT", "eighty"), ("RAGBITS_PROJECT_PORT", "70000")]
        {
            let err = apply_port_overrides(&mut config, vars(&[bad])).unwrap_err().to_string();
            assert!(err.contains("is not a port"), "{bad:?} -> {err}");
        }
    }

    #[test]
    fn a_per_project_execution_override_is_refused_with_the_fix() {
        let config = deployment(
            "",
            "[execution]\nmode = \"pooled\"\n[execution.projects.travel]\nmode = \"conversation\"",
            "[project]\nname = \"travel\"\npath = \"/tmp/x\"",
        );
        let err = validate_storage_execution(&config, None).unwrap_err().to_string();
        assert!(err.contains("move its settings into [execution]"), "{err}");
    }

    #[test]
    fn a_storage_table_that_cannot_work_is_refused() {
        for (storage, needle) in [
            ("[storage]\nbackend = \"postgres\"\ndsn = \"postgresql://x\"\npath = \"/tmp/ragbits.sqlite\"", "cannot be combined with [storage] path"),
            ("[storage]\nbackend = \"sqlite\"\ndsn = \"postgresql://x\"", "require backend = \"postgres\""),
            ("[storage]\nbackend = \"sqlite\"\npool_size = 4", "require backend = \"postgres\""),
        ] {
            let config = deployment(storage, "", "");
            let err = validate_storage_execution(&config, None).unwrap_err().to_string();
            assert!(err.contains(needle), "{storage:?} -> {err}");
        }
        let err =
            toml::from_str::<Config>("[storage]\nbackend = \"mysql\"").unwrap_err().to_string();
        assert!(err.contains("mysql") || err.contains("unknown variant"), "{err}");
    }

    #[test]
    fn a_host_is_handed_the_store_the_deployment_names() {
        let storage = StorageConfig {
            backend: Some(StorageBackend::Sqlite),
            path: Some(PathBuf::from("/srv/ragbits/record.sqlite")),
            ..StorageConfig::default()
        };
        assert_eq!(
            storage.host_env().unwrap(),
            vec![
                (ENV_STORAGE_BACKEND, "sqlite".to_owned()),
                (ENV_STORAGE_PATH, "/srv/ragbits/record.sqlite".to_owned()),
                (ENV_STORAGE_AUTHORITY, "host".to_owned()),
            ]
        );

        let storage = StorageConfig {
            backend: Some(StorageBackend::Postgres),
            dsn: Some("postgresql://x".into()),
            schema: Some("travel".into()),
            pool_size: Some(16),
            ..StorageConfig::default()
        };
        let env = storage.host_env().unwrap();
        assert_eq!(env[0], (ENV_STORAGE_BACKEND, "postgres".to_owned()));
        assert!(env.contains(&(ENV_STORAGE_SCHEMA, "travel".to_owned())));
        assert!(env.contains(&(ENV_STORAGE_POOL_SIZE, "16".to_owned())));
        assert!(env.iter().any(|(key, _)| *key == ENV_STORAGE_DSN));
    }

    /// A host runs in its own project directory, so a relative `[storage] path` handed over as
    /// written would open a different file there than the one the deployment named.
    #[test]
    fn a_host_is_handed_an_absolute_store_path() {
        let storage = StorageConfig {
            path: Some(PathBuf::from("state/record.redb")),
            ..StorageConfig::default()
        };
        let env = storage.host_env().unwrap();
        let (_, path) = env.iter().find(|(key, _)| *key == ENV_STORAGE_PATH).unwrap();
        assert_eq!(PathBuf::from(path), std::env::current_dir().unwrap().join("state/record.redb"));
    }

    #[test]
    fn a_postgres_deployment_needs_its_secret_and_states_its_budget_off_loopback() {
        let config = deployment("[storage]\nbackend = \"postgres\"", "", "");
        let err = validate_storage_execution(&config, None).unwrap_err().to_string();
        assert!(err.contains(ENV_STORAGE_DSN), "{err}");
        let config =
            deployment("[storage]\nbackend = \"postgres\"\ndsn = \"postgresql://x\"", "", "");
        validate_storage_execution(&config, None).unwrap();
        // Off loopback the budget is not defaulted.
        let config = deployment(
            "[storage]\nbackend = \"postgres\"\ndsn = \"postgresql://x\"",
            "[execution]\nmax_runtimes = 5\nmax_active_turns = 2",
            "[server]\nbind = \"0.0.0.0\"",
        );
        let err = validate_storage_execution(&config, None).unwrap_err().to_string();
        assert!(err.contains("pool_size"), "{err}");
        let config = deployment(
            "[storage]\nbackend = \"postgres\"\ndsn = \"postgresql://x\"\npool_size = 16",
            "[execution]\nmax_runtimes = 5\nmax_active_turns = 2",
            "[server]\nbind = \"0.0.0.0\"",
        );
        validate_storage_execution(&config, None).unwrap();
    }

    /// redb is the embedded default, and naming it says so explicitly.
    #[test]
    fn redb_is_the_embedded_record_store() {
        let config = toml::from_str::<Config>("[storage]\nbackend = \"redb\"").unwrap();
        assert_eq!(config.storage.backend(), StorageBackend::Redb);
    }

    /// A file written by one engine is never opened by the other: the operator is told which
    /// engine wrote it and what to do, rather than having it opened or overwritten.
    #[test]
    fn an_existing_redb_file_is_never_offered_to_sqlite() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("ragbits.redb");
        fs::write(&path, b"redb0000000000000000").unwrap();
        let config = deployment(
            &format!("[storage]\nbackend = \"sqlite\"\npath = {:?}", path.to_str().unwrap()),
            "",
            "",
        );
        let err = validate_storage_execution(&config, None).unwrap_err().to_string();
        assert!(err.contains("is an existing redb file offered to the sqlite backend"), "{err}");
        assert!(err.contains("set backend = \"redb\""), "{err}");
    }

    #[test]
    fn sqlite_admits_one_host_on_this_machine() {
        let config = deployment(
            "[storage]\nbackend = \"sqlite\"",
            "",
            "[project]\nname = \"travel\"\npath = \"/tmp/x\"\n[[project.revisions]]\nid = \"stable\"\nreplicas = 2",
        );
        let err = validate_storage_execution(&config, None).unwrap_err().to_string();
        assert!(err.contains("one host owner"), "{err}");
        let config = deployment(
            "[storage]\nbackend = \"sqlite\"",
            "",
            "[provider]\nkind = \"remote\"\nurl = \"https://k8s.example\"\ncredential = \"x\"",
        );
        let err = validate_storage_execution(&config, None).unwrap_err().to_string();
        assert!(err.contains("remote execution provider"), "{err}");
    }

    #[test]
    fn an_existing_redb_file_is_never_opened_as_sqlite() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("ragbits.sqlite");
        std::fs::write(&path, b"redb\x1a\n\xa9\r\n\x05\x00\x00\x00\x10\x00\x00").unwrap();
        assert_eq!(sniff_file_engine(&path), Some("redb"));
        let config = deployment(
            &format!("[storage]\nbackend = \"sqlite\"\npath = {:?}", path.to_str().unwrap()),
            "",
            "",
        );
        let err = validate_storage_execution(&config, None).unwrap_err().to_string();
        assert!(err.contains("is an existing redb file"), "{err}");
        // A file neither engine wrote is refused too, rather than being overwritten.
        std::fs::write(&path, b"hello").unwrap();
        let config = deployment(
            &format!("[storage]\nbackend = \"sqlite\"\npath = {:?}", path.to_str().unwrap()),
            "",
            "",
        );
        assert!(validate_storage_execution(&config, None)
            .unwrap_err()
            .to_string()
            .contains("refusing to overwrite"));
        // An empty or absent file is fine: the engine initialises it.
        std::fs::write(&path, b"").unwrap();
        let config = deployment(
            &format!("[storage]\nbackend = \"sqlite\"\npath = {:?}", path.to_str().unwrap()),
            "",
            "",
        );
        validate_storage_execution(&config, None).unwrap();
        assert_eq!(sniff_file_engine(&tmp.path().join("missing")), None);
    }

    #[test]
    fn an_execution_policy_the_provider_cannot_honour_is_refused_before_traffic() {
        let config =
            deployment("[storage]\nbackend = \"sqlite\"", "[execution]\nmode = \"user\"", "");
        validate_storage_execution(&config, None).unwrap();
        let err = validate_storage_execution(
            &config,
            Some(&[ExecutionMode::Pooled, ExecutionMode::Conversation]),
        )
        .unwrap_err()
        .to_string();
        assert!(err.contains("mode = \"user\"") && err.contains("advertises"), "{err}");
        assert!(validate_storage_execution(&config, Some(&ExecutionMode::ALL)).is_ok());
        let err =
            toml::from_str::<Config>("[execution]\nmode = \"thread\"").unwrap_err().to_string();
        assert!(err.contains("thread") || err.contains("unknown variant"), "{err}");
    }

    #[test]
    fn a_developer_sign_in_is_refused_unless_served_on_loopback_only() {
        let server = |server: &str, provider: &str| -> ServerConfig {
            toml::from_str(&format!(
                "{server}\n[[console_auth.providers]]\nname = 'developer'\nkind = 'developer'\n{provider}"
            ))
            .unwrap()
        };
        refuse_remote_developer_sign_in(&server("", "")).unwrap();
        refuse_remote_developer_sign_in(&server("public_url = 'http://localhost:8000'", ""))
            .unwrap();
        for (server_line, provider_line) in [
            ("bind = '0.0.0.0'", ""),
            ("public_url = 'https://ragbits.example.com'", ""),
            ("", "issuer = 'https://accounts.google.com'"),
        ] {
            let refused = refuse_remote_developer_sign_in(&server(server_line, provider_line));
            assert!(refused.is_err(), "{server_line} {provider_line}");
        }
    }

    #[test]
    fn a_github_sign_in_takes_a_client_and_an_organization_and_nothing_of_an_issuers() {
        let server = |provider: &str| -> ServerConfig {
            toml::from_str(&format!(
                "[[console_auth.providers]]\nname = 'github'\nclient_id = 'id'\n{provider}"
            ))
            .unwrap()
        };
        refuse_misplaced_github_settings(&server("kind = 'github'")).unwrap();
        refuse_misplaced_github_settings(&server("kind = 'github'\norganization = 'Acme-Corp'"))
            .unwrap();
        for provider in [
            "kind = 'github'\nissuer = 'https://github.com'",
            "kind = 'github'\naudience = 'api'",
            "kind = 'github'\nsubject_claim = 'oid'",
            "kind = 'github'\nforward_claims = ['login']",
            "kind = 'github'\nverified_email_domains = ['acme.example']",
            "kind = 'github'\norganization = 'acme/teams'",
            // Not expanded from the environment: unset, it would lift the restriction silently.
            "kind = 'github'\norganization = '${GITHUB_ORG}'",
            // An organization on an OIDC issuer would be a restriction nothing enforces.
            "issuer = 'https://accounts.google.com'\norganization = 'acme'",
        ] {
            assert!(refuse_misplaced_github_settings(&server(provider)).is_err(), "{provider}");
        }
    }

    #[test]
    fn user_mode_needs_an_authenticated_principal_off_loopback() {
        let config = deployment(
            "[storage]\nbackend = \"postgres\"\ndsn = \"postgresql://x\"\npool_size = 8",
            "[execution]\nmode = \"user\"\nmax_runtimes = 5\nmax_active_turns = 1",
            "[server]\nbind = \"0.0.0.0\"",
        );
        let err = validate_storage_execution(&config, None).unwrap_err().to_string();
        assert!(err.contains("stable authenticated principal"), "{err}");
        // On loopback the dev principal is acceptable; budgets are optional there too.
        let config =
            deployment("[storage]\nbackend = \"sqlite\"", "[execution]\nmode = \"user\"", "");
        validate_storage_execution(&config, None).unwrap();
    }

    #[test]
    fn budgets_are_explicit_off_loopback_and_project_overrides_are_retired() {
        let config = deployment(
            "[storage]\nbackend = \"postgres\"\ndsn = \"postgresql://x\"\npool_size = 8",
            "[execution]\nmode = \"pooled\"",
            "[server]\nbind = \"0.0.0.0\"",
        );
        let err = validate_storage_execution(&config, None).unwrap_err().to_string();
        assert!(err.contains("max_runtimes and max_active_turns"), "{err}");
        let config = deployment(
            "[storage]\nbackend = \"sqlite\"",
            "[execution.projects.ghost]\nmode = \"pooled\"",
            "",
        );
        let err = validate_storage_execution(&config, None).unwrap_err().to_string();
        assert!(err.contains("move its settings into [execution]"), "{err}");
        let config = deployment(
            "[storage]\nbackend = \"sqlite\"",
            "[execution]\nmode = \"conversation\"\npool_size = 4",
            "",
        );
        assert!(validate_storage_execution(&config, None)
            .unwrap_err()
            .to_string()
            .contains("pooled execution only"));
    }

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

    use super::*;

    #[test]
    fn configuration_is_reread_without_consuming_or_persisting_the_project() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("config.toml");
        for auth in ["disabled", "google"] {
            let raw = format!("[project]\nname = \"hostapp\"\npath = \".\"\nsocket = \"app.sock\"\n[project.env]\nAUTH = \"{auth}\"\n");
            std::fs::write(&path, &raw).unwrap();
            let config = load_at(&path).unwrap();
            assert_eq!(config.record("hostapp").unwrap().env["AUTH"], auth);
            assert_eq!(config.record("hostapp").unwrap().path, dir.path());
            assert_eq!(config.record("hostapp").unwrap().socket, Some(dir.path().join("app.sock")));
            assert_eq!(std::fs::read_to_string(&path).unwrap(), raw);
        }
        assert!(!dir.path().join("state/registry.redb").exists());
    }

    #[test]
    fn session_ttl_defaults_to_a_day_and_follows_the_configured_hours() {
        let unset: Config = toml::from_str("").unwrap();
        assert_eq!(unset.server.session_ttl(), Duration::from_secs(24 * 60 * 60));
        assert_eq!(unset.server.session_ttl(), DEFAULT_SESSION_TTL);
        let set: Config =
            toml::from_str("[server.console_auth]\nsession_ttl_hours = 720\n").unwrap();
        assert_eq!(set.server.session_ttl(), Duration::from_secs(720 * 60 * 60));
    }

    #[test]
    fn session_ttl_outside_one_hour_to_ninety_days_is_refused_at_load() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("config.toml");
        for (hours, accepted) in [(0, false), (1, true), (2160, true), (2161, false)] {
            std::fs::write(&path, format!("[server.console_auth]\nsession_ttl_hours = {hours}\n"))
                .unwrap();
            let loaded = load_at(&path);
            assert_eq!(loaded.is_ok(), accepted, "{hours}: {loaded:?}");
            if let Err(error) = loaded {
                assert!(error.to_string().contains("session_ttl_hours"), "{error}");
            }
        }
    }

    #[test]
    fn legacy_project_tables_require_explicit_migration() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("config.toml");
        for table in ["projects.hostapp", "agents.hostapp"] {
            std::fs::write(&path, format!("[{table}]\npath = \".\"\n")).unwrap();
            assert!(load_at(&path)
                .unwrap_err()
                .to_string()
                .contains("registration is no longer supported"));
        }
    }

    /// A revision replica's port is in the same pool as the project's own: reserving one twice is
    /// the collision nothing else catches — the second server exits unable to bind, and the
    /// launcher's probe reaches the first one's process instead.
    #[test]
    fn a_revision_port_collides_with_the_project_s_own_port() {
        let mut config = Config::default();
        let mut revisioned = record_on_port(8101);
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
        config.set_project("travel", revisioned.clone());
        assert!(validate_ports(&config).is_ok());
        revisioned.revisions[0].ports = vec![8101];
        config.set_project("travel", revisioned);
        let err = validate_ports(&config).unwrap_err().to_string();
        assert!(err.contains("8101") && err.contains("travel"), "{err}");
    }

    /// The URL an instance dials for its own configuration, and the one its host dials for a
    /// placement: loopback is right for the local provider and the only honest guess elsewhere, so
    /// a deployment that binds off loopback states it once as `[server] public_url`.
    #[test]
    fn the_instance_facing_url_falls_back_from_the_public_url_to_loopback() {
        let mut config = Config::default();
        config.server.port = 9001;
        assert_eq!(config.instance_facing_url(), "http://127.0.0.1:9001");

        config.server.public_url = Some("https://ragbits.example.com/".into());
        assert_eq!(
            config.instance_facing_url(),
            "https://ragbits.example.com",
            "trailing slash dropped"
        );
    }

    fn record_on_port(port: u16) -> ProjectRecord {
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
            revisions: Vec::new(),
            withhold_conversations: false,
        }
    }

    /// The supervisor exports this (trailing slash trimmed) as the project's `BASE_URL`, and the
    /// project builds its OAuth2 redirect_uri and scopes its session cookie from it. A trailing
    /// slash would make the redirect `//api/auth/callback/google` — a different string to the
    /// provider than the one registered, i.e. `redirect_uri_mismatch`.
    #[test]
    fn chat_url_is_the_launcher_root() {
        assert_eq!(chat_url_at(8000, None), "http://localhost:8000/");
        assert_eq!(chat_url_at(8000, None).trim_end_matches('/'), "http://localhost:8000");
    }

    /// The allowlist rides the same computed URL: nothing on a laptop, this origin off one. Without
    /// it every publicly-reached project would meet ADR 0052's boot refusal on the launcher's own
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
        config.set_project("travel", record_on_port(8101));
        let raw = toml::to_string_pretty(&config).unwrap();
        assert!(!raw.contains("revisions"), "unexpected revisions key in:\n{raw}");
        let parsed: Config = toml::from_str(&raw).unwrap();
        assert!(parsed.record("travel").unwrap().revisions.is_empty());
    }

    #[test]
    fn a_revisions_config_parses_with_weights_and_ports() {
        let raw = r#"
            [project]
            name = "travel"
            path = "/tmp/x"
            framework = "pydantic_ai"
            port = 8101

            [[project.revisions]]
            id = "stable"
            weight = 9
            replicas = 2
            ports = [8201, 8202]

            [[project.revisions]]
            id = "canary"
            path = "/tmp/x-canary"
        "#;
        let config: Config = toml::from_str(raw).unwrap();
        let revisions = &config.record("travel").unwrap().revisions;
        assert_eq!(revisions[0].ports, vec![8201, 8202]);
        assert_eq!((revisions[1].weight, revisions[1].replicas), (1, 1)); // the defaults
        assert!(validate_revisions(&config).is_ok());
    }

    #[test]
    fn unroutable_revision_configs_are_refused() {
        let with = |revisions: Vec<RevisionRecord>| {
            let mut config = Config::default();
            let mut record = record_on_port(8101);
            record.revisions = revisions;
            config.set_project("travel", record);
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
        on_socket.project.as_mut().unwrap().record.socket = Some(PathBuf::from("/tmp/x.sock"));
        assert!(validate_revisions(&on_socket).unwrap_err().to_string().contains("TCP"));
    }

    /// Boot gives every replica a persisted port past the highest registered one, and a second
    /// boot allocates nothing — the "no silent reallocation" rule extended to revisions.
    #[test]
    fn revision_replicas_get_persisted_ports_once() {
        let mut config = Config::default();
        let mut record = record_on_port(8101);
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
        config.set_project("travel", record);

        assert!(ensure_revision_ports(&mut config).unwrap());
        let ports = config.record("travel").unwrap().revisions[0].ports.clone();
        assert_eq!(ports.len(), 2);
        assert!(ports.iter().all(|p| *p > 8101));

        assert!(!ensure_revision_ports(&mut config).unwrap());
        assert_eq!(config.record("travel").unwrap().revisions[0].ports, ports);
    }

    /// One project table preserves its stable name and settings.
    #[test]
    fn a_single_project_round_trips() {
        let raw = r#"
            [project]
            name = "travel"
            path = "/tmp/x"
            framework = "pydantic_ai"
            port = 8101
        "#;
        let config: Config = toml::from_str(raw).unwrap();
        assert_eq!(config.record("travel").unwrap().port, 8101);

        let written = toml::to_string_pretty(&config).unwrap();
        assert!(written.contains("[project]"), "expected the new key in:\n{written}");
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
        let mut record = record_on_port(8101);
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
        config.set_project(name.clone(), record);

        // Both parts are individually legal; only their combination breaks the limit.
        assert!(validate_name(&name).is_ok());
        assert!(validate_name("b").is_ok());
        let err = validate_revisions(&config).unwrap_err().to_string();
        assert!(err.contains("instance id"), "unhelpful message: {err}");
        assert!(err.contains("characters"), "unhelpful message: {err}");
    }

    /// A project that leaves `framework` unset takes the one sniffed here, so a missing entry
    /// leaves a ragbits v1 app without a framework.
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
