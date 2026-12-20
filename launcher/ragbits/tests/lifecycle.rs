//! Exercise the real CLI against a disposable loopback project with no console credentials.

use std::{
    fs,
    net::TcpListener,
    process::{Command, Stdio},
    thread::sleep,
    time::{Duration, Instant},
};

use serde_json::Value;
use tempfile::TempDir;

struct Project(TempDir);

fn free_ports() -> (u16, u16) {
    let bind = || TcpListener::bind("127.0.0.1:0").unwrap();
    let (a, b) = (bind(), bind());
    (a.local_addr().unwrap().port(), b.local_addr().unwrap().port())
}

impl Project {
    fn new(command: &str) -> Self {
        let project = Self(tempfile::tempdir().unwrap());
        project.configure(command);
        project
    }

    fn append(&self, extra: &str) {
        use std::io::Write;
        let mut config =
            fs::OpenOptions::new().append(true).open(self.0.path().join("ragbits.toml")).unwrap();
        writeln!(config, "{extra}").unwrap();
    }

    fn healthy() -> Self {
        let project = Self::new(HTTP_SERVER);
        fs::create_dir(project.0.path().join("public")).unwrap();
        fs::write(project.0.path().join("public/health"), "ok").unwrap();
        project
    }

    fn configure(&self, command: &str) {
        let (server, project) = free_ports();
        fs::write(
            self.0.path().join("ragbits.toml"),
            format!(
                "[server]\nport={server}\n[project]\nname='probe'\nport={project}\ncommand={command}\n"
            ),
        )
        .unwrap();
    }

    fn cmd(&self, args: &[&str]) -> Command {
        let mut cmd = Command::new(env!("CARGO_BIN_EXE_ragbits"));
        cmd.current_dir(self.0.path())
            .env_clear()
            .env("HOME", self.0.path())
            .env("PATH", std::env::var_os("PATH").unwrap())
            .env("RAGBITS_HOME", self.0.path().join(".ragbits"))
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .args(args);
        cmd
    }

    fn run(&self, args: &[&str]) -> Vec<u8> {
        let result = self.cmd(args).output().unwrap();
        assert!(
            result.status.success(),
            "{args:?} failed: {}",
            String::from_utf8_lossy(&result.stderr)
        );
        result.stdout
    }

    fn status(&self) -> Value {
        serde_json::from_slice(&self.run(&["status", "--json"])).unwrap()
    }

    fn wait_for_file(&self, name: &str) {
        let start = Instant::now();
        while !self.0.path().join(name).exists() {
            assert!(start.elapsed() < Duration::from_secs(12), "missing {name}");
            sleep(Duration::from_millis(50));
        }
    }
}

impl Drop for Project {
    fn drop(&mut self) {
        let _ = self.cmd(&["down"]).output();
    }
}

const HTTP_SERVER: &str =
    r#"["sh","-c","exec python3 -m http.server $PORT --bind 127.0.0.1 --directory public"]"#;

#[test]
fn concurrent_starts_share_one_owner_and_restart_reads_new_ports() {
    let project = Project::healthy();
    let first = project.cmd(&["up", "-d", "--wait"]).spawn().unwrap();
    project.run(&["up", "-d"]);
    let first = first.wait_with_output().unwrap();
    assert!(first.status.success(), "{}", String::from_utf8_lossy(&first.stderr));
    let before = project.status();
    assert_eq!(before["launcher"], "running");
    assert_eq!(before["project"]["state"], "healthy");
    assert_eq!(project.status()["pid"], before["pid"]);
    project.configure(HTTP_SERVER);
    assert_eq!(project.status()["port"], before["port"]);
    project.run(&["restart", "--wait"]);
    assert_ne!(project.status()["pid"], before["pid"]);
    project.run(&["down"]);
    project.run(&["down"]);
    assert_eq!(project.status()["launcher"], "stopped");
    assert!(!project.0.path().join(".ragbits/state/server.pid").exists());
}

#[test]
fn ordinary_failure_keeps_diagnostics_and_strict_failure_stops_its_own_daemon() {
    let project = Project::new(r#"["sh","-c","exit 2"]"#);
    assert!(!project.cmd(&["up", "-d"]).output().unwrap().status.success());
    assert_eq!(project.status()["project"]["state"], "stopped");
    project.run(&["up", "-d"]);
    assert!(!project.cmd(&["up", "-d", "--wait"]).output().unwrap().status.success());
    assert_eq!(project.status()["launcher"], "running");
    project.run(&["down"]);
    assert!(!project.cmd(&["up", "-d", "--wait"]).output().unwrap().status.success());
    assert_eq!(project.status()["launcher"], "stopped");
}

#[test]
fn timeout_cleans_up_and_down_can_interrupt_a_warmup() {
    let project = Project::new(r#"["sh","-c","touch warming; exec sleep 60"]"#);
    let result = project.cmd(&["up", "-d", "--wait", "--timeout", "1"]).output().unwrap();
    assert!(!result.status.success());
    assert_eq!(project.status()["launcher"], "stopped");
    let _ = fs::remove_file(project.0.path().join("warming"));
    let start = project.cmd(&["up", "-d"]).spawn().unwrap();
    project.wait_for_file("warming");
    assert_eq!(project.status()["launcher"], "starting");
    project.run(&["down"]);
    assert!(!start.wait_with_output().unwrap().status.success());
    assert_eq!(project.status()["launcher"], "stopped");
}

#[test]
fn foreground_interrupt_during_warmup_stops_the_child() {
    let project = Project::new(r#"["sh","-c","echo $$ > child; exec sleep 60"]"#);
    let launcher = project.cmd(&["up"]).spawn().unwrap();
    project.wait_for_file("child");
    assert_eq!(unsafe { libc::kill(launcher.id() as i32, libc::SIGINT) }, 0);
    assert!(launcher.wait_with_output().unwrap().status.success());
    let pid: i32 =
        fs::read_to_string(project.0.path().join("child")).unwrap().trim().parse().unwrap();
    assert_eq!(unsafe { libc::kill(pid, 0) }, -1);
}

#[test]
fn shutdown_checks_the_whole_group_after_the_leader_exits() {
    let project = Project::new(
        r#"["sh","-c","(trap '' TERM; touch worker; exec sleep 30) & exec sleep 30"]"#,
    );
    let start = project.cmd(&["up", "-d"]).spawn().unwrap();
    project.wait_for_file("worker");
    let stopping = Instant::now();
    project.run(&["down"]);
    assert!(!start.wait_with_output().unwrap().status.success());
    assert!(
        stopping.elapsed() >= Duration::from_secs(5),
        "worker never received the SIGKILL escalation"
    );
}

#[test]
fn a_console_only_project_does_not_need_a_session_and_is_not_ready() {
    let project = Project::new(r#"["false"]"#);
    project.append("autostart = false");
    project.run(&["up", "-d"]);
    let status = project.status();
    assert_eq!(status["project"]["state"], "stopped");
    assert_eq!(status["launcher"], "running");
    assert!(!project.cmd(&["up", "-d", "--wait"]).output().unwrap().status.success());
    assert_eq!(project.status()["pid"], status["pid"]);
    assert!(!project.cmd(&["start"]).output().unwrap().status.success());
    assert!(!project.cmd(&["stop"]).output().unwrap().status.success());
    fs::write(project.0.path().join("ragbits.toml"), "invalid \n").unwrap();
    assert_eq!(project.status()["pid"], status["pid"]);
    assert!(!project.cmd(&["status", "--remote", "missing"]).output().unwrap().status.success());
    project.run(&["down"]);
}

#[test]
fn down_does_not_wait_forever_for_an_incomplete_request() {
    use std::io::{Read, Write};
    let project = Project::healthy();
    project.run(&["up", "-d", "--wait"]);
    let port = project.status()["port"].as_u64().unwrap() as u16;
    let mut conn = std::net::TcpStream::connect(("127.0.0.1", port)).unwrap();
    conn.set_read_timeout(Some(Duration::from_secs(3))).unwrap();
    conn.write_all(b"POST /api/login HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nContent-Length: 100\r\nExpect: 100-continue\r\n\r\n").unwrap();
    let mut response = [0; 12];
    conn.read_exact(&mut response).unwrap();
    assert_eq!(&response, b"HTTP/1.1 100");
    let mut down = project.cmd(&["down"]).spawn().unwrap();
    let start = Instant::now();
    while down.try_wait().unwrap().is_none() && start.elapsed() < Duration::from_secs(8) {
        sleep(Duration::from_millis(50));
    }
    let stopped = down.try_wait().unwrap();
    drop(conn);
    let _ = down.wait();
    assert!(stopped.is_some_and(|s| s.success()), "HTTP drain blocked shutdown");
}

#[test]
fn restart_checks_a_changed_port_before_stopping_the_working_launcher() {
    let project = Project::healthy();
    project.run(&["up", "-d", "--wait"]);
    let before = project.status();
    let occupied = TcpListener::bind("127.0.0.1:0").unwrap();
    let path = project.0.path().join("ragbits.toml");
    let original = fs::read_to_string(&path).unwrap();
    fs::write(
        &path,
        original.replacen(
            &format!("port={}", before["port"]),
            &format!("port={}", occupied.local_addr().unwrap().port()),
            1,
        ),
    )
    .unwrap();
    let result = project.cmd(&["restart", "--wait"]).output().unwrap();
    fs::write(&path, original).unwrap();
    assert!(!result.status.success());
    assert_eq!(project.status()["pid"], before["pid"]);
}

#[test]
fn down_after_a_crash_reclaims_the_recorded_project_even_after_a_config_edit() {
    let project = Project::new(r#"["sh","-c","trap '' TERM; echo $$ > child; exec sleep 45"]"#);
    let start = project.cmd(&["up", "-d"]).spawn().unwrap();
    project.wait_for_file("child");
    project.wait_for_file(".ragbits/state/agents/probe.pid");
    let pid = project.status()["pid"].as_i64().unwrap() as i32;
    let child: i32 =
        fs::read_to_string(project.0.path().join("child")).unwrap().trim().parse().unwrap();
    assert_eq!(unsafe { libc::kill(pid, libc::SIGKILL) }, 0);
    assert!(!start.wait_with_output().unwrap().status.success());
    fs::write(project.0.path().join("ragbits.toml"), "invalid \n").unwrap();
    let result = project.cmd(&["down"]).output().unwrap();
    let alive = unsafe { libc::kill(child, 0) } == 0;
    if alive {
        unsafe {
            libc::kill(child, libc::SIGKILL);
        }
    }
    assert!(result.status.success(), "{}", String::from_utf8_lossy(&result.stderr));
    assert!(!alive, "the crashed launcher's project survived down");
    assert!(!project.0.path().join(".ragbits/state/server.json").exists());
    assert!(!project.0.path().join(".ragbits/state/agents/probe.pid").exists());
}

#[test]
fn a_health_check_cannot_forget_a_worker_when_its_wrapper_has_exited() {
    let project = Project::new(r#"["sh","-c","sleep 45 & echo $! > worker; exit 1"]"#);
    let result = project.cmd(&["up", "-d", "--wait", "--timeout", "4"]).output().unwrap();
    assert!(!result.status.success());
    let worker: i32 =
        fs::read_to_string(project.0.path().join("worker")).unwrap().trim().parse().unwrap();
    let alive = unsafe { libc::kill(worker, 0) } == 0;
    if alive {
        unsafe {
            libc::kill(worker, libc::SIGKILL);
        }
    }
    assert!(!alive, "orphan worker survived failed startup");
}

#[test]
fn wait_requires_every_local_revision_even_when_one_is_serving() {
    let project = Project::healthy();
    // Automatic allocation tries adjacent ports, which parallel tests may be about to bind.
    let (stable, canary) = free_ports();
    project.append(&format!(
        "[[project.revisions]]\nid='stable'\nports=[{stable}]\n\
         [[project.revisions]]\nid='canary'\nports=[{canary}]\ncommand=['false']"
    ));
    let result = project.cmd(&["up", "-d", "--wait", "--timeout", "5"]).output().unwrap();
    assert!(!result.status.success(), "a dead canary was reported as ready");
    assert_eq!(project.status()["launcher"], "stopped");
    assert!(!project.cmd(&["up", "-d"]).output().unwrap().status.success());
    assert_eq!(project.status()["project"]["state"], "degraded");
    assert!(!project
        .cmd(&["up", "-d", "--wait", "--timeout", "5"])
        .output()
        .unwrap()
        .status
        .success());
    assert_eq!(project.status()["launcher"], "running");
}
