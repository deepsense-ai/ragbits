//! The **local execution provider**: it answers the seam's duties by running each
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
//! the cancellation rule: stopping a project tears down all of its work.
//!
//! Each group's leader is also recorded in `state/agents/<instance>.pid` (`local/orphan.rs`). A
//! launcher that dies without running its teardown (SIGKILL, a crashed terminal) leaves the group
//! alive and its port or socket held, and the next `up` used to refuse it as occupied. Now the
//! next launcher reads the file, verifies that the launcher which spawned the group is gone and
//! that the leader is still the very process it recorded (same pid, same start), and tears the
//! group down before it checks the instance's address — per instance, so many agents under one
//! launcher reclaim independently. On macOS, which has no parent-death signal, this is
//! the only cleanup there is. An address held by anything the file does not prove is still refused.

use std::collections::HashMap;
use std::fs;
use std::process::Stdio;
use std::sync::{Arc, LazyLock};
use std::time::Duration;

use anyhow::{bail, Context, Result};
use tokio::process::{Child, Command};
use tokio::sync::{watch, Mutex};
use tracing::{info, warn};

use crate::brand;
use crate::config::{agent_log_path, agent_pid_path, create_private_dir, ProjectRecord};
use crate::provider::contract::{Capabilities, RegistrationSchema};
use crate::provider::{ProjectState, Timeouts};
use crate::upstream::{probe_instance, Answer, Upstream};

mod orphan;
mod port;
pub(crate) use orphan::{reclaim_after_crash, Process};
use port::PortClaim;

const SIGKILL_GRACE: Duration = Duration::from_secs(5);

/// A stop continues even if the request that initiated it is cancelled. A later
/// stop (including launcher shutdown) joins the same cleanup before returning.
type Stopping = watch::Receiver<Option<Result<(), String>>>;

enum InstanceProcess {
    Running(Child),
    Stopping(Stopping),
}

#[derive(Default)]
struct Supervisor {
    children: HashMap<String, InstanceProcess>,
    closing: bool,
}

impl Supervisor {
    fn running(&mut self, id: &str) -> Result<bool> {
        let Some(InstanceProcess::Running(child)) = self.children.get_mut(id) else {
            return Ok(false);
        };
        // try_wait reaps the wrapper and clears Child::id. Its group can still
        // hold the port, so capture the id first and immediately start teardown.
        let pid = child.id().context("missing instance pid")?;
        if child.try_wait()?.is_none() {
            return Ok(true);
        }
        self.stop(id, pid);
        Ok(false)
    }

    fn begin_stop(&mut self, id: &str) -> Option<Stopping> {
        match self.children.get(id)? {
            InstanceProcess::Stopping(rx) => Some(rx.clone()),
            InstanceProcess::Running(child) => {
                let pid = child.id().expect("unreaped child");
                Some(self.stop(id, pid))
            }
        }
    }

    fn forget_stop(&mut self, id: &str, completed: &Stopping) {
        if matches!(self.children.get(id), Some(InstanceProcess::Stopping(active)) if active.same_channel(completed))
        {
            self.children.remove(id);
        }
    }

    fn stop(&mut self, id: &str, pid: u32) -> Stopping {
        let (tx, rx) = watch::channel(None);
        let entry = self.children.get_mut(id).expect("tracked child");
        let InstanceProcess::Running(mut child) =
            std::mem::replace(entry, InstanceProcess::Stopping(rx.clone()))
        else {
            unreachable!("only a running child starts teardown")
        };
        let id = id.to_owned();
        // A reaped leader whose group is already gone must never be signalled later.
        let gone = child.id().is_none() && !orphan::group_alive(pid as i32);
        if !gone {
            orphan::signal_group(pid, libc::SIGTERM);
        }
        tokio::spawn(async move {
            let result = if gone { Ok(()) } else { wait_for_group(&id, pid, &mut child).await };
            if result.is_ok() {
                if let Ok(path) = agent_pid_path(&id) {
                    let _ = fs::remove_file(path);
                }
                info!(instance = %id, "agent stopped");
            } else if let Err(err) = &result {
                warn!(instance = %id, "stop failed: {err:#}");
            }
            tx.send_replace(Some(result.map_err(|err| format!("{err:#}"))));
        });
        rx
    }
}

async fn join_stop(mut stop: Stopping) -> Result<()> {
    let result = stop.wait_for(Option::is_some).await.context("instance cleanup interrupted")?;
    result.as_ref().expect("finished").clone().map_err(anyhow::Error::msg)
}

/// Wait for a teardown, then stop tracking it whether or not it succeeded. A failed one is
/// forgotten too, or every later start or stop of the instance would replay its error until the
/// launcher restarted. The pid file outlives a failed stop, so the next start's `claim_address`
/// reclaims whatever is left of the group.
async fn settle_stop(supervisor: &Mutex<Supervisor>, id: &str, stop: Stopping) -> Result<()> {
    let result = join_stop(stop.clone()).await;
    supervisor.lock().await.forget_stop(id, &stop);
    result
}

/// What the last start has to tell whoever asked for it, beyond the project's state.
#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct StartReport {
    /// Why the project is not running.
    pub problem: Option<String>,
    /// What to know about a project that may well be running.
    pub warnings: Vec<String>,
}

pub struct LocalProvider {
    supervisor: Mutex<Supervisor>,
    /// The port of each TCP instance, held while this launcher runs, its instance or not.
    ports: Mutex<HashMap<String, PortClaim>>,
    report: std::sync::Mutex<StartReport>,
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
    /// the record store the project hosts own.
    storage: crate::config::StorageConfig,
}

impl LocalProvider {
    /// Builds nothing (it runs code it is pointed at), provisions no declarable storage (every
    /// instance gets a private state directory, but a spec cannot ask for a size or a class), and
    /// resolves no secret references (values arrive through the environment and the project's env
    /// file). Replicas and revisions it does honour — one process per replica, each with its own
    /// port and its own database — so weighted A/B is a launcher feature, not a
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
            supervisor: Mutex::new(Supervisor::default()),
            ports: Mutex::default(),
            report: std::sync::Mutex::default(),
            client,
            server_port,
            identity,
            project_config,
            public_url,
            storage,
        })
    }

    pub fn report(&self) -> StartReport {
        self.report.lock().unwrap_or_else(|err| err.into_inner()).clone()
    }

    fn update_report(&self, update: impl FnOnce(&mut StartReport)) {
        update(&mut self.report.lock().unwrap_or_else(|err| err.into_inner()));
    }

    /// Claim a port for every TCP instance, before the record is handed to anything that dials it.
    ///
    /// Every new project is configured on the same port, so a second one started on the machine
    /// finds it taken. It runs on the next free port instead: only the launcher dials the project's
    /// port. The configuration keeps the port it names and the next start tries it again. With
    /// `keep` (`RAGBITS_PROJECT_PORT` chose the port for this very run) the port is not replaced,
    /// and starting the instance reports it.
    pub async fn claim_ports(
        &self,
        name: &str,
        record: &mut ProjectRecord,
        keep: bool,
    ) -> Result<()> {
        let mut ports = self.ports.lock().await;
        for instance in crate::routing::instances(name, record) {
            let Upstream::Tcp(port) = instance.upstream else { continue };
            // An orphan of this very instance may be what holds the port.
            orphan::reclaim(&instance.id, &agent_pid_path(&instance.id)?).await;
            if let Some(claim) = PortClaim::take(port)? {
                ports.insert(instance.id, claim);
                continue;
            }
            if keep {
                continue;
            }
            let reserved: Vec<u16> = crate::config::reserved_ports(record).collect();
            let claim = PortClaim::take_after(port, &reserved)?
                .with_context(|| format!("port {port} is taken, and so are the ports after it"))?;
            let warning = format!(
                "port {port} is taken by another process, so {} listens on port {} until the next \
                 start",
                instance.id, claim.port
            );
            warn!(instance = %instance.id, "{warning}");
            self.update_report(|report| report.warnings.push(warning));
            match record.revisions.iter_mut().find(|r| r.id == instance.revision) {
                Some(revision) => revision.ports[instance.replica as usize] = claim.port,
                None => record.port = claim.port,
            }
            ports.insert(instance.id, claim);
        }
        Ok(())
    }

    /// Spawn every instance of an agent (idempotent per instance: a live child keeps running).
    /// A legacy record is exactly one instance whose id is the agent name, so the single-process
    /// path is unchanged; a revisioned record spawns one process per replica, each with its own
    /// port, log, and state directory (its embedded database admits one owning process).
    pub async fn start(&self, name: &str, record: &ProjectRecord) -> Result<()> {
        self.update_report(|report| report.problem = None);
        for instance in crate::routing::instances(name, record) {
            if let Err(err) = self.start_instance(name, record, &instance).await {
                self.update_report(|report| report.problem = Some(format!("{err:#}")));
                return Err(err);
            }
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
        let mut supervisor = self.supervisor.lock().await;
        loop {
            anyhow::ensure!(!supervisor.closing, "launcher is shutting down");
            if supervisor.running(&instance.id)? {
                return Ok(());
            }
            let Some(InstanceProcess::Stopping(stop)) = supervisor.children.get(&instance.id)
            else {
                break;
            };
            let stop = stop.clone();
            drop(supervisor);
            settle_stop(&self.supervisor, &instance.id, stop).await?;
            supervisor = self.supervisor.lock().await;
        }
        let pid_path = agent_pid_path(&instance.id)?;
        claim_address(&self.ports, instance, record.socket.as_deref(), &pid_path).await?;

        let (run_path, command, env_file) = launch_settings(record, instance);
        let port = match instance.upstream {
            Upstream::Tcp(port) => port,
            // A socket instance keeps its registered port reserved, and this provider never
            // produces a Url. Spelled out rather than caught by `_`, so a future transport has to
            // be thought about here too.
            Upstream::Unix(_) | Upstream::Url(_) => record.port,
        };

        let log_path = agent_log_path(&instance.id)?;
        if let Some(parent) = log_path.parent() {
            create_private_dir(parent)?;
        }
        let log = fs::OpenOptions::new().create(true).append(true).open(&log_path)?;

        let (program, args) = command.split_first().context("agent command must not be empty")?;
        // The instance's state dir (its embedded database lives there): created before spawn so
        // the server never has to guess a location, exported before the env file merges so a
        // project can still override it explicitly. Keyed by instance id: replicas must never
        // share a database file, and a legacy agent's dir keeps its old name.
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
        // layer's localhost dev default, and the launcher knows the answer: it serves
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
        // Linux only: a launcher that dies without its teardown still takes the direct child down
        // with it. Elsewhere the pid file is the whole of the cleanup, and on Linux it covers a
        // leader that survives this signal. A grandchild that outlives its leader cannot be
        // verified by the next start, which names it in a warning and leaves it running.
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
        let pid = child.id();
        // Supervised before it is recorded: a pid file that cannot be written must not leave a
        // running child that stop() has no handle on.
        supervisor.children.insert(instance.id.clone(), InstanceProcess::Running(child));
        if let Some(pid) = pid {
            if let Err(err) = orphan::record(&pid_path, pid) {
                warn!(
                    instance = %instance.id,
                    "{err:#}; should this launcher die uncleanly, the next one will not reclaim \
                     this instance"
                );
            }
        }
        Ok(())
    }

    /// Proxy tests supply HTTP listeners in-process; track a real child for their lifecycle.
    #[cfg(test)]
    pub async fn attach_test_process(&self, id: &str) {
        let child =
            Command::new("sleep").arg("60").process_group(0).kill_on_drop(true).spawn().unwrap();
        self.supervisor
            .lock()
            .await
            .children
            .insert(id.to_owned(), InstanceProcess::Running(child));
    }

    /// Stop every instance of an agent. Returns whether anything was actually running.
    pub async fn stop(&self, name: &str, record: &ProjectRecord) -> Result<bool> {
        self.update_report(|report| report.problem = None);
        let mut stopped = false;
        for instance in crate::routing::instances(name, record) {
            stopped |= self.stop_instance(&instance.id).await?;
        }
        Ok(stopped)
    }

    async fn stop_instance(&self, id: &str) -> Result<bool> {
        let Some(stop) = self.supervisor.lock().await.begin_stop(id) else {
            return Ok(false);
        };
        settle_stop(&self.supervisor, id, stop).await?;
        Ok(true)
    }

    /// Start every teardown before waiting so the grace period applies once
    /// across all replicas. No in-flight admin request can spawn a replacement.
    pub async fn stop_all(&self) -> Result<()> {
        let stops = {
            let mut supervisor = self.supervisor.lock().await;
            supervisor.closing = true;
            let ids: Vec<_> = supervisor.children.keys().cloned().collect();
            ids.into_iter()
                .filter_map(|id| supervisor.begin_stop(&id).map(|stop| (id, stop)))
                .collect::<Vec<_>>()
        };
        let mut failed = Vec::new();
        for (id, stop) in stops {
            if join_stop(stop).await.is_err() {
                failed.push(id);
            }
        }
        if !failed.is_empty() {
            bail!("failed to stop process groups: {}", failed.join(", "));
        }
        Ok(())
    }

    pub async fn is_running(&self, id: &str) -> bool {
        self.supervisor.lock().await.running(id).unwrap_or(false)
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

    /// The console reports whether any instance can serve. A CLI readiness
    /// check must also catch a failed rollout while a previous build still serves.
    pub async fn readiness(&self, name: &str, record: &ProjectRecord) -> &'static str {
        let instances = crate::routing::instances(name, record);
        let mut live = 0;
        for instance in &instances {
            if self.is_running(&instance.id).await {
                live += 1;
            }
        }
        if live == 0 {
            return "stopped";
        }
        if live != instances.len() {
            return "degraded";
        }
        for instance in &instances {
            if !self.instance_healthy(instance).await {
                return "starting";
            }
        }
        "healthy"
    }

    /// Wait until every instance answers `/health`, up to the shared startup deadline.
    pub async fn await_healthy(&self, name: &str, record: &ProjectRecord) -> Result<()> {
        let result = self.wait_for_instances(name, record).await;
        // Asked only now: `uv run` may have installed another `rb2` on its way up.
        let mismatch = crate::routing::instances(name, record).iter().find_map(|instance| {
            let (path, command, _) = launch_settings(record, instance);
            crate::rb2_version::mismatch(path, command)
        });
        match result {
            Ok(()) => {
                if let Some(mismatch) = mismatch {
                    warn!("{mismatch}");
                    self.update_report(|report| report.warnings.push(mismatch));
                }
                Ok(())
            }
            Err(err) => {
                let mismatch = mismatch.map(|text| format!("\n{text}")).unwrap_or_default();
                let err = anyhow::anyhow!("{err:#}{mismatch}");
                self.update_report(|report| report.problem = Some(err.to_string()));
                Err(err)
            }
        }
    }

    async fn wait_for_instances(&self, name: &str, record: &ProjectRecord) -> Result<()> {
        let started = tokio::time::Instant::now();
        for instance in crate::routing::instances(name, record) {
            loop {
                let running = self.is_running(&instance.id).await;
                let intruder = match self.probe(&instance).await {
                    Answer::Expected if running => {
                        info!(instance = %instance.id, upstream = %instance.upstream, "agent healthy");
                        break;
                    }
                    Answer::Another(Some(id)) => {
                        format!("{} is answered by another project's {id:?}; ", instance.upstream)
                    }
                    Answer::Another(None) => {
                        format!(
                            "{} is answered by a server no launcher started; ",
                            instance.upstream
                        )
                    }
                    _ => String::new(),
                };
                let log = agent_log_path(&instance.id)?;
                if !running {
                    bail!(
                        "{intruder}{} exited before becoming healthy — see {}",
                        instance.id,
                        log.display()
                    );
                }
                if started.elapsed() > Self::TIMEOUTS.startup {
                    bail!(
                        "{intruder}{} did not answer /health within {:?} — see {}",
                        instance.id,
                        Self::TIMEOUTS.startup,
                        log.display()
                    );
                }
                tokio::time::sleep(Duration::from_millis(500)).await;
            }
        }
        Ok(())
    }

    /// A reachable upstream for launcher-to-project administration calls: the first instance
    /// answering `/health`. With one instance this is today's behavior; with several it means
    /// project user administration talks to one replica's directory (the fragmentation
    /// caveat of revisions).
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
        self.is_running(&instance.id).await && self.probe(instance).await == Answer::Expected
    }

    async fn probe(&self, instance: &crate::routing::Instance) -> Answer {
        probe_instance(&self.client, &instance.upstream, &instance.id, Self::TIMEOUTS.health).await
    }
}

/// Where an instance runs, its command and its env file. A field its revision leaves unset is the
/// project's.
fn launch_settings<'a>(
    record: &'a ProjectRecord,
    instance: &crate::routing::Instance,
) -> (&'a std::path::PathBuf, &'a Vec<String>, Option<&'a String>) {
    let revision = record.revisions.iter().find(|r| r.id == instance.revision);
    (
        revision.and_then(|r| r.path.as_ref()).unwrap_or(&record.path),
        revision.and_then(|r| r.command.as_ref()).unwrap_or(&record.command),
        revision.and_then(|r| r.env_file.as_ref()).or(record.env_file.as_ref()),
    )
}

/// A wrapper can exit before the server it launched. Reap the wrapper while waiting
/// for the group, or its own zombie would keep the group alive on Linux.
async fn wait_for_group(id: &str, pid: u32, child: &mut Child) -> Result<()> {
    let pgid = i32::try_from(pid)?;
    anyhow::ensure!(pgid > 1, "invalid process group");
    let wait = async |child: &mut Child| {
        child.wait().await?;
        while orphan::group_alive(pgid) {
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        Ok::<_, anyhow::Error>(())
    };
    if let Ok(result) = tokio::time::timeout(SIGKILL_GRACE, wait(child)).await {
        return result;
    }
    warn!(
        instance = id,
        "process group ignored SIGTERM for {SIGKILL_GRACE:?}; escalating to SIGKILL"
    );
    orphan::signal_group(pid, libc::SIGKILL);
    tokio::time::timeout(SIGKILL_GRACE, wait(child))
        .await
        .with_context(|| format!("instance {id}: process group {pgid} survived SIGKILL"))?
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

/// Clear the way for an instance: reclaim the group a previous launcher left running for it, then
/// refuse an address another process still holds. In this order on purpose — with the checks
/// first, an orphan still listening on its port got its own instance refused as "occupied", and
/// was never reclaimed at all.
async fn claim_address(
    ports: &Mutex<HashMap<String, PortClaim>>,
    instance: &crate::routing::Instance,
    socket: Option<&std::path::Path>,
    pid_path: &std::path::Path,
) -> Result<()> {
    orphan::reclaim(&instance.id, pid_path).await;
    if let Upstream::Tcp(port) = instance.upstream {
        let mut ports = ports.lock().await;
        let free = if ports.get(&instance.id).is_some_and(|claim| claim.port == port) {
            port::is_free(port)?
        } else {
            let claim = PortClaim::take(port)?;
            let free = claim.is_some();
            ports.extend(claim.map(|claim| (instance.id.clone(), claim)));
            free
        };
        anyhow::ensure!(
            free,
            "port {port} of {} is taken by another process; stop that process, or choose another \
             port with {} or [project] port",
            instance.id,
            brand::ENV_PROJECT_PORT
        );
    }
    if let Some(socket) = socket {
        prepare_socket(socket).await?;
    }
    Ok(())
}

/// The built chat UI to hand agents that don't bundle their own: an explicit
/// `RAGBITS_FRONTEND_DIST` on the launcher wins; otherwise the dev checkout's
/// `channels/web/apps/chat/dist`, then the prebuilt one `/init` unpacked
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
/// every spawn from a path the launcher does not own, so addressing has to be refused right here.
/// `AGUI_HOST` stays the project's to set: it selects an interface, not an address.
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
    /// read fresh on every spawn —
    /// and a deployment may set it per agent, so this is not only a laptop path. Addressing declared there is refused by name.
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

    /// An orphan still listening on its instance's port is reclaimed before the port is checked —
    /// the other order refused the very instance the orphan belonged to — while a holder no pid
    /// file proves is refused as before.
    #[tokio::test]
    async fn an_orphan_holding_the_port_is_reclaimed_before_the_port_is_checked() {
        let dir = tempfile::tempdir().unwrap();
        let pid_path = dir.path().join("held.pid");
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        // Holds the port as its stdin; this process lets go of it once the command is dropped.
        let mut held = Command::new("sleep")
            .arg("60")
            .stdin(Stdio::from(std::os::fd::OwnedFd::from(listener)))
            .process_group(0)
            .kill_on_drop(true)
            .spawn()
            .unwrap();
        let instance = crate::routing::Instance {
            id: "held".to_string(),
            revision: "r".to_string(),
            replica: 0,
            upstream: Upstream::Tcp(port),
        };
        let ports = Mutex::default();

        let refused = claim_address(&ports, &instance, None, &pid_path).await.unwrap_err();
        assert!(refused.to_string().contains(&format!("port {port} of held")), "{refused:#}");

        orphan::record(&pid_path, held.id().unwrap()).unwrap();
        let (claimed, exit) =
            tokio::join!(claim_address(&ports, &instance, None, &pid_path), held.wait());
        claimed.unwrap();
        assert_eq!(exit.unwrap().signal(), Some(libc::SIGTERM), "the orphan was torn down");
        assert!(port::is_released(port), "and its port is free");
        assert!(!pid_path.exists());
    }

    /// A failed teardown reports its error once and is then forgotten, so the next start or stop
    /// of the instance tries again rather than failing on the old error forever.
    #[tokio::test]
    async fn a_failed_stop_is_reported_once_and_then_forgotten() {
        let supervisor = Mutex::new(Supervisor::default());
        let (tx, rx) = watch::channel(None);
        tx.send_replace(Some(Err("process group 42 survived SIGKILL".to_string())));
        supervisor.lock().await.children.insert("stuck".to_string(), InstanceProcess::Stopping(rx));

        let stop = supervisor.lock().await.begin_stop("stuck").expect("tracked");
        let err = settle_stop(&supervisor, "stuck", stop).await.unwrap_err();
        assert!(err.to_string().contains("survived SIGKILL"), "{err:#}");

        let mut supervisor = supervisor.lock().await;
        assert!(supervisor.begin_stop("stuck").is_none(), "nothing left to replay");
        assert!(!supervisor.running("stuck").unwrap());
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
