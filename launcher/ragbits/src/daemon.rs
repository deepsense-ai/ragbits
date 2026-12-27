//! One lifetime lock per deployment, held by the serving process. A separate command
//! lock serializes the short handoff from a detached start to its child's lifetime
//! lock, so a concurrent stop or restart cannot miss a daemon being spawned.
//!
//! The owner alone publishes and removes server.json and the compatibility pid file.
//! During warmup the listener cannot answer yet. A shutdown request addresses this
//! particular generation through its private state directory, even after a port edit.

use std::fs::{self, File, OpenOptions};
use std::io::IsTerminal;
use std::os::unix::fs::OpenOptionsExt;
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::time::Duration;

use anyhow::{bail, ensure, Context, Result};
use serde::{Deserialize, Serialize};
use tokio::time::{sleep, Instant};

use crate::cli::WaitOptions;
use crate::provider::{local::Process, remote::RemoteProvider, Timeouts};
use crate::server::OwnerLink;
use crate::{brand, config};

const DOWN_DEADLINE: Duration = Duration::from_secs(30);
const POLL: Duration = Duration::from_millis(100);
pub const STATUS_HEADER: &str = "x-ragbits-local-status";

fn state_dir() -> Result<PathBuf> {
    Ok(config::home_dir()?.join("state"))
}

fn lock(dir: &Path, name: &str) -> Result<File> {
    config::create_private_dir(dir)?;
    Ok(OpenOptions::new().create(true).append(true).mode(0o600).open(dir.join(name))?)
}

fn command_lock(dir: &Path) -> Result<File> {
    let file = lock(dir, "command.lock")?;
    file.lock()?;
    Ok(file)
}

fn publish(path: &Path, bytes: &[u8]) -> Result<()> {
    use std::io::Write;
    let tmp = path.with_extension(format!("tmp-{:x}", rand::random::<u64>()));
    let mut file = OpenOptions::new().write(true).create_new(true).mode(0o600).open(&tmp)?;
    file.write_all(bytes)?;
    fs::rename(tmp, path)?;
    Ok(())
}

#[derive(Serialize, Deserialize, Clone)]
pub struct Project {
    pub name: String,
    pub framework: String,
    pub port: u16,
    pub path: String,
    pub chat_url: String,
    pub state: String,
    /// Why the project is not healthy, when its last start says.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub problem: Option<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub warnings: Vec<String>,
}

impl Project {
    fn from_config(cfg: &config::Config) -> Option<Self> {
        cfg.project.as_ref().map(|project| Self {
            name: project.name.clone(),
            framework: project.record.framework.clone(),
            port: project.record.port,
            path: project.record.path.display().to_string(),
            chat_url: format!("{}/", cfg.browser_url()),
            state: "unknown".into(),
            problem: None,
            warnings: Vec::new(),
        })
    }
}

#[derive(Serialize)]
pub struct Status {
    pub launcher: &'static str,
    pub pid: Option<u32>,
    pub port: u16,
    pub project: Option<Project>,
}

#[derive(Serialize, Deserialize)]
struct Record {
    owner: Process,
    port: u16,
    daemon: bool,
    serving: bool,
    project: Project,
    autostart: bool,
    generation: String,
}

impl Record {
    async fn answer(&self) -> Result<crate::deployment::ProjectAnswer> {
        crate::deployment::project_answer(self.port, self.owner.pid, &self.generation).await
    }

    async fn status(&self) -> Result<Status> {
        let mut project = self.project.clone();
        let launcher = if self.serving {
            let answer = self.answer().await?;
            project.state = answer.state;
            project.problem = answer.problem;
            project.warnings = answer.warnings;
            "running"
        } else {
            project.state = if self.autostart { "starting" } else { "stopped" }.into();
            "starting"
        };
        Ok(Status { launcher, pid: Some(self.owner.pid), port: self.port, project: Some(project) })
    }

    fn request_stop(&self, dir: &Path) -> Result<()> {
        publish(&dir.join("server.stop"), self.generation.as_bytes())
    }
}

fn read_record(dir: &Path) -> Result<Option<Record>> {
    let bytes = match fs::read(dir.join("server.json")) {
        Ok(bytes) => bytes,
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(err) => return Err(err.into()),
    };
    let record: Record = serde_json::from_slice(&bytes).context("reading server.json")?;
    Ok(Some(record))
}

/// A stale record cannot identify a live launcher, even after PID reuse.
fn current(dir: &Path) -> Result<Option<Record>> {
    Ok(read_record(dir)?.filter(|record| record.owner.is_running()))
}

pub async fn status() -> Result<Status> {
    if let Some(record) = current(&state_dir()?)? {
        return record.status().await;
    }
    let cfg = config::load()?;
    let pid = crate::deployment::probe(cfg.server.port).await?;
    Ok(Status {
        launcher: if pid.is_some() { "running" } else { "stopped" },
        pid,
        port: cfg.server.port,
        project: Project::from_config(&cfg),
    })
}

pub struct Owner {
    _lock: File,
    dir: PathBuf,
    record: Record,
}

impl Owner {
    pub async fn claim(cfg: &config::Config, foreground: bool) -> Result<Self> {
        let dir = state_dir()?;
        let file = lock(&dir, "server.lock")?;
        file.try_lock().context("another launcher owns this deployment")?;
        // Recover the previous generation before replacing its record. Its
        // project name or revision set may no longer be in today's config.
        if let Some(previous) = read_record(&dir)? {
            crate::provider::local::reclaim_after_crash(&dir.join("agents"), &previous.owner)
                .await?;
        }
        let pid = std::process::id();
        let record = Record {
            owner: Process::current(pid).context("cannot identify the launcher process")?,
            port: cfg.server.port,
            daemon: !foreground,
            serving: false,
            autostart: cfg.project.as_ref().is_some_and(|p| p.record.autostart),
            project: Project::from_config(cfg).context("missing project")?,
            generation: format!("{:032x}", rand::random::<u128>()),
        };
        let owner = Self { _lock: file, dir, record };
        let _ = fs::remove_file(owner.dir.join("server.failed"));
        if !foreground {
            publish(&owner.dir.join("server.pid"), format!("{pid}\n").as_bytes())?;
        }
        owner.write()?;
        Ok(owner)
    }

    fn write(&self) -> Result<()> {
        publish(&self.dir.join("server.json"), &serde_json::to_vec(&self.record)?)
    }

    pub fn serving(&mut self) -> Result<()> {
        self.record.serving = true;
        self.write()
    }

    /// Publish the project as it will run, once its ports are settled.
    pub fn set_project(&mut self, cfg: &config::Config) -> Result<()> {
        self.record.project = Project::from_config(cfg).context("missing project")?;
        self.write()
    }

    pub fn generation(&self) -> String {
        self.record.generation.clone()
    }

    /// Register both Unix signals synchronously, before any project can be spawned.
    pub fn shutdown(&self) -> Result<impl std::future::Future<Output = ()> + Send + 'static> {
        use tokio::signal::unix::{signal, SignalKind};
        let mut term = signal(SignalKind::terminate())?;
        let mut interrupt = signal(SignalKind::interrupt())?;
        let path = self.dir.join("server.stop");
        let generation = self.generation();
        Ok(async move {
            tokio::select! {
                _ = interrupt.recv() => {}
                _ = term.recv() => {}
                _ = async {
                    loop {
                        if fs::read_to_string(&path).is_ok_and(|value| value == generation) {
                            break;
                        }
                        sleep(Duration::from_millis(200)).await;
                    }
                } => {}
            }
            tracing::info!("shutting down — stopping agents");
        })
    }

    pub fn shutdown_failed(&self) -> Result<()> {
        publish(&self.dir.join("server.failed"), self.record.generation.as_bytes())
    }
}

impl Drop for Owner {
    fn drop(&mut self) {
        for name in ["server.json", "server.pid", "server.stop"] {
            let _ = fs::remove_file(self.dir.join(name));
        }
    }
}

fn startup_budget(cfg: &config::Config) -> Duration {
    let startup = match &cfg.provider {
        config::ProviderConfig::Local => Timeouts::LOOPBACK.startup,
        config::ProviderConfig::Remote(remote) => remote
            .timeouts
            .startup_s
            .map(Duration::from_secs)
            .unwrap_or(RemoteProvider::TIMEOUTS.startup),
    };
    startup.saturating_add(Duration::from_secs(15))
}

pub async fn up_detached(cfg: config::Config, options: WaitOptions, restart: bool) -> Result<()> {
    let dir = state_dir()?;
    let guard = command_lock(&dir)?;
    if restart {
        ensure!(
            cfg.project.is_some(),
            "no project here; run `ragbits restart` in the project directory"
        );
        crate::config::validate_revisions(&cfg)?;
        crate::config::validate_env(&cfg)?;
        crate::config::validate_ports(&cfg)?;
        crate::config::validate_storage_execution(&cfg, None)?;
        if let Some(record) = current(&dir)? {
            if record.port != cfg.server.port {
                // A failed port edit must leave the working daemon in place.
                std::net::TcpListener::bind((cfg.server.bind, cfg.server.port))
                    .context("cannot bind the new launcher port, keeping the current launcher")?;
            }
        }
        down_locked(&dir).await?;
    }
    let budget = options.timeout.map(Duration::from_secs).unwrap_or_else(|| startup_budget(&cfg));
    let log_path = dir.join("server.log");
    let start = Instant::now();
    let (record, mut child) = if let Some(record) = current(&dir)? {
        ensure!(record.daemon, "this deployment is in the foreground; stop it with Ctrl-C");
        (record, None)
    } else {
        if crate::deployment::probe(cfg.server.port).await?.is_some() {
            bail!("a launcher already answers on port {} — stop it first", cfg.server.port);
        }
        let log = OpenOptions::new().create(true).append(true).mode(0o600).open(&log_path)?;
        let mut child = std::process::Command::new(std::env::current_exe()?)
            .args(["up", "--detached"])
            .stdin(Stdio::null())
            .stdout(Stdio::from(log.try_clone()?))
            .stderr(Stdio::from(log))
            .process_group(0)
            .spawn()
            .context("spawning the daemon process")?;
        loop {
            if let Some(record) = current(&dir)? {
                if record.owner.pid == child.id() {
                    break (record, Some(child));
                }
            }
            if child.try_wait()?.is_some() {
                bail!("daemon exited during startup — see {}", log_path.display());
            }
            if start.elapsed() >= Duration::from_secs(15) {
                child.kill()?;
                child.wait()?;
                bail!("daemon did not claim its deployment — see {}", log_path.display());
            }
            sleep(POLL).await;
        }
    };
    // A concurrent down may now interrupt startup, including the health wait.
    drop(guard);
    let result = wait_for_start(&dir, &record, options.wait, start, budget).await;
    if let Err(err) = result {
        if let Some(child) = child.as_mut() {
            if child.try_wait()?.is_none() {
                let _guard = command_lock(&dir)?;
                if current(&dir)?.is_some_and(|r| r.generation == record.generation) {
                    stop(&dir, &record).await?;
                }
            }
        }
        return Err(err).with_context(|| format!("startup failed — see {}", log_path.display()));
    }
    let project = result?;
    let state = &project.state;
    println!(
        "{} daemon running (pid {}) — {}, project: {}, log at {}",
        brand::BRAND_DISPLAY,
        record.owner.pid,
        record.project.chat_url,
        state,
        log_path.display()
    );
    println!(
        "stop it with `{} down`; follow the project with `{} logs -f`",
        brand::BRAND,
        brand::BRAND
    );
    let link = record.answer().await.ok().and_then(|answer| answer.owner_setup);
    // Output that is not a terminal often ends up in a CI log, read by more people than may claim
    // this deployment.
    let owner = link.as_deref().map(|link| match std::io::stdout().is_terminal() {
        true => OwnerLink::Shown(link),
        false => OwnerLink::InLog(&log_path),
    });
    let project_log = match &cfg.provider {
        config::ProviderConfig::Local => Some(config::agent_log_path(&project.name)?),
        config::ProviderConfig::Remote(_) => None,
    };
    println!("\n{}\n", crate::server::addresses(&project.chat_url, project_log.as_deref(), owner));
    for warning in &project.warnings {
        println!("  warning: {}\n", warning.replace('\n', "\n  "));
    }
    if child.is_some() && record.autostart && matches!(state.as_str(), "stopped" | "degraded") {
        bail!(
            "project startup failed ({state}); launcher available for diagnosis — see {}{}",
            log_path.display(),
            project.problem.map(|text| format!("\n{text}")).unwrap_or_default()
        );
    }
    Ok(())
}

async fn wait_for_start(
    dir: &Path,
    owner: &Record,
    wait: bool,
    start: Instant,
    budget: Duration,
) -> Result<Project> {
    loop {
        ensure!(start.elapsed() < budget, "startup timed out after {budget:?}");
        let record = current(dir)?
            .filter(|r| r.generation == owner.generation)
            .context("daemon exited during startup")?;
        if record.serving {
            let result =
                tokio::time::timeout(budget.saturating_sub(start.elapsed()), record.status())
                    .await
                    .with_context(|| format!("startup timed out after {budget:?}"))?;
            if let Ok(status) = result {
                let project = status.project.context("missing project")?;
                if !wait || project.state == "healthy" {
                    return Ok(project);
                }
                let explain = |fallback: &str| project.problem.clone().unwrap_or(fallback.into());
                ensure!(
                    project.state != "degraded",
                    explain("one or more local instances exited during startup")
                );
                ensure!(
                    project.state != "stopped",
                    explain("project is stopped; see `ragbits logs` or check autostart")
                );
            }
        }
        sleep(POLL).await;
    }
}

pub async fn down() -> Result<()> {
    let dir = state_dir()?;
    let _guard = command_lock(&dir)?;
    down_locked(&dir).await
}

async fn down_locked(dir: &Path) -> Result<()> {
    if let Some(record) = current(dir)? {
        ensure!(record.daemon, "launcher is in the foreground; stop it with Ctrl-C");
        stop(dir, &record).await?;
    } else {
        // Older daemons only wrote a PID. Never signal that number without live
        // confirmation from the deployment, and never accept a process-group ID.
        let path = dir.join("server.pid");
        let file = lock(dir, "server.lock")?;
        file.try_lock().context("launcher is changing state; try again")?;
        if let Some(record) = read_record(dir)? {
            ensure!(!record.owner.is_running(), "launcher is changing state; try again");
            // A stale generation record is stronger evidence than a bare PID,
            // including when the original launcher PID has been reused.
            crate::provider::local::reclaim_after_crash(&dir.join("agents"), &record.owner).await?;
            for name in ["server.json", "server.pid", "server.stop"] {
                let _ = fs::remove_file(dir.join(name));
            }
        } else if path.exists() {
            let pid: i32 =
                fs::read_to_string(&path)?.trim().parse().context("invalid daemon PID")?;
            ensure!(pid > 1, "invalid daemon PID");
            if let Some(process) = Process::current(pid as u32).filter(Process::is_running) {
                ensure!(
                    crate::deployment::probe(config::load()?.server.port).await?
                        == Some(process.pid),
                    "pid file does not identify this deployment; refusing to signal pid {pid}"
                );
                if unsafe { libc::kill(pid, libc::SIGTERM) } != 0 {
                    return Err(std::io::Error::last_os_error().into());
                }
                wait_for_exit(&process).await?;
            }
            fs::remove_file(path)?;
        } else {
            println!("{} daemon already stopped", brand::BRAND_DISPLAY);
            return Ok(());
        }
    }
    println!("{} daemon stopped", brand::BRAND_DISPLAY);
    Ok(())
}

async fn stop(dir: &Path, record: &Record) -> Result<()> {
    record.request_stop(dir)?;
    wait_for_exit(&record.owner).await?;
    ensure!(
        !fs::read_to_string(dir.join("server.failed")).is_ok_and(|v| v == record.generation),
        "launcher exited but one or more process groups failed to stop; see server.log"
    );
    Ok(())
}

async fn wait_for_exit(process: &Process) -> Result<()> {
    let started = Instant::now();
    while process.is_running() {
        ensure!(
            started.elapsed() < DOWN_DEADLINE,
            "daemon (pid {}) did not exit within {DOWN_DEADLINE:?}; shutdown incomplete",
            process.pid
        );
        sleep(POLL).await;
    }
    Ok(())
}
