//! Holding a TCP port for an instance from before it is spawned.
//!
//! Binding a port and letting go of it proves only that nothing listened at that moment, and the
//! instance binds it seconds later. Two launchers started together both passed that check for the
//! same port, one instance could not bind, and its launcher read the other's `/health` as its own.
//! So a launcher also locks a file named after the port in a directory every launcher of this user
//! shares, and keeps the lock for as long as it runs. The kernel drops it with the process.

use std::fs::{DirBuilder, File, OpenOptions, TryLockError};
use std::io::ErrorKind;
use std::net::TcpListener;
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

use anyhow::{Context, Result};
use tracing::debug;

/// How many ports after a taken one are tried before giving up.
const SEARCH: u16 = 200;

/// A port no other launcher of this user hands to an instance while this value lives.
pub(super) struct PortClaim {
    pub(super) port: u16,
    /// `None` where the shared directory cannot be used; the bind check is then the only one.
    _lock: Option<File>,
}

impl PortClaim {
    /// Claim `port`, or `None` when another launcher holds it or something listens on it.
    pub(super) fn take(port: u16) -> Result<Option<Self>> {
        Self::take_in(&shared_dir(), port)
    }

    /// The first port after `port` that can be claimed and that `reserved` does not name.
    pub(super) fn take_after(port: u16, reserved: &[u16]) -> Result<Option<Self>> {
        for candidate in (port..=u16::MAX).skip(1).take(SEARCH.into()) {
            if !reserved.contains(&candidate) {
                if let Some(claim) = Self::take(candidate)? {
                    return Ok(Some(claim));
                }
            }
        }
        Ok(None)
    }

    fn take_in(dir: &Path, port: u16) -> Result<Option<Self>> {
        let lock = match lock_file(dir, port) {
            Ok(file) => match file.try_lock() {
                Ok(()) => Some(file),
                Err(TryLockError::WouldBlock) => return Ok(None),
                Err(TryLockError::Error(err)) => {
                    debug!(port, "cannot lock the port: {err}");
                    None
                }
            },
            Err(err) => {
                debug!(port, "cannot open the port's lock file: {err}");
                None
            }
        };
        Ok(is_free(port)?.then_some(Self { port, _lock: lock }))
    }
}

/// Whether nothing listens on this loopback port right now.
pub(super) fn is_free(port: u16) -> Result<bool> {
    match TcpListener::bind(("127.0.0.1", port)) {
        Ok(_) => Ok(true),
        Err(err) if err.kind() == ErrorKind::AddrInUse => Ok(false),
        Err(err) => Err(err).with_context(|| format!("binding port {port}")),
    }
}

/// Not `$TMPDIR`: that differs between shells of one user, and then their launchers would not see
/// each other's locks. A file cleaned out of here costs nothing once the instance is listening.
fn shared_dir() -> PathBuf {
    // SAFETY: geteuid has no preconditions and cannot fail.
    PathBuf::from(format!("/tmp/ragbits-ports-{}", unsafe { libc::geteuid() }))
}

fn lock_file(dir: &Path, port: u16) -> std::io::Result<File> {
    match DirBuilder::new().mode(0o700).create(dir) {
        Err(err) if err.kind() != ErrorKind::AlreadyExists => return Err(err),
        _ => {}
    }
    // `/tmp` is shared: another user could have put a directory or a link of theirs here first.
    let meta = std::fs::symlink_metadata(dir)?;
    // SAFETY: as above.
    if !meta.is_dir() || meta.uid() != unsafe { libc::geteuid() } {
        return Err(std::io::Error::other(format!("{} is not this user's", dir.display())));
    }
    OpenOptions::new().create(true).append(true).mode(0o600).open(dir.join(format!("{port}.lock")))
}

/// Whether the port becomes free within two seconds. A process that a parallel test is just spawning
/// holds copies of this one's open files until it has started its program.
#[cfg(test)]
pub(super) fn is_released(port: u16) -> bool {
    tests::soon(|| is_free(port).unwrap().then_some(())).is_some()
}

#[cfg(test)]
mod tests {
    use super::*;

    pub(super) fn soon<T>(attempt: impl Fn() -> Option<T>) -> Option<T> {
        (0..40).find_map(|_| {
            attempt().or_else(|| {
                std::thread::sleep(std::time::Duration::from_millis(50));
                None
            })
        })
    }

    fn unused_port() -> u16 {
        TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap().port()
    }

    /// The race itself: neither instance listens yet, so only the lock tells the two apart.
    #[test]
    fn a_claimed_port_is_taken_before_anything_listens_on_it() {
        let dir = tempfile::tempdir().unwrap();
        let port = unused_port();
        let take = || PortClaim::take_in(dir.path(), port).unwrap();
        let first = soon(take).expect("free");
        assert!(take().is_none());
        drop(first);
        assert!(soon(take).is_some());
    }

    #[test]
    fn without_a_usable_shared_directory_the_bind_check_still_decides() {
        let dir = tempfile::tempdir().unwrap();
        let not_a_dir = dir.path().join("file");
        std::fs::write(&not_a_dir, "").unwrap();
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        assert!(PortClaim::take_in(&not_a_dir, port).unwrap().is_none());
        drop(listener);
        assert!(soon(|| PortClaim::take_in(&not_a_dir, port).unwrap()).is_some());
    }

    #[test]
    fn the_next_port_skips_the_ones_the_project_already_reserves() {
        let port = unused_port();
        let claim = PortClaim::take_after(port, &[port + 1, port + 2]).unwrap().expect("one free");
        assert!(claim.port > port + 2, "{} after {port}", claim.port);
        assert!(PortClaim::take_after(u16::MAX, &[]).unwrap().is_none());
    }
}
