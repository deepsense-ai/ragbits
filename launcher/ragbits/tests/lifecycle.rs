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

/// A server that answers `/health` as ragbits does: with the instance the launcher named.
const ATTRIBUTED_SERVER: &str = r#"["python3","server.py"]"#;
const ATTRIBUTED_SOURCE: &str = r#"
import json, os, time
from http.server import BaseHTTPRequestHandler, HTTPServer
class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"status": "ok", "instance": os.environ.get("RAGBITS_INSTANCE_ID")}).encode())
    def log_message(self, *args): pass
time.sleep(float(os.environ.get("WARMUP", "0")))
HTTPServer(("127.0.0.1", int(os.environ["PORT"])), Health).serve_forever()
"#;

impl Project {
    /// A project configured on `port`, named `name`.
    fn attributed(name: &str, port: u16) -> Self {
        let project = Self::new(ATTRIBUTED_SERVER);
        fs::write(project.0.path().join("server.py"), ATTRIBUTED_SOURCE).unwrap();
        project.rewrite(|config| {
            let rest = config.split_once("[project]").unwrap().0.to_owned();
            format!("{rest}[project]\nname='{name}'\nport={port}\ncommand={ATTRIBUTED_SERVER}\n")
        });
        project
    }

    fn rewrite(&self, edit: impl FnOnce(String) -> String) {
        let path = self.0.path().join("ragbits.toml");
        let config = fs::read_to_string(&path).unwrap();
        fs::write(path, edit(config)).unwrap();
    }
}

fn get(port: u64) -> String {
    use std::io::{Read, Write};
    let mut conn = std::net::TcpStream::connect(("127.0.0.1", port as u16)).unwrap();
    conn.write_all(b"GET /health HTTP/1.0\r\n\r\n").unwrap();
    let mut answer = String::new();
    conn.read_to_string(&mut answer).unwrap();
    answer
}

/// Every new project is configured on the same port. Two of the same name, started together, both
/// found it free, and one launcher then reported the other's server as its own healthy one.
#[test]
fn two_projects_on_one_port_started_together_each_get_their_own_server() {
    let port = free_ports().0;
    let projects = [Project::attributed("twin", port), Project::attributed("twin", port)];
    let starts: Vec<_> = projects
        .iter()
        .map(|project| project.cmd(&["up", "-d", "--wait"]).env("WARMUP", "1").spawn().unwrap())
        .collect();
    let mut warned = 0;
    for start in starts {
        let result = start.wait_with_output().unwrap();
        assert!(result.status.success(), "{}", String::from_utf8_lossy(&result.stderr));
        warned += usize::from(
            String::from_utf8_lossy(&result.stdout).contains(&format!("port {port} is taken")),
        );
    }
    assert_eq!(warned, 1, "one of the two moved, and said so");
    let ports: Vec<u64> = projects
        .iter()
        .map(|project| {
            let status = project.status();
            assert_eq!(status["project"]["state"], "healthy");
            status["project"]["port"].as_u64().unwrap()
        })
        .collect();
    assert!(ports.contains(&u64::from(port)));
    assert_ne!(ports[0], ports[1], "status names the port each project really listens on");
    for port in ports {
        assert!(get(port).contains("twin"));
    }
    // The configuration is the developer's: the port it names is tried again on the next start.
    for project in &projects {
        let config = fs::read_to_string(project.0.path().join("ragbits.toml")).unwrap();
        assert!(config.contains(&format!("port={port}")));
    }
}

#[test]
fn a_port_chosen_for_this_run_is_not_replaced_and_the_refusal_names_it() {
    let holder = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = holder.local_addr().unwrap().port();
    let project = Project::attributed("probe", free_ports().0);
    let result = project
        .cmd(&["up", "-d", "--wait"])
        .env("RAGBITS_PROJECT_PORT", port.to_string())
        .output()
        .unwrap();
    assert!(!result.status.success());
    let stderr = String::from_utf8_lossy(&result.stderr).into_owned();
    assert!(stderr.contains(&format!("port {port} of probe is taken")), "{stderr}");
}

/// The answer on the port is another project's: ours never binds, and must never read as healthy.
#[test]
fn another_projects_answer_never_makes_this_one_healthy() {
    // The command starts the other server itself, so it appears after the launcher's port check.
    let project = Project::attributed("probe", free_ports().0);
    project.rewrite(|config| {
        config.replace(
            ATTRIBUTED_SERVER,
            r#"["sh","-c","RAGBITS_INSTANCE_ID=other exec python3 server.py"]"#,
        )
    });
    let result = project.cmd(&["up", "-d", "--wait", "--timeout", "4"]).output().unwrap();
    assert!(!result.status.success(), "another project's server was accepted as this one");
}

/// An `rb2` of another release is named with the command that updates it: beside the failure when
/// the project does not come up, and as a warning, never a refusal, when it does.
#[test]
fn an_rb2_of_another_release_is_reported_with_the_command_that_updates_it() {
    let project = Project::attributed("probe", free_ports().0);
    let root = project.0.path();
    // Stands in for the real one, which would install packages.
    fs::create_dir(root.join("bin")).unwrap();
    fs::write(root.join("bin/uv"), "#!/bin/sh\nexec python3 server.py\n").unwrap();
    fs::set_permissions(root.join("bin/uv"), std::os::unix::fs::PermissionsExt::from_mode(0o755))
        .unwrap();
    project.rewrite(|config| config.replace(ATTRIBUTED_SERVER, r#"["uv","run","server.py"]"#));
    fs::write(root.join("pyproject.toml"), "[project]\nname='p'\ndependencies=['rb2']\n").unwrap();
    fs::create_dir_all(root.join(".venv/lib/python3.12/site-packages/rb2-1.0.0.dist-info"))
        .unwrap();
    let path = format!("{}:{}", root.join("bin").display(), std::env::var("PATH").unwrap());
    let up = || project.cmd(&["up", "-d", "--wait"]).env("PATH", &path).output().unwrap();

    let result = up();
    assert!(result.status.success(), "{}", String::from_utf8_lossy(&result.stderr));
    let stdout = String::from_utf8_lossy(&result.stdout).into_owned();
    assert!(stdout.contains("rb2 1.0.0"), "{stdout}");
    assert!(stdout.contains("uv add rb2=="), "{stdout}");
    project.run(&["down"]);

    fs::write(root.join("server.py"), "raise AttributeError('add_agent')\n").unwrap();
    let result = up();
    assert!(!result.status.success());
    let stderr = String::from_utf8_lossy(&result.stderr).into_owned();
    assert!(stderr.contains("exited before becoming healthy"), "{stderr}");
    assert!(stderr.contains("rb2 1.0.0") && stderr.contains("uv add rb2=="), "{stderr}");
}

/// Run with a terminal for stdout, and return what it showed.
fn on_a_terminal(mut cmd: Command) -> String {
    use std::io::Read;
    use std::os::fd::{FromRawFd, OwnedFd};
    let (mut master, mut slave) = (0, 0);
    let null = std::ptr::null_mut();
    assert_eq!(
        unsafe { libc::openpty(&mut master, &mut slave, null, null.cast(), null.cast()) },
        0
    );
    // Or the daemon inherits both, and the terminal never closes.
    for fd in [master, slave] {
        assert_eq!(unsafe { libc::fcntl(fd, libc::F_SETFD, libc::FD_CLOEXEC) }, 0);
    }
    let (master, slave) = unsafe { (fs::File::from_raw_fd(master), OwnedFd::from_raw_fd(slave)) };
    // Read while it runs: closing the last slave can discard what nobody has read yet.
    let reader = std::thread::spawn(move || {
        let (mut master, mut shown, mut chunk) = (master, Vec::new(), [0; 4096]);
        while let Ok(read @ 1..) = master.read(&mut chunk) {
            shown.extend_from_slice(&chunk[..read]);
        }
        String::from_utf8_lossy(&shown).into_owned()
    });
    assert!(cmd.stdout(slave).status().unwrap().success());
    drop(cmd);
    reader.join().unwrap()
}

/// The link that creates the application owner is a credential: a terminal shows it beside the
/// other addresses, and output that goes anywhere else only says where it is.
#[test]
fn a_detached_start_shows_the_owner_link_on_a_terminal_only() {
    let project = Project::healthy();
    let shown = on_a_terminal(project.cmd(&["up", "-d", "--wait"]));
    let link = shown.lines().find_map(|line| line.trim().strip_prefix("owner")).expect("a link");
    assert!(link.contains("/ragbits/setup?token="), "{shown}");
    for label in ["chat ", "console ", "log "] {
        assert!(shown.lines().any(|line| line.trim().starts_with(label)), "no {label}in {shown}");
    }
    let token = link.trim().split_once("token=").unwrap().1;

    let piped = String::from_utf8(project.run(&["up", "-d"])).unwrap();
    assert!(!piped.contains(token), "{piped}");
    let log = project.0.path().join(".ragbits/state/server.log");
    let pointer = piped.lines().find(|line| line.contains("one-time link in")).expect("a pointer");
    assert!(pointer.ends_with(".ragbits/state/server.log"), "{piped}");
    assert!(fs::read_to_string(log).unwrap().contains(token), "the log it names has the link");
    assert!(!project.status().to_string().contains(token), "status is no place for it");
}

#[test]
fn a_foreground_start_shows_the_owner_link_in_its_summary_and_not_in_its_log_lines() {
    let project = Project::healthy();
    let (out, err) = (project.0.path().join("out"), project.0.path().join("err"));
    let mut launcher = project
        .cmd(&["up"])
        .stdout(fs::File::create(&out).unwrap())
        .stderr(fs::File::create(&err).unwrap())
        .spawn()
        .unwrap();
    let started = Instant::now();
    let summary = loop {
        let text = fs::read_to_string(&out).unwrap();
        if text.contains("for 30 minutes") || started.elapsed() > Duration::from_secs(12) {
            break text;
        }
        sleep(Duration::from_millis(50));
    };
    unsafe { libc::kill(launcher.id() as i32, libc::SIGINT) };
    assert!(launcher.wait().unwrap().success());
    let at = |label: &str| summary.find(label).unwrap_or_else(|| panic!("no {label} in {summary}"));
    assert!(at("  chat ") < at("  owner "), "{summary}");
    assert!(summary.contains("/ragbits/setup?token="), "{summary}");
    assert!(!fs::read_to_string(&err).unwrap().contains("token="));
}
