//! The **local execution provider** (ADR 0026): it answers the seam's duties by running each
//! project as a child process of the launcher.
//!
//! Being in-process is the point — every other provider is a service the deployment has to stand
//! up, and this one is not, which is what lets `ragbits up` work with no infrastructure at all.
//!
//! Project process lifecycle: spawn into a process group, redirect output to the project's log,
//! poll `/health`, and tear the whole group down on stop.
//!
//! The process-group detail is load-bearing: the default command is `uv run server.py`, which
//! spawns a child python — killing only the direct child would leak the actual server. Stop
//! therefore signals the *group* (SIGTERM, then SIGKILL after a grace period), which also honours
//! the constitution's cancellation rule: stopping a project tears down all of its work.
//!
//! Each group's id is also written to `state/agents/<instance>.pid`. A launcher that dies without
//! running its teardown (SIGKILL, a crashed terminal) leaves the group alive and its socket
//! connectable, and the next `up` used to refuse the socket as "occupied by another process". Now
//! the next launcher reads the file, verifies the group is still that instance (its environment
//! carries the instance id), and tears it down before spawning — per instance, so many agents
//! under one launcher reclaim independently. A process the file does not name is still refused.

use std::collections::HashMap;
use std::fs;
use std::process::Stdio;
use std::sync::{Arc, LazyLock};
use std::time::Duration;

use anyhow::{bail, Context, Result};
use tokio::process::{Child, Command};
use tokio::sync::Mutex;
use tracing::{info, warn};

use crate::brand;
use crate::config::{agent_log_path, agent_pid_path, create_private_dir, ProjectRecord};
use crate::provider::contract::{Capabilities, RegistrationSchema};
use crate::provider::{ProjectState, Timeouts};
use crate::upstream::probe_health;

const SIGKILL_GRACE: Duration = Duration::from_secs(5);

pub struct LocalProvider {
    children: Mutex<HashMap<String, Child>>,
    client: crate::proxy::HttpClient,
    /// The launcher's port, needed to tell each agent the URL it is reached at: an agent is served
    /// through this proxy under `/{name}/`, never on its own port, so it cannot work that out for
    /// itself. See the `BASE_URL` export in [`LocalProvider::start`].
    server_port: u16,
    /// Signs launcher-to-project calls; every instance is handed its public half.
    identity: Arc<crate::identity::LauncherIdentity>,
    /// Always set: every instance learns where to read its own project's configuration.
    project_config: crate::project_config::ProjectHandoff,
    public_url: Option<String>,
    /// `[storage]`, rendered per project as its host's environment (`StorageConfig::host_env`):
    /// the record store the project hosts own (ADR 0127).
    storage: crate::config::StorageConfig,
}

impl LocalProvider {
    /// Builds nothing (it runs code it is pointed at), provisions no declarable storage (every
    /// instance gets a private state directory, but a spec cannot ask for a size or a class), and
    /// resolves no secret references (values arrive through the environment and the project's env
    /// file). Replicas and revisions it does honour — one process per replica, each with its own
    /// port and its own database (ADR 0025) — so weighted A/B is a launcher feature, not a
    /// Kubernetes one.
    /// This provider's budgets: every instance it creates is a process on this machine.
    pub const TIMEOUTS: Timeouts = Timeouts::LOOPBACK;

    pub const CAPABILITIES: Capabilities =
        Capabilities { storage: false, secrets: false, scaling: true, revisions: true };

    /// The console as a browser reaches it: the launcher's public URL when one is configured,
    /// its loopback address otherwise, with the console's own path.
    fn console_url(&self) -> String {
        let origin = match self.public_url.as_deref() {
            Some(origin) => origin.trim_end_matches('/').to_string(),
            None => crate::config::loopback_origin(self.server_port),
        };
        format!("{origin}{}", brand::CONSOLE_PATH)
    }

    /// The schema published for this provider in `contract/execution-provider/v1/`, served from
    /// those exact bytes: the specification and the implementation cannot disagree because they are
    /// the same file. Parsed once, and a test parses it too, so a malformed edit to the document
    /// fails the suite rather than a request.
    pub fn registration_schema() -> RegistrationSchema {
        static SCHEMA: LazyLock<RegistrationSchema> = LazyLock::new(|| {
            serde_json::from_str(include_str!(
                "../../../../contract/execution-provider/v1/get-registration-schema.local.response.json"
            ))
            .expect("the published local registration schema parses")
        });
        SCHEMA.clone()
    }

    pub fn new(
        client: crate::proxy::HttpClient,
        server_port: u16,
        identity: Arc<crate::identity::LauncherIdentity>,
        project_config: crate::project_config::ProjectHandoff,
        public_url: Option<String>,
        storage: crate::config::StorageConfig,
    ) -> Arc<Self> {
        Arc::new(Self {
            children: Mutex::new(HashMap::new()),
            client,
            server_port,
            identity,
            project_config,
            public_url,
            storage,
        })
    }

    /// Spawn every instance of an agent (idempotent per instance: a live child keeps running).
    /// A legacy record is exactly one instance whose id is the agent name, so the single-process
    /// path is unchanged; a revisioned record spawns one process per replica, each with its own
    /// port, log, and state directory (its embedded database admits one owning process).
    pub async fn start(&self, name: &str, record: &ProjectRecord) -> Result<()> {
        for instance in crate::routing::instances(name, record) {
            self.start_instance(name, record, &instance).await?;
        }
        Ok(())
    }

    async fn start_instance(
        &self,
        name: &str,
        record: &ProjectRecord,
        instance: &crate::routing::Instance,
    ) -> Result<()> {
        // Held across the whole spawn, deliberately. It serializes starts of *every* instance,
        // which the work in between (opening the log, reading the env file, preparing the socket)
        // does not deserve — but dropping it would let two concurrent starts of the same instance
        // both spawn a process onto one port, and cheap local I/O is the better thing to lose.
        // The long hold that actually hurt was `stop_instance`'s SIGKILL grace, which no longer
        // takes this lock at all.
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
        if let crate::upstream::Upstream::Tcp(port) = instance.upstream {
            let _reservation =
                std::net::TcpListener::bind(("127.0.0.1", port)).with_context(|| {
                    format!(
                        "instance {} port {port} is occupied; refusing to use another process",
                        instance.id
                    )
                })?;
        }
        let port = match instance.upstream {
            crate::upstream::Upstream::Tcp(port) => port,
            // A socket instance keeps its registered port reserved, and this provider never
            // produces a Url. Spelled out rather than caught by `_`, so a future transport has to
            // be thought about here too.
            crate::upstream::Upstream::Unix(_) | crate::upstream::Upstream::Url(_) => record.port,
        };

        let log_path = agent_log_path(&instance.id)?;
        if let Some(parent) = log_path.parent() {
            create_private_dir(parent)?;
        }
        let log = fs::OpenOptions::new().create(true).append(true).open(&log_path)?;

        let (program, args) = command.split_first().context("agent command must not be empty")?;
        reclaim_orphan(&instance.id, &agent_pid_path(&instance.id)?).await?;
        if let Some(socket) = &record.socket {
            prepare_socket(socket).await?;
        }
        // The instance's state dir (its embedded database lives there): created before spawn so
        // the server never has to guess a location, exported before the env file merges so a
        // project can still override it explicitly. Keyed by instance id: replicas must never
        // share a database file (ADR 0014), and a legacy agent's dir keeps its old name.
        let state_dir = crate::config::agent_state_dir(&instance.id)?;
        create_private_dir(&state_dir)?;

        // The address users chat with this agent at — its BASE_URL, and the one origin the browser
        // calls it from (see the export below, and `same_origin_allowlist_for`).
        let chat_url = crate::config::chat_url_at(self.server_port, self.public_url.as_deref());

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
            .env("BASE_URL", chat_url.trim_end_matches('/'))
            // The console beside it, for the widget's *Admin console* entry — the launcher's own
            // path on the origin the browser reaches the launcher at, which is not necessarily
            // the origin the project is served at (a project on its own domain). Overridable by
            // the env file for the same reason BASE_URL is.
            .env(brand::ENV_CONSOLE_URL, self.console_url())
            .stdout(Stdio::from(log.try_clone()?))
            .stderr(Stdio::from(log))
            .stdin(Stdio::null())
            .kill_on_drop(false); // stop() owns teardown; a dropped handle must not kill the agent
                                  // The unix-socket transport, when the record asks for one: the serve layer prefers
                                  // AGUI_UDS over host/port, so the same server.py binds either way.
        if let Some(socket) = &record.socket {
            cmd.env(brand::ENV_AGENT_UDS, socket);
        }
        // A built chat UI, when one is discoverable: the agent's main file passes it to
        // WebChannel.set_frontend (the scaffolded server.py does), so the launcher's chat links work
        // out of the box. Set before the env file merges, so a project can still point at its own build.
        if let Some(dist) = default_frontend_dist() {
            cmd.env(brand::ENV_FRONTEND_DIST, dist);
        }
        // Off a local origin the agent will not boot with its CORS allowlist left at the serve
        // layer's localhost dev default (ADR 0052), and the launcher knows the answer: it serves
        // every agent on one origin, so same-origin is the whole of it. Set before the env file
        // merges, like BASE_URL, so a project embedding its widget elsewhere states the full list.
        if let Some(origins) = crate::config::same_origin_allowlist_for(&chat_url) {
            cmd.env("AGUI_ALLOWED_ORIGINS", origins);
        }
        // The record store the deployment's `[storage]` names. Set before the env file merges, like
        // BASE_URL, so a project can still point its host elsewhere.
        cmd.envs(self.storage.host_env()?);
        if let Some(env_file) = env_file {
            for (key, value) in read_env_file(&run_path.join(env_file))? {
                cmd.env(key, value);
            }
        }
        // The registry's own env, over the project's file: the file belongs to the checkout, this
        // is what the deployment declared. Reserved names never reach here — the registry refuses
        // them (`provider::contract::RESERVED_ENV`).
        for (key, value) in &record.env {
            cmd.env(key, value);
        }
        // After the env file on purpose: these state *facts about the deployment* — which launcher
        // supervises this process, which instance of which revision it is — so a project's own .env
        // must not be able to claim or disclaim them. For the public key that is not hygiene but
        // the security property itself: a project that could set it would be a project choosing
        // which launcher to trust, and could then mint its own administration calls.
        cmd.env(brand::ENV_LAUNCHER, "1");
        // The key that opens the launcher's signing seed is the launcher's alone; a project that
        // inherited it could read the seed from a copy of the store and sign as the launcher.
        cmd.env_remove(crate::identity::ENV_STATE_KEY);
        cmd.env(brand::ENV_REVISION, &instance.revision);
        cmd.env(brand::ENV_REPLICA, instance.replica.to_string());
        cmd.env(brand::ENV_INSTANCE_ID, &instance.id);
        cmd.env(brand::ENV_LAUNCHER_PUBLIC_KEY, self.identity.public_key());
        for (key, value) in self.project_config.env_for(name) {
            cmd.env(key, value);
        }
        // One process group per instance, so stop() can signal the whole `uv run ...` tree.
        cmd.process_group(0);
        // Belt and braces on Linux: a launcher that dies without its teardown still takes the
        // direct child down with it. The pid file above covers whatever survives (a grandchild
        // whose parent did not forward the signal) on the next start.
        #[cfg(target_os = "linux")]
        unsafe {
            cmd.pre_exec(|| {
                libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGTERM);
                Ok(())
            });
        }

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
        if let Some(pid) = child.id() {
            let pid_path = agent_pid_path(&instance.id)?;
            fs::write(&pid_path, pid.to_string())
                .with_context(|| format!("writing {}", pid_path.display()))?;
        }
        children.insert(instance.id.clone(), child);
        Ok(())
    }

    /// Proxy tests supply HTTP listeners in-process; track a real child for their lifecycle.
    #[cfg(test)]
    pub async fn attach_test_process(&self, id: &str) {
        let child =
            Command::new("sleep").arg("60").process_group(0).kill_on_drop(true).spawn().unwrap();
        self.children.lock().await.insert(id.to_owned(), child);
    }

    /// Stop every instance of an agent. Returns whether anything was actually running.
    pub async fn stop(&self, name: &str, record: &ProjectRecord) -> Result<bool> {
        let mut stopped = false;
        for instance in crate::routing::instances(name, record) {
            stopped |= self.stop_instance(&instance.id).await?;
        }
        Ok(stopped)
    }

    /// SIGTERM the instance's process group; SIGKILL whatever survives the grace period.
    async fn stop_instance(&self, id: &str) -> Result<bool> {
        // Take the child out under the lock, wait for it without: the SIGKILL grace runs to 5s,
        // and a map held that long queues every other instance's is_running/state/start behind
        // one agent that ignores SIGTERM. Once removed, nothing else can observe the child.
        let Some(mut child) = self.children.lock().await.remove(id) else {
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
        if let Ok(pid_path) = agent_pid_path(id) {
            let _ = fs::remove_file(pid_path);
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

    /// The seam's **addressing** duty: where this project's instances answer.
    ///
    /// Locally this needs no I/O: an instance is a child process on a port the launcher allocated,
    /// so the record already says it. The `async` is the seam's, paid by providers that must ask an
    /// environment.
    pub async fn list_instances(
        &self,
        name: &str,
        record: &ProjectRecord,
    ) -> Vec<crate::routing::Instance> {
        crate::routing::instances(name, record)
    }

    /// A foreign listener must never make an unowned project healthy.
    pub async fn state(&self, name: &str, record: &ProjectRecord) -> ProjectState {
        let mut running = false;
        for instance in crate::routing::instances(name, record) {
            if self.is_running(&instance.id).await {
                running = true;
                if self.instance_healthy(&instance).await {
                    return ProjectState::Healthy;
                }
            }
        }
        if running {
            ProjectState::Starting
        } else {
            ProjectState::Stopped
        }
    }

    /// Wait until every instance answers `/health`, up to the shared startup deadline.
    pub async fn await_healthy(&self, name: &str, record: &ProjectRecord) -> Result<()> {
        let started = tokio::time::Instant::now();
        for instance in crate::routing::instances(name, record) {
            loop {
                if self.instance_healthy(&instance).await {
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
                if started.elapsed() > Self::TIMEOUTS.startup {
                    bail!(
                        "project {} did not answer /health within {:?}",
                        instance.id,
                        Self::TIMEOUTS.startup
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
        record: &ProjectRecord,
    ) -> Option<crate::routing::Instance> {
        for instance in crate::routing::instances(name, record) {
            if self.instance_healthy(&instance).await {
                return Some(instance);
            }
        }
        None
    }

    pub async fn instance_healthy(&self, instance: &crate::routing::Instance) -> bool {
        self.is_running(&instance.id).await
            && probe_health(&self.client, &instance.upstream, Self::TIMEOUTS.health).await
    }
}

/// Make the agent's socket path bindable: the parent dir exists, and a stale socket file (left
/// by an unclean exit — uvicorn only unlinks it on graceful shutdown) is removed. A *connectable*
/// socket is refused before spawning: the launcher must not adopt another process.
async fn prepare_socket(path: &std::path::Path) -> Result<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    if path.exists() && tokio::net::UnixStream::connect(path).await.is_ok() {
        bail!("socket {} is occupied by another process", path.display());
    }
    if path.exists() {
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

/// Whether a process is still running. Signal 0 checks existence without delivering anything;
/// a zombie still answers it but holds no socket or port, so on Linux it counts as gone.
fn process_alive(pid: u32) -> bool {
    if unsafe { libc::kill(pid as i32, 0) } != 0 {
        return false;
    }
    match fs::read_to_string(format!("/proc/{pid}/stat")) {
        // `pid (comm) state ...` — comm may contain spaces, so state follows the last ')'.
        Ok(stat) => !matches!(
            stat.rsplit_once(')').and_then(|(_, rest)| rest.trim_start().chars().next()),
            Some('Z')
        ),
        Err(_) => true,
    }
}

/// Whether `pid` is a process this launcher (or a predecessor) spawned for `id`: its environment
/// names the instance. Pid reuse cannot fool this — an unrelated process does not carry the
/// marker — and a process whose environment cannot be read is treated as not ours.
fn process_belongs_to_instance(pid: u32, id: &str) -> bool {
    let Ok(environ) = fs::read(format!("/proc/{pid}/environ")) else {
        return false;
    };
    let marker = format!("{}={id}", brand::ENV_INSTANCE_ID);
    environ.split(|b| *b == 0).any(|entry| entry == marker.as_bytes())
}

/// Tear down the process group a previous launcher left behind for this instance, if any. Reads
/// the instance's pid file, checks the group leader is still that instance's process, and gives
/// it the same SIGTERM-then-SIGKILL treatment as `stop_instance`. A file with no live owner is
/// simply cleared.
async fn reclaim_orphan(id: &str, pid_path: &std::path::Path) -> Result<()> {
    let Ok(raw) = fs::read_to_string(pid_path) else {
        return Ok(());
    };
    let pid: u32 = match raw.trim().parse() {
        Ok(pid) => pid,
        Err(_) => {
            warn!(instance = id, path = %pid_path.display(), "ignoring unreadable pid file");
            let _ = fs::remove_file(pid_path);
            return Ok(());
        }
    };
    if process_alive(pid) && process_belongs_to_instance(pid, id) {
        warn!(instance = id, pid, "reclaiming a process group left by a previous launcher");
        signal_group(pid, libc::SIGTERM);
        let deadline = tokio::time::Instant::now() + SIGKILL_GRACE;
        while process_alive(pid) && tokio::time::Instant::now() < deadline {
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        if process_alive(pid) {
            warn!(instance = id, pid, "orphan ignored SIGTERM; escalating to SIGKILL");
            signal_group(pid, libc::SIGKILL);
            // Bounded: a killed leader whose parent never reaps it stays a zombie, and a zombie
            // still answers signal 0. Its socket and port are free either way.
            let deadline = tokio::time::Instant::now() + SIGKILL_GRACE;
            while process_alive(pid) && tokio::time::Instant::now() < deadline {
                tokio::time::sleep(Duration::from_millis(50)).await;
            }
        }
        info!(instance = id, pid, "orphaned agent stopped");
    }
    let _ = fs::remove_file(pid_path);
    Ok(())
}

/// The built chat UI to hand agents that don't bundle their own: an explicit
/// `RAGBITS_FRONTEND_DIST` on the launcher wins; otherwise the dev checkout's
/// `channels/web/apps/chat/dist`, then the prebuilt one `install.sh` unpacked
/// (`crate::dist::installed_chat_dist`). `None` (nothing built anywhere) hands down nothing —
/// the agent's web channel, if its main file adds one, is headless.
fn default_frontend_dist() -> Option<std::path::PathBuf> {
    if let Ok(dist) = std::env::var(brand::ENV_FRONTEND_DIST) {
        let dist = std::path::PathBuf::from(dist);
        return crate::dist::has_index(&dist).then_some(dist);
    }
    crate::scaffold::find_ragbits_repo()
        .ok()
        .map(|repo| repo.join("channels/web/apps/chat/dist"))
        .filter(|dist| crate::dist::has_index(dist))
        .or_else(crate::dist::installed_chat_dist)
}

/// Minimal KEY=VALUE .env reader (comments and blank lines skipped; no interpolation).
/// The pairs a project's env file legitimately contributes — every line it declares except the
/// ones it may not.
///
/// This is the one layer nothing above refuses on our behalf. The registry's `env` is checked at
/// registration and again at load (`config::validate_env`), and the reserved identity names are
/// re-applied *after* this merge so a file cannot claim them — but an env file is read fresh on
/// every spawn from a path the launcher does not own, so addressing has to be refused right here
/// (ADR 0066). `AGUI_HOST` stays the project's to set: it selects an interface, not an address.
///
/// Refused rather than skipped. A person wrote the line, and an ignored one leaves them debugging
/// an instance that comes up and never becomes ready — the failure this rule exists to prevent.
pub(crate) fn read_env_file(path: &std::path::Path) -> Result<Vec<(String, String)>> {
    let raw =
        fs::read_to_string(path).with_context(|| format!("reading env file {}", path.display()))?;
    let mut pairs = Vec::new();
    for line in raw.lines() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        if let Some((key, value)) = line.split_once('=') {
            let key = key.trim().to_string();
            if crate::provider::contract::ADDRESSING_ENV.contains(&key.as_str()) {
                bail!(
                    "env file {} sets {key}: this provider decides where an instance listens, and \
                     the launcher dials the address in its registry, so declaring it points the \
                     instance and its launcher at different places. Remove the line — AGUI_HOST is \
                     yours to set.",
                    path.display()
                );
            }
            let value = value.trim().trim_matches('"').trim_matches('\'');
            pairs.push((key, value.to_string()));
        }
    }
    Ok(pairs)
}

#[cfg(test)]
mod tests {
    use std::os::unix::process::ExitStatusExt;

    use super::*;
    /// The provider's own schema is what refuses a field, not the launcher's argument parser — which
    /// is the whole point of the spec taking one opaque half.
    #[test]
    fn the_schema_refuses_another_environment_s_vocabulary() {
        let schema = LocalProvider::registration_schema().config_schema;
        let check = |value| crate::provider::contract::check_against(&schema, &value);

        let err = check(serde_json::json!({ "path": "/x", "resources": { "cpu": "500m" } }))
            .unwrap_err()
            .to_string();
        assert!(err.contains("resources"), "{err}");
        assert!(check(serde_json::json!({})).is_err(), "path is required");
        assert!(check(serde_json::json!({ "path": "/x" })).is_ok());
    }

    /// A checkout's env file is the one inbound channel the registry's checks do not cover — it is
    /// read fresh on every spawn — and the Helm chart exposes it per agent (`agents.<name>.envFile`),
    /// so this is a deployment path, not a laptop one. Addressing declared there is refused by name.
    #[test]
    fn an_env_file_cannot_move_where_an_instance_listens() {
        let dir = tempfile::tempdir().unwrap();
        for key in crate::provider::contract::ADDRESSING_ENV {
            let path = dir.path().join(format!("{key}.env"));
            std::fs::write(&path, format!("LOG_LEVEL=debug\n{key}=8102\n")).unwrap();
            let err = read_env_file(&path).unwrap_err().to_string();
            assert!(err.contains(key), "{err}");
            assert!(err.contains("AGUI_HOST is"), "the refusal says what is still allowed: {err}");
        }
    }

    /// A pid file names a group only when that group's leader still carries the instance id in
    /// its environment: a reused pid, or a process the launcher did not spawn, is never signalled.
    #[tokio::test]
    async fn a_reclaim_only_signals_the_group_the_pid_file_names_for_this_instance() {
        let dir = tempfile::tempdir().unwrap();
        let pid_path = |id: &str| dir.path().join(format!("{id}.pid"));

        let mut ours = Command::new("sleep")
            .arg("60")
            .env(brand::ENV_INSTANCE_ID, "ours")
            .process_group(0)
            .kill_on_drop(true)
            .spawn()
            .unwrap();
        let mut theirs =
            Command::new("sleep").arg("60").process_group(0).kill_on_drop(true).spawn().unwrap();
        let ours_pid = ours.id().unwrap();
        let theirs_pid = theirs.id().unwrap();
        fs::write(pid_path("ours"), ours_pid.to_string()).unwrap();
        fs::write(pid_path("theirs"), theirs_pid.to_string()).unwrap();

        reclaim_orphan("ours", &pid_path("ours")).await.unwrap();
        reclaim_orphan("theirs", &pid_path("theirs")).await.unwrap();

        assert!(
            ours.wait().await.unwrap().signal().is_some(),
            "the instance's own group was torn down"
        );
        assert!(theirs.try_wait().unwrap().is_none(), "an unmarked process is left alone");
        assert!(!pid_path("ours").exists());
        assert!(!pid_path("theirs").exists(), "a stale file is cleared");
    }

    /// The other half: everything layer 1 leaves overridable still comes through, so the refusal
    /// above did not quietly turn an env file into a list of names nobody may set.
    #[test]
    fn an_env_file_still_carries_what_it_owns() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("project.env");
        std::fs::write(
            &path,
            "# a comment\nAGUI_HOST=0.0.0.0\nBASE_URL=https://front.example.com/travel/\n\
             RAGBITS_STATE_DIR=/srv/travel\nOPENAI_API_KEY=\"sk-x\"\n",
        )
        .unwrap();
        let pairs: std::collections::BTreeMap<String, String> =
            read_env_file(&path).unwrap().into_iter().collect();
        assert_eq!(pairs["AGUI_HOST"], "0.0.0.0");
        assert_eq!(pairs["BASE_URL"], "https://front.example.com/travel/");
        assert_eq!(pairs["RAGBITS_STATE_DIR"], "/srv/travel");
        assert_eq!(pairs["OPENAI_API_KEY"], "sk-x");
    }
}
