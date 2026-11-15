//! Bounded, cancellable child processes. Output goes to files so a full pipe cannot deadlock.
use std::{
    fs::File,
    io::Read,
    process::{Command, Stdio},
    sync::atomic::{AtomicBool, Ordering},
    time::{Duration, Instant},
};

fn active() -> &'static std::sync::Mutex<std::collections::HashSet<u32>> {
    static ACTIVE: std::sync::OnceLock<std::sync::Mutex<std::collections::HashSet<u32>>> =
        std::sync::OnceLock::new();
    ACTIVE.get_or_init(Default::default)
}

fn kill_group(id: u32) {
    #[cfg(unix)]
    unsafe {
        libc::kill(-(id as i32), libc::SIGKILL);
    }
    #[cfg(windows)]
    {
        let _ = Command::new("taskkill").args(["/F", "/T", "/PID", &id.to_string()]).status();
    }
}

pub fn cancel_all() {
    for id in active().lock().expect("child registry").iter() {
        kill_group(*id);
    }
}

struct ChildRegistration(u32);
impl Drop for ChildRegistration {
    fn drop(&mut self) {
        let mut active = active().lock().expect("child registry");
        kill_group(self.0);
        active.remove(&self.0);
    }
}

#[derive(Debug)]
pub struct Output {
    pub code: Option<i32>,
    pub stdout: Vec<u8>,
    pub stderr: Vec<u8>,
}

pub fn run(
    command: &mut Command,
    cancelled: &AtomicBool,
    timeout: Duration,
) -> Result<Output, String> {
    let dir = std::env::temp_dir().join(format!("ragbits-process-{}", uuid::Uuid::new_v4()));
    std::fs::create_dir(&dir).map_err(|e| e.to_string())?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700))
            .map_err(|e| e.to_string())?;
    }
    let result = (|| {
        let out = dir.join("stdout");
        let err = dir.join("stderr");
        command
            .stdin(Stdio::null())
            .stdout(File::create(&out).map_err(|e| e.to_string())?)
            .stderr(File::create(&err).map_err(|e| e.to_string())?);
        #[cfg(unix)]
        {
            use std::os::unix::process::CommandExt;
            command.process_group(0);
            #[cfg(target_os = "linux")]
            unsafe {
                command.pre_exec(|| {
                    if libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGKILL) != 0 {
                        return Err(std::io::Error::last_os_error());
                    }
                    Ok(())
                });
            }
        }
        // Serialize spawning with shutdown, so no command can escape a concurrent cancel_all.
        let mut registry = active().lock().expect("child registry");
        if cancelled.load(Ordering::Relaxed) {
            return Err("Command cancelled".into());
        }
        let mut child = command.spawn().map_err(|e| format!("could not start command: {e}"))?;
        registry.insert(child.id());
        let _registration = ChildRegistration(child.id());
        drop(registry);
        let started = Instant::now();
        let status = loop {
            if cancelled.load(Ordering::Relaxed) || started.elapsed() > timeout {
                terminate(&mut child);
                return Err("Command cancelled or timed out".into());
            }
            // Bound disk usage as well as the returned result.
            if [&out, &err]
                .iter()
                .any(|p| std::fs::metadata(p).is_ok_and(|m| m.len() > 4 * 1024 * 1024))
            {
                terminate(&mut child);
                return Err("Command output exceeded 4 MB".into());
            }
            if let Some(status) = child.try_wait().map_err(|e| e.to_string())? {
                break status;
            }
            std::thread::sleep(Duration::from_millis(40));
        };
        // Do not leave detached descendants after the shell exits.
        #[cfg(unix)]
        unsafe {
            libc::kill(-(child.id() as i32), libc::SIGKILL);
        }
        let read = |path| -> Result<Vec<u8>, String> {
            let mut bytes = Vec::new();
            File::open(path)
                .map_err(|e| e.to_string())?
                .take(65_536)
                .read_to_end(&mut bytes)
                .map_err(|e| e.to_string())?;
            Ok(bytes)
        };
        Ok(Output { code: status.code(), stdout: read(out)?, stderr: read(err)? })
    })();
    let _ = std::fs::remove_dir_all(dir);
    result
}

fn terminate(child: &mut std::process::Child) {
    #[cfg(unix)]
    unsafe {
        libc::kill(-(child.id() as i32), libc::SIGKILL);
    }
    #[cfg(windows)]
    {
        let _ =
            Command::new("taskkill").args(["/F", "/T", "/PID", &child.id().to_string()]).status();
    }
    let _ = child.kill();
    let _ = child.wait();
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    #[test]
    fn command_output_and_exit_status_are_returned() {
        let out = run(
            Command::new("sh").args(["-c", "printf hello; printf problem >&2; exit 7"]),
            &AtomicBool::new(false),
            Duration::from_secs(1),
        )
        .unwrap();
        assert_eq!(out.code, Some(7));
        assert_eq!(out.stdout, b"hello");
        assert_eq!(out.stderr, b"problem");
    }
    #[test]
    fn a_timeout_terminates_the_process_group() {
        let start = Instant::now();
        let result = run(
            Command::new("sh").args(["-c", "sleep 60 & wait"]),
            &AtomicBool::new(false),
            Duration::from_millis(100),
        );
        assert!(result.unwrap_err().contains("timed out"));
        assert!(start.elapsed() < Duration::from_secs(2));
    }
}
