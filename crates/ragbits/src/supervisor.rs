//! Agent process lifecycle: spawn into a process group, redirect output to the agent's log,
//! poll `/health`, and tear the whole group down on stop.
//!
//! The process-group detail is load-bearing: the default command is `uv run server.py`, which
//! spawns a child python — killing only the direct child would leak the actual server. Stop
//! therefore signals the *group* (SIGTERM, then SIGKILL after a grace period), which also honours
//! the constitution's cancellation rule: stopping an agent tears down all of its work.

use std::collections::HashMap;
use std::fs;
use std::path::Path;
use std::process::Stdio;
use std::sync::Arc;
use std::time::Duration;

use anyhow::{bail, Context, Result};
use tokio::process::{Child, Command};
use tokio::sync::Mutex;
use tracing::{info, warn};

use crate::brand;
use crate::config::{agent_log_path, AgentRecord};

const SIGKILL_GRACE: Duration = Duration::from_secs(5);
pub const STARTUP_DEADLINE: Duration = Duration::from_secs(30);

/// Create a directory (and its parents) that only its owner may enter.
///
/// `state/agents/` holds each agent's log and its state dir — and inside that, the embedded
/// database with every conversation, message and agent-memory payload the agent ever recorded.
/// `create_dir_all`'s default 0755 lets every other account on the host list and traverse it, so
/// the mode is set explicitly. Existing directories keep whatever mode they have (an operator may
/// have widened one deliberately); this only governs directories we create.
fn create_private_dir(path: &Path) -> std::io::Result<()> {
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

#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Serialize)]
#[serde(rename_all = "lowercase")]
pub enum AgentState {
    Stopped,
    Starting,
    Healthy,
}

pub struct Supervisor {
    children: Mutex<HashMap<String, Child>>,
    client: crate::proxy::HttpClient,
    /// The launcher's port, needed to tell each agent the URL it is reached at: an agent is served
    /// through this proxy under `/{name}/`, never on its own port, so it cannot work that out for
    /// itself. See the `BASE_URL` export in [`Supervisor::start`].
    server_port: u16,
    /// Process-private credential for launcher-to-project administration routes.
    admin_token: Arc<str>,
    public_url: Option<String>,
}

impl Supervisor {
    pub fn new(
        client: crate::proxy::HttpClient,
        server_port: u16,
        admin_token: Arc<str>,
        public_url: Option<String>,
    ) -> Arc<Self> {
        Arc::new(Self {
            children: Mutex::new(HashMap::new()),
            client,
            server_port,
            admin_token,
            public_url,
        })
    }

    /// Spawn every instance of an agent (idempotent per instance: a live child keeps running).
    /// A legacy record is exactly one instance whose id is the agent name, so the single-process
    /// path is unchanged; a revisioned record spawns one process per replica, each with its own
    /// port, log, and state directory (its embedded database admits one owning process).
    pub async fn start(&self, name: &str, record: &AgentRecord) -> Result<()> {
        for instance in crate::routing::instances(name, record) {
            self.start_instance(name, record, &instance).await?;
        }
        Ok(())
    }

    async fn start_instance(
        &self,
        name: &str,
        record: &AgentRecord,
        instance: &crate::routing::Instance,
    ) -> Result<()> {
        let mut children = self.children.lock().await;
        if let Some(child) = children.get_mut(&instance.id) {
            if child.try_wait()?.is_none() {
                return Ok(()); // already running
            }
            children.remove(&instance.id);
        }

        // Revision overrides: unset fields inherit the agent record.
        let revision = record.revisions.iter().find(|r| r.id == instance.revision);
        let run_path = revision.and_then(|r| r.path.as_ref()).unwrap_or(&record.path);
        let command = revision.and_then(|r| r.command.as_ref()).unwrap_or(&record.command);
        let env_file = revision.and_then(|r| r.env_file.as_ref()).or(record.env_file.as_ref());
        let port = match instance.upstream {
            crate::upstream::Upstream::Tcp(port) => port,
            crate::upstream::Upstream::Unix(_) => record.port,
        };

        let log_path = agent_log_path(&instance.id)?;
        if let Some(parent) = log_path.parent() {
            create_private_dir(parent)?;
        }
        let log = fs::OpenOptions::new().create(true).append(true).open(&log_path)?;

        let (program, args) = command.split_first().context("agent command must not be empty")?;
        if let Some(socket) = &record.socket {
            prepare_socket(socket).await?;
        }
        // The instance's state dir (its embedded database lives there): created before spawn so
        // the server never has to guess a location, exported before the env file merges so a
        // project can still override it explicitly. Keyed by instance id: replicas must never
        // share a database file (@nb/adr/0025), and a legacy agent's dir keeps its old name.
        let state_dir = crate::config::agent_state_dir(&instance.id)?;
        create_private_dir(&state_dir)?;

        let mut cmd = Command::new(program);
        cmd.args(args)
            .current_dir(run_path)
            .env(brand::ENV_AGENT_STATE_DIR, &state_dir)
            .env(brand::ENV_AGENT_PORT, port.to_string())
            // The serve layer's own default port env, so existing servers need no code change.
            .env("AGUI_PORT", port.to_string())
            // The URL this agent is actually reached at — the same one the dashboard links to.
            //
            // An agent builds its OAuth2 redirect_uri from BASE_URL (login, and each connection's
            // consent popup) and scopes its session cookie to BASE_URL's path. Without this it fell
            // back to the repo's shared `.env`, where one BASE_URL is pinned to one port, so every
            // agent sent the provider the SAME callback URL: the browser came back to whichever
            // agent owns that port, which looked up the CSRF state in its own database, found
            // nothing, and said "Invalid or expired OAuth2 state". Exactly one agent worked — the
            // one that port belonged to.
            //
            // Each agent therefore has its own callback URL, registered per agent with the
            // provider. Set before the env-file merge below (like the state dir and frontend dist)
            // so a project can still override it — a deployment behind a real domain does.
            .env(
                "BASE_URL",
                crate::config::chat_url_at(
                    name,
                    record,
                    self.server_port,
                    self.public_url.as_deref(),
                )
                .trim_end_matches('/'),
            )
            .stdout(Stdio::from(log.try_clone()?))
            .stderr(Stdio::from(log))
            .stdin(Stdio::null())
            .kill_on_drop(false); // stop() owns teardown; a dropped handle must not kill the agent
                                  // The unix-socket transport, when the record asks for one: the serve layer prefers
                                  // AGUI_UDS over host/port, so the same server.py binds either way.
        if let Some(socket) = &record.socket {
            cmd.env(brand::ENV_AGENT_UDS, socket);
        }
        // A built chat UI, when one is discoverable: the serve layer mounts it at `/` for apps
        // that never called set_frontend, so the launcher's chat links work out of the box.
        // Set before the env file merges, so a project can still point at its own build.
        if let Some(dist) = default_frontend_dist() {
            cmd.env(brand::ENV_FRONTEND_DIST, dist);
        }
        if let Some(env_file) = env_file {
            for (key, value) in read_env_file(&run_path.join(env_file))? {
                cmd.env(key, value);
            }
        }
        // After the env file on purpose: these state *facts about the deployment* — the launcher
        // is supervising this process, as this revision and replica — and features gate access on
        // them (see `rb2-analytics`), so a project's own .env must not be able to claim or
        // disclaim them.
        cmd.env(brand::ENV_LAUNCHER, "1");
        cmd.env(brand::ENV_REVISION, &instance.revision);
        cmd.env(brand::ENV_REPLICA, instance.replica.to_string());
        // Also after the env file: projects cannot forge the launcher's internal admin channel.
        cmd.env("RAGBITS_LAUNCHER_ADMIN_TOKEN", self.admin_token.as_ref());
        // One process group per instance, so stop() can signal the whole `uv run ...` tree.
        cmd.process_group(0);

        let child = cmd
            .spawn()
            .with_context(|| format!("spawning {:?} in {}", command, run_path.display()))?;
        info!(
            agent = name,
            instance = %instance.id,
            pid = child.id(),
            upstream = %instance.upstream,
            "agent spawned"
        );
        children.insert(instance.id.clone(), child);
        Ok(())
    }

    /// Stop every instance of an agent. Returns whether anything was actually running.
    pub async fn stop(&self, name: &str, record: &AgentRecord) -> Result<bool> {
        let mut stopped = false;
        for instance in crate::routing::instances(name, record) {
            stopped |= self.stop_instance(&instance.id).await?;
        }
        Ok(stopped)
    }

    /// SIGTERM the instance's process group; SIGKILL whatever survives the grace period.
    async fn stop_instance(&self, id: &str) -> Result<bool> {
        let mut children = self.children.lock().await;
        let Some(mut child) = children.remove(id) else {
            return Ok(false);
        };
        let Some(pid) = child.id() else {
            return Ok(true); // already reaped
        };
        signal_group(pid, libc::SIGTERM);
        let deadline = tokio::time::timeout(SIGKILL_GRACE, child.wait()).await;
        if deadline.is_err() {
            warn!(
                instance = id,
                "agent ignored SIGTERM for {SIGKILL_GRACE:?}; escalating to SIGKILL"
            );
            signal_group(pid, libc::SIGKILL);
            let _ = child.wait().await;
        }
        info!(instance = id, "agent stopped");
        Ok(true)
    }

    /// Stop every child — the launcher's own shutdown path (ctrl-c on `up`).
    pub async fn stop_all(&self) {
        let ids: Vec<String> = self.children.lock().await.keys().cloned().collect();
        for id in ids {
            if let Err(err) = self.stop_instance(&id).await {
                warn!(instance = %id, "stop failed: {err:#}");
            }
        }
    }

    /// Whether we currently hold a live child for this instance.
    pub async fn is_running(&self, id: &str) -> bool {
        let mut children = self.children.lock().await;
        match children.get_mut(id) {
            Some(child) => match child.try_wait() {
                Ok(None) => true,
                _ => {
                    children.remove(id);
                    false
                }
            },
            None => false,
        }
    }

    /// Live state, aggregated over the agent's instances: any instance answering `/health` makes
    /// the agent routable (Healthy); else a live child means Starting; else Stopped.
    pub async fn state(&self, name: &str, record: &AgentRecord) -> AgentState {
        let mut running = false;
        for instance in crate::routing::instances(name, record) {
            match probe_health(&self.client, &instance.upstream).await {
                // A healthy /health without our child counts too — someone else may run the agent
                // on its registered port (e.g. `uv run server.py` by hand); the proxy works either
                // way.
                true => return AgentState::Healthy,
                false => running |= self.is_running(&instance.id).await,
            }
        }
        match running {
            true => AgentState::Starting, // alive but not (yet) answering
            false => AgentState::Stopped,
        }
    }

    /// Wait until every instance answers `/health`, up to the shared startup deadline.
    pub async fn await_healthy(&self, name: &str, record: &AgentRecord) -> Result<()> {
        let started = tokio::time::Instant::now();
        for instance in crate::routing::instances(name, record) {
            loop {
                if probe_health(&self.client, &instance.upstream).await {
                    info!(instance = %instance.id, upstream = %instance.upstream, "agent healthy");
                    break;
                }
                if !self.is_running(&instance.id).await {
                    bail!(
                        "agent {} exited before becoming healthy — see {}",
                        instance.id,
                        agent_log_path(&instance.id)?.display()
                    );
                }
                if started.elapsed() > STARTUP_DEADLINE {
                    bail!(
                        "agent {} did not answer /health within {STARTUP_DEADLINE:?}",
                        instance.id
                    );
                }
                tokio::time::sleep(Duration::from_millis(500)).await;
            }
        }
        Ok(())
    }

    /// A reachable upstream for launcher-to-project administration calls: the first instance
    /// answering `/health`. With one instance this is today's behavior; with several it means
    /// project user administration talks to one replica's directory (see the fragmentation
    /// caveat in the revisions ADR).
    pub async fn healthy_upstream(
        &self,
        name: &str,
        record: &AgentRecord,
    ) -> Option<crate::upstream::Upstream> {
        for instance in crate::routing::instances(name, record) {
            if probe_health(&self.client, &instance.upstream).await {
                return Some(instance.upstream);
            }
        }
        None
    }
}

/// Make the agent's socket path bindable: the parent dir exists, and a stale socket file (left
/// by an unclean exit — uvicorn only unlinks it on graceful shutdown) is removed. A *connectable*
/// socket is left alone: some server is live there, which mirrors how a taken TCP port behaves —
/// the spawn fails to bind and the agent's log says why.
async fn prepare_socket(path: &std::path::Path) -> Result<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    if path.exists() && tokio::net::UnixStream::connect(path).await.is_err() {
        fs::remove_file(path)
            .with_context(|| format!("removing stale socket {}", path.display()))?;
    }
    Ok(())
}

fn signal_group(pid: u32, signal: i32) {
    // Negative pid signals the whole process group created by process_group(0).
    unsafe {
        libc::kill(-(pid as i32), signal);
    }
}

pub async fn probe_health(
    client: &crate::proxy::HttpClient,
    upstream: &crate::upstream::Upstream,
) -> bool {
    let uri: hyper::Uri = match upstream.uri("/health") {
        Ok(uri) => uri,
        Err(_) => return false,
    };
    let request = hyper::Request::builder()
        .method(hyper::Method::GET)
        .uri(uri)
        .body(axum::body::Body::empty())
        .expect("static request");
    match tokio::time::timeout(Duration::from_secs(2), client.request(request)).await {
        Ok(Ok(response)) => response.status().is_success(),
        _ => false,
    }
}

/// The built chat UI to hand agents that don't bundle their own: an explicit
/// `RAGBITS_FRONTEND_DIST` on the launcher wins; otherwise the dev checkout's
/// `frontend/apps/chat/dist`. `None` (nothing built anywhere) hands down nothing —
/// the agent serves its API surface only, as before.
fn default_frontend_dist() -> Option<std::path::PathBuf> {
    let candidate = match std::env::var(brand::ENV_FRONTEND_DIST) {
        Ok(dist) => std::path::PathBuf::from(dist),
        Err(_) => crate::scaffold::find_ragbits_repo().ok()?.join("frontend/apps/chat/dist"),
    };
    candidate.join("index.html").is_file().then_some(candidate)
}

/// Minimal KEY=VALUE .env reader (comments and blank lines skipped; no interpolation).
fn read_env_file(path: &std::path::Path) -> Result<Vec<(String, String)>> {
    let raw =
        fs::read_to_string(path).with_context(|| format!("reading env file {}", path.display()))?;
    let mut pairs = Vec::new();
    for line in raw.lines() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        if let Some((key, value)) = line.split_once('=') {
            let value = value.trim().trim_matches('"').trim_matches('\'');
            pairs.push((key.trim().to_string(), value.to_string()));
        }
    }
    Ok(pairs)
}
