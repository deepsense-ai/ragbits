//! Daemon mode: `ragbits up --daemon` detaches the launcher, `ragbits down` stops it.
//!
//! Not a classic double-fork daemonize — the child is simply this same binary re-executed as
//! `ragbits up`, spawned into its own process group with stdio pointed at the server log. That keeps
//! the daemon and the foreground server one code path (same supervisor, same admin surface, same
//! teardown), survives the terminal closing (a new group is never the terminal's foreground group,
//! so it sees no SIGHUP), and needs no fork-inside-tokio gymnastics. The pid file under the state
//! dir is the handle `down` uses; liveness is always re-checked against the health endpoint, so a
//! stale file from a crashed daemon never blocks the next `up`.

use std::fs;
use std::os::unix::process::CommandExt;
use std::process::Stdio;
use std::time::Duration;

use anyhow::{bail, Context, Result};

use crate::{brand, config};

/// How long `down` lets a SIGTERM'd daemon finish stopping its agents before SIGKILL. Generous on
/// purpose: the daemon's own shutdown gives each agent group a 5s grace, serially.
const DOWN_DEADLINE: Duration = Duration::from_secs(30);
/// How long `up --daemon` waits for the child to answer `/health` before reporting failure.
const SPAWN_DEADLINE: Duration = Duration::from_secs(15);

pub fn pid_path() -> Result<std::path::PathBuf> {
    Ok(config::home_dir()?.join("state").join("server.pid"))
}

pub fn server_log_path() -> Result<std::path::PathBuf> {
    Ok(config::home_dir()?.join("state").join("server.log"))
}

fn read_pid() -> Option<i32> {
    let raw = fs::read_to_string(pid_path().ok()?).ok()?;
    raw.trim().parse().ok()
}

fn alive(pid: i32) -> bool {
    // Signal 0: existence check only.
    unsafe { libc::kill(pid, 0) == 0 }
}

/// Detach a `ragbits up` child and wait until its admin server answers, so "it's running" is a
/// verified fact by the time this returns, not a hope.
pub async fn up_detached(cfg: config::Config) -> Result<()> {
    let port = cfg.server.port;
    if crate::deployment::probe(port).await?.is_some() {
        bail!("a {} server already answers on port {port} — nothing to do", brand::BRAND);
    }
    if let Some(pid) = read_pid() {
        if alive(pid) {
            bail!("a {} daemon is already running (pid {pid})", brand::BRAND);
        }
    }

    let log_path = server_log_path()?;
    if let Some(parent) = log_path.parent() {
        fs::create_dir_all(parent)?;
    }
    let log = fs::OpenOptions::new().create(true).append(true).open(&log_path)?;
    let exe = std::env::current_exe().context("resolving the launcher binary path")?;
    let mut child = std::process::Command::new(exe)
        .args(["up", "--detached"])
        .stdin(Stdio::null())
        .stdout(Stdio::from(log.try_clone()?))
        .stderr(Stdio::from(log))
        .process_group(0)
        .spawn()
        .context("spawning the daemon process")?;
    let pid = child.id();
    fs::write(pid_path()?, format!("{pid}\n"))?;

    let started = tokio::time::Instant::now();
    loop {
        // During startup the bound listener queues requests while instances warm up.
        // A probe timeout is not startup failure; keep waiting within the overall deadline.
        if matches!(crate::deployment::probe(port).await, Ok(Some(found)) if found == pid) {
            println!(
                "{} daemon running (pid {pid}) — http://127.0.0.1:{port}, log at {}",
                brand::BRAND_DISPLAY,
                log_path.display()
            );
            println!(
                "stop it with `{} down`; follow the project with `{} logs -f`",
                brand::BRAND,
                brand::BRAND
            );
            return Ok(());
        }
        if child.try_wait()?.is_some() {
            let _ = fs::remove_file(pid_path()?);
            bail!("daemon exited during startup — see {}", log_path.display());
        }
        if started.elapsed() > SPAWN_DEADLINE {
            bail!(
                "daemon (pid {pid}) did not answer /health within {SPAWN_DEADLINE:?} — see {}",
                log_path.display()
            );
        }
        tokio::time::sleep(Duration::from_millis(200)).await;
    }
}

/// SIGTERM the daemon and wait for it to exit — its graceful-shutdown path stops every agent
/// before the process ends, so waiting is what guarantees nothing is leaked.
pub async fn down() -> Result<()> {
    let Some(pid) = read_pid() else {
        bail!("no daemon pid file — is the {} daemon running?", brand::BRAND);
    };
    if !alive(pid) {
        let _ = fs::remove_file(pid_path()?);
        bail!("daemon (pid {pid}) is not running — removed the stale pid file");
    }
    let cfg = config::load()?;
    if crate::deployment::probe(cfg.server.port).await? != Some(pid as u32) {
        bail!("pid file does not identify this deployment; refusing to signal pid {pid}");
    }
    unsafe {
        libc::kill(pid, libc::SIGTERM);
    }
    let started = tokio::time::Instant::now();
    while alive(pid) {
        if started.elapsed() > DOWN_DEADLINE {
            eprintln!("daemon ignored SIGTERM for {DOWN_DEADLINE:?}; escalating to SIGKILL");
            unsafe {
                libc::kill(pid, libc::SIGKILL);
            }
            // SIGKILL skips the daemon's shutdown path, so agent process groups it supervised
            // are orphaned, not stopped — say so instead of pretending this was clean.
            eprintln!(
                "note: force-killed — agents it supervised may still be running (`{} list`)",
                brand::BRAND
            );
            break;
        }
        tokio::time::sleep(Duration::from_millis(200)).await;
    }
    let _ = fs::remove_file(pid_path()?);
    println!("{} daemon stopped", brand::BRAND_DISPLAY);
    Ok(())
}
