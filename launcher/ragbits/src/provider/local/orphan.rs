//! The pid file the local execution provider keeps for each instance, and the reclaim it drives.
//!
//! A launcher that dies without its teardown (SIGKILL, a crashed terminal) leaves each instance's
//! process group running and holding its port or socket — always on macOS, which has no
//! parent-death signal. So right after a spawn the launcher records two processes in
//! `state/agents/<instance>.pid`: the group's leader and the launcher itself, each as a pid and
//! the start the kernel reported for it. Before the instance starts again, [`reclaim`] tears the
//! group down only when the file proves the group is that instance's: the launcher it names is
//! gone, and the leader is still the very process it recorded — same pid, same start, still
//! leading its group. A reused pid, a bare pid from an older launcher, an unreadable file, or a
//! group whose leader already exited is never signalled.
//!
//! The instance carries `RAGBITS_INSTANCE_ID`, but reclaim does not read it: another process's
//! environment is behind `/proc` on Linux, and macOS leaves it out for Apple's platform binaries,
//! so a `sh -c` leader could never be verified there. A pid and its start name exactly one process.

use std::fs;
use std::path::Path;
use std::time::Duration;

use anyhow::{Context, Result};
use serde::{Deserialize, Serialize};
use tracing::{debug, info, warn};

use super::SIGKILL_GRACE;

/// One process as the kernel reports it right now.
#[derive(Debug, Clone, PartialEq, Eq)]
struct ProcessStat {
    /// When the kernel created the process, prefixed with the system that said so. With the pid
    /// it names one process: a reused pid starts later, and a record from another boot or another
    /// system never matches.
    start: String,
    /// The process group it is in; a group the launcher created carries its leader's pid.
    pgid: libc::pid_t,
    /// Exited but not yet reaped: it holds no port or socket any more.
    zombie: bool,
}

#[cfg(target_os = "linux")]
fn process_stat(pid: libc::pid_t) -> Option<ProcessStat> {
    let (state, pgid, ticks) = parse_proc_stat(&fs::read(format!("/proc/{pid}/stat")).ok()?)?;
    // The start is counted in clock ticks since boot, which repeat after a reboot; the boot id
    // keeps a record from an earlier boot from ever matching.
    let boot = fs::read_to_string("/proc/sys/kernel/random/boot_id").ok()?;
    Some(ProcessStat {
        start: format!("linux:{}:{ticks}", boot.trim()),
        pgid,
        zombie: matches!(state, b'Z' | b'X'),
    })
}

#[cfg(target_os = "macos")]
fn process_stat(pid: libc::pid_t) -> Option<ProcessStat> {
    let mut info = std::mem::MaybeUninit::<libc::proc_bsdinfo>::uninit();
    let size = std::mem::size_of::<libc::proc_bsdinfo>() as libc::c_int;
    // `arg` 1 reports a zombie too; without it an exited, unreaped process reads as none at all.
    // SAFETY: the buffer is `size` bytes long, and the kernel writes at most `size` bytes.
    let written = unsafe {
        libc::proc_pidinfo(pid, libc::PROC_PIDTBSDINFO, 1, info.as_mut_ptr().cast(), size)
    };
    // Anything short is a failure: no such process (ESRCH), or another user's (EPERM, 0 bytes).
    if written != size {
        return None;
    }
    // SAFETY: the kernel filled the whole struct.
    let info = unsafe { info.assume_init() };
    Some(ProcessStat {
        start: format!("macos:{}.{:06}", info.pbi_start_tvsec, info.pbi_start_tvusec),
        pgid: libc::pid_t::try_from(info.pbi_pgid).ok()?,
        zombie: info.pbi_status == libc::SZOMB,
    })
}

/// No way to ask on this system: nothing is recorded, so nothing is ever reclaimed.
#[cfg(not(any(target_os = "linux", target_os = "macos")))]
fn process_stat(_pid: libc::pid_t) -> Option<ProcessStat> {
    None
}

/// `pid (comm) state ppid pgrp …` from `/proc/<pid>/stat`, as (state, pgrp, starttime). The command
/// name may hold spaces, `)` and bytes that are not UTF-8, so the fields are counted after the
/// *last* `)`.
#[cfg(any(target_os = "linux", test))]
fn parse_proc_stat(raw: &[u8]) -> Option<(u8, libc::pid_t, u64)> {
    let close = raw.iter().rposition(|b| *b == b')')?;
    let rest = std::str::from_utf8(&raw[close + 1..]).ok()?;
    let fields: Vec<&str> = rest.split_ascii_whitespace().collect();
    // proc(5) numbers the fields from 1, so the state (3) is index 0 here, pgrp (5) is index 2
    // and starttime (22) is index 19.
    let state = *fields.first()?.as_bytes().first()?;
    Some((state, fields.get(2)?.parse().ok()?, fields.get(19)?.parse().ok()?))
}

/// The process group a pid file may have the launcher signal. Never 0 — `kill(0)` is the
/// launcher's own group — never 1 — `kill(-1)` is every process this user may signal — and nothing
/// past `pid_t`, which would wrap into either.
fn group_id(pid: u32) -> Option<libc::pid_t> {
    libc::pid_t::try_from(pid).ok().filter(|pid| *pid > 1)
}

/// Signal every process in the group `pid` leads (`process_group(0)` gave it the leader's pid).
pub(super) fn signal_group(pid: u32, signal: libc::c_int) {
    if let Some(pgid) = group_id(pid) {
        kill_group(pgid, signal);
    }
}

/// Whether any process in the group is still running. A group of nothing but zombies answers
/// EPERM on macOS, but success on Linux until they are reaped — which init or launchd does at once
/// for an orphan.
pub(super) fn group_alive(pgid: libc::pid_t) -> bool {
    kill_group(pgid, 0)
}

fn kill_group(pgid: libc::pid_t, signal: libc::c_int) -> bool {
    debug_assert!(pgid > 1, "group ids come from group_id");
    // SAFETY: kill(2) takes plain integers; a negative pid addresses the whole group, and signal 0
    // only checks that there is something to deliver to.
    unsafe { libc::kill(-pgid, signal) == 0 }
}

/// What the pid file holds: the instance's group leader and the launcher that spawned it.
#[derive(Debug, PartialEq, Eq, Serialize, Deserialize)]
struct Record {
    leader: Process,
    launcher: Process,
}

/// A pid with the start the kernel reported for it.
#[derive(Debug, PartialEq, Eq, Serialize, Deserialize)]
pub(crate) struct Process {
    pub(crate) pid: u32,
    start: String,
}

impl Process {
    pub(crate) fn current(pid: u32) -> Option<Self> {
        let stat = process_stat(libc::pid_t::try_from(pid).ok()?)?;
        Some(Self { pid, start: stat.start })
    }

    /// Whether this exact process is still running: same pid, same start, not a zombie.
    pub(crate) fn is_running(&self) -> bool {
        libc::pid_t::try_from(self.pid)
            .ok()
            .and_then(process_stat)
            .is_some_and(|stat| !stat.zombie && stat.start == self.start)
    }
}

/// Record the group `pid` leads, and this launcher, in `path`. Written to a temporary name and
/// renamed into place, so a crash leaves the old file or the new one, never half of one.
pub(super) fn record(path: &Path, pid: u32) -> Result<()> {
    let record = Record {
        leader: Process::current(pid).context("the kernel reported no start for the instance")?,
        launcher: Process::current(std::process::id())
            .context("the kernel reported no start for this launcher")?,
    };
    let tmp = path.with_extension("pid.tmp");
    fs::write(&tmp, serde_json::to_vec(&record)?)
        .with_context(|| format!("writing {}", tmp.display()))?;
    fs::rename(&tmp, path).with_context(|| format!("writing {}", path.display()))
}

/// A pid file as found.
#[derive(Debug, PartialEq, Eq)]
enum PidFile {
    Recorded(Record),
    /// A bare pid, as older launchers wrote it: nothing to check it against.
    Legacy(u32),
    Unreadable,
}

impl PidFile {
    fn parse(raw: &str) -> Self {
        if let Ok(record) = serde_json::from_str(raw) {
            return Self::Recorded(record);
        }
        raw.trim().parse().map_or(Self::Unreadable, Self::Legacy)
    }
}

/// The caller holds the deployment lifetime lock. Only reclaim records tied
/// to this exact departed owner, even if the project or its revisions changed.
pub(crate) async fn reclaim_after_crash(dir: &Path, owner: &Process) -> Result<()> {
    anyhow::ensure!(!owner.is_running(), "the previous launcher is still running");
    let entries = match fs::read_dir(dir) {
        Ok(entries) => entries,
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(err) => return Err(err.into()),
    };
    let mut groups = tokio::task::JoinSet::new();
    for entry in entries {
        let entry = entry?;
        let path = entry.path();
        if path.extension().is_none_or(|ext| ext != "pid") || !entry.file_type()?.is_file() {
            continue;
        }
        let Ok(record) = serde_json::from_slice::<Record>(&fs::read(&path)?) else {
            continue;
        };
        if record.launcher != *owner {
            continue;
        }
        // Each group gets its own grace period within the startup deadline.
        groups.spawn(async move {
            let id = path.file_stem().unwrap_or_default().to_string_lossy();
            reclaim_leader(&id, &record.leader).await;
            if group_id(record.leader.pid).is_some_and(|pgid| {
                group_alive(pgid)
                    && process_stat(pgid).is_none_or(|stat| stat.start == record.leader.start)
            }) {
                anyhow::bail!("could not confirm shutdown of {id}");
            }
            fs::remove_file(&path).with_context(|| format!("removing {}", path.display()))
        });
    }
    let mut failures = Vec::new();
    while let Some(result) = groups.join_next().await {
        if let Err(err) = result.context("joining group cleanup").and_then(|result| result) {
            failures.push(format!("{err:#}"));
        }
    }
    anyhow::ensure!(failures.is_empty(), "{}", failures.join(", "));
    Ok(())
}

/// Tear down the process group a previous launcher left running for instance `id`, when the pid
/// file at `path` proves it is that instance's, and clear the file — unless the launcher the file
/// names is still running: that launcher still owns the instance, so both stay.
pub(super) async fn reclaim(id: &str, path: &Path) {
    let Ok(raw) = fs::read_to_string(path) else {
        return;
    };
    match PidFile::parse(&raw) {
        PidFile::Unreadable => {
            warn!(instance = id, path = %path.display(), "ignoring unreadable pid file");
        }
        PidFile::Legacy(pid) => warn!(
            instance = id,
            pid,
            "the pid file is from an older launcher and records no process start, so pid {pid} \
             cannot be verified and is left alone; if it still serves this instance, stop it with \
             `kill -TERM -{pid}`"
        ),
        PidFile::Recorded(record)
            if record.launcher.pid != std::process::id() && record.launcher.is_running() =>
        {
            warn!(
                instance = id,
                launcher = record.launcher.pid,
                "the instance belongs to a launcher that is still running (pid {}); leaving it alone",
                record.launcher.pid
            );
            return;
        }
        PidFile::Recorded(record) => reclaim_leader(id, &record.leader).await,
    }
    let _ = fs::remove_file(path);
}

async fn reclaim_leader(id: &str, leader: &Process) {
    let Some(pgid) = group_id(leader.pid) else {
        warn!(
            instance = id,
            pid = leader.pid,
            "the pid file names no process group a launcher could have spawned; ignoring it"
        );
        return;
    };
    match process_stat(pgid) {
        // The leader exited long ago and its pid now names another process; its group, which
        // could not outlive the pid being reused, is gone too.
        Some(stat) if stat.start != leader.start => {
            debug!(instance = id, pid = pgid, "the recorded pid now names another process");
        }
        Some(stat) if !stat.zombie && stat.pgid == pgid => stop_group(id, pgid).await,
        // The leader is gone, a zombie, or left its group: what is left cannot be proven ours.
        _ if group_alive(pgid) => warn!(
            instance = id,
            pgid,
            "process group {pgid} outlived the leader the pid file recorded and cannot be verified, \
             so it is left alone; if it still serves this instance, stop it with \
             `kill -TERM -{pgid}`"
        ),
        _ => {}
    }
}

/// SIGTERM the group, wait for every member to exit, SIGKILL whatever outlives the grace period.
/// The whole group, not just its leader: a leader such as `sh -c` can exit before the server it
/// started lets go of the port, and the port is checked next.
async fn stop_group(id: &str, pgid: libc::pid_t) {
    warn!(instance = id, pgid, "reclaiming a process group left by a previous launcher");
    kill_group(pgid, libc::SIGTERM);
    if !group_exits_within(pgid, Duration::from_millis(100)).await {
        warn!(instance = id, pgid, "orphan ignored SIGTERM; escalating to SIGKILL");
        kill_group(pgid, libc::SIGKILL);
        // Bounded: on Linux a member nobody reaps stays a zombie that still answers for its
        // group. It holds no port or socket either way.
        group_exits_within(pgid, Duration::from_millis(50)).await;
    }
    info!(instance = id, pgid, "orphaned agent stopped");
}

/// Wait up to the grace period for the group to empty. A group id cannot be handed out again
/// while the group has a member, so polling it keeps asking about the group the record proved.
async fn group_exits_within(pgid: libc::pid_t, poll: Duration) -> bool {
    let deadline = tokio::time::Instant::now() + SIGKILL_GRACE;
    while group_alive(pgid) {
        if tokio::time::Instant::now() >= deadline {
            return false;
        }
        tokio::time::sleep(poll).await;
    }
    true
}

#[cfg(test)]
mod tests {
    use std::os::unix::process::ExitStatusExt;

    use tokio::process::{Child, Command};

    use super::*;

    /// A process in a group of its own, the way `start_instance` spawns an instance.
    fn spawn_group() -> Child {
        Command::new("sleep").arg("60").process_group(0).kill_on_drop(true).spawn().unwrap()
    }

    fn pid(child: &Child) -> u32 {
        child.id().unwrap()
    }

    fn write(path: &Path, record: &Record) {
        fs::write(path, serde_json::to_vec(record).unwrap()).unwrap();
    }

    #[tokio::test]
    async fn crash_cleanup_skips_unrelated_generations_and_unverified_files() {
        let dir = tempfile::tempdir().unwrap();
        let other = dir.path().join("other.pid");
        let legacy = dir.path().join("legacy.pid");
        let mut child = spawn_group();
        record(&other, pid(&child)).unwrap();
        fs::write(&legacy, pid(&child).to_string()).unwrap();
        fs::write(dir.path().join("bad.pid"), [0xff]).unwrap();
        let old = Process { pid: std::process::id(), start: "previous start".into() };
        reclaim_after_crash(dir.path(), &old).await.unwrap();
        assert!(child.try_wait().unwrap().is_none());
        assert!(other.exists() && legacy.exists());
    }

    /// A pid file tears down the group whose leader it recorded, and only that one: a recorded pid
    /// that now names another process — the leader exited, the pid was reused — is never signalled.
    #[tokio::test]
    async fn a_reclaim_signals_only_the_group_whose_leader_it_recorded() {
        let dir = tempfile::tempdir().unwrap();
        let path = |id: &str| dir.path().join(format!("{id}.pid"));
        let mut ours = spawn_group();
        let mut theirs = spawn_group();
        record(&path("ours"), pid(&ours)).unwrap();
        write(
            &path("theirs"),
            &Record {
                leader: Process { pid: pid(&theirs), start: "another process's start".into() },
                launcher: Process::current(std::process::id()).unwrap(),
            },
        );

        // Reaped while it is reclaimed, the way init or launchd reaps an orphan.
        let ours_path = path("ours");
        let (_, ours_exit) = tokio::join!(reclaim("ours", &ours_path), ours.wait());
        reclaim("theirs", &path("theirs")).await;

        assert_eq!(
            ours_exit.unwrap().signal(),
            Some(libc::SIGTERM),
            "the recorded group was torn down"
        );
        assert!(theirs.try_wait().unwrap().is_none(), "a reused pid is left alone");
        assert!(!path("ours").exists());
        assert!(!path("theirs").exists(), "a spent record is cleared");
    }

    /// What a pid file cannot prove is never signalled: a bare pid from an older launcher, an
    /// unreadable file, or an instance whose launcher is still running — which keeps its file.
    #[tokio::test]
    async fn a_pid_file_that_proves_nothing_signals_nothing() {
        let dir = tempfile::tempdir().unwrap();
        let path = |id: &str| dir.path().join(format!("{id}.pid"));
        let mut legacy = spawn_group();
        let mut supervised = spawn_group();
        let live_launcher = spawn_group();
        fs::write(path("legacy"), pid(&legacy).to_string()).unwrap();
        fs::write(path("garbage"), "not a pid").unwrap();
        write(
            &path("supervised"),
            &Record {
                leader: Process::current(pid(&supervised)).unwrap(),
                launcher: Process::current(pid(&live_launcher)).unwrap(),
            },
        );

        for id in ["legacy", "garbage", "supervised"] {
            reclaim(id, &path(id)).await;
        }

        assert!(legacy.try_wait().unwrap().is_none(), "a bare pid proves nothing");
        assert!(!path("legacy").exists());
        assert!(!path("garbage").exists());
        assert!(
            supervised.try_wait().unwrap().is_none(),
            "a running launcher's instance is left alone"
        );
        assert!(path("supervised").exists(), "and so is its record");
    }

    /// The start the kernel reports names one process — the same on every read, different for
    /// another process — and an exited child nobody has reaped shows as a zombie.
    #[tokio::test]
    async fn a_process_start_names_one_process() {
        let me = libc::pid_t::try_from(std::process::id()).unwrap();
        let mine = process_stat(me).unwrap();
        assert_eq!(process_stat(me).unwrap(), mine, "stable across reads");
        assert!(!mine.zombie);

        let mut child = spawn_group();
        let child_pid = libc::pid_t::try_from(pid(&child)).unwrap();
        let theirs = process_stat(child_pid).unwrap();
        assert_ne!(theirs.start, mine.start, "another process, another start");
        assert_eq!(theirs.pgid, child_pid, "process_group(0) makes it its group's leader");

        child.start_kill().unwrap();
        let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
        while !process_stat(child_pid).is_some_and(|stat| stat.zombie) {
            assert!(
                tokio::time::Instant::now() < deadline,
                "the killed child never showed as a zombie"
            );
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        child.wait().await.unwrap();
        assert_eq!(process_stat(libc::pid_t::MAX), None, "no such process");
    }

    /// The command name is the one free-form field — spaces, `)` and bytes that are not UTF-8 are
    /// all allowed in it — so the fields are counted after the last `)`.
    #[test]
    fn a_proc_stat_line_is_read_past_the_command_name() {
        let line =
            b"4242 (a b) \xff) S 1 4242 4242 0 -1 4194560 0 0 0 0 0 0 0 0 20 0 1 0 987654 1 2\n";
        assert_eq!(parse_proc_stat(line), Some((b'S', 4242, 987654)));
        let zombie = b"77 (uv) Z 1 77 77 0 -1 4194560 0 0 0 0 0 0 0 0 20 0 1 0 5 0 0\n";
        assert_eq!(parse_proc_stat(zombie), Some((b'Z', 77, 5)));
        assert_eq!(parse_proc_stat(b"4242 (cut short) S 1 4242"), None);
    }

    #[test]
    fn a_pid_file_never_signals_every_process_or_the_launchers_own_group() {
        assert_eq!(group_id(0), None, "kill(0) is the launcher's own group");
        assert_eq!(group_id(1), None, "kill(-1) is every process this user may signal");
        assert_eq!(group_id(1 << 31), None, "past pid_t the id would wrap");
        assert_eq!(group_id(4242), Some(4242));
    }

    #[test]
    fn a_pid_file_is_a_record_a_bare_pid_or_unreadable() {
        let record = Record {
            leader: Process { pid: 4242, start: "macos:1796900147.014253".into() },
            launcher: Process { pid: 4100, start: "macos:1796900140.220301".into() },
        };
        let json = serde_json::to_string(&record).unwrap();
        assert_eq!(PidFile::parse(&json), PidFile::Recorded(record));
        assert_eq!(PidFile::parse("4242\n"), PidFile::Legacy(4242));
        assert_eq!(PidFile::parse("pid 4242"), PidFile::Unreadable);
        assert_eq!(PidFile::parse(""), PidFile::Unreadable);
    }
}
