//! Placement for Sway/XWayland. Sway centers newly mapped utility windows and ignores their
//! X11 move requests, so use its local IPC to place only this process's own window.
use eframe::egui::{Pos2, Vec2};
#[cfg(target_os = "linux")]
use std::sync::mpsc;
use std::sync::mpsc::Sender;

pub struct Compositor {
    sender: Option<Sender<(Pos2, Vec2)>>,
}

impl Compositor {
    pub fn new() -> Self {
        #[cfg(target_os = "linux")]
        if let Some(socket) = std::env::var_os("SWAYSOCK") {
            let (sender, receiver) = mpsc::channel();
            std::thread::spawn(move || {
                while let Ok(mut placement) = receiver.recv() {
                    // A resize can produce several frames; apply only the newest geometry.
                    while let Ok(newer) = receiver.try_recv() {
                        placement = newer;
                    }
                    // The first configure can precede XWayland mapping this window.
                    // Retry until mapping or app exit; dropping the sender cancels this wait.
                    loop {
                        match place_sway(&socket, placement) {
                            Ok(true) => break,
                            Ok(false) => {
                                match receiver.recv_timeout(std::time::Duration::from_millis(100)) {
                                    Ok(newer) => placement = newer,
                                    Err(mpsc::RecvTimeoutError::Timeout) => {}
                                    Err(mpsc::RecvTimeoutError::Disconnected) => return,
                                }
                            }
                            Err(error) => {
                                eprintln!(
                                    "ragbits-desktop: could not place its Sway window: {error}"
                                );
                                break;
                            }
                        }
                        while let Ok(newer) = receiver.try_recv() {
                            placement = newer;
                        }
                    }
                }
            });
            return Self { sender: Some(sender) };
        }
        Self { sender: None }
    }

    pub fn place(&self, position: Pos2, size: Vec2) {
        if let Some(sender) = &self.sender {
            let _ = sender.send((position, size));
        }
    }
}

#[cfg(target_os = "linux")]
fn place_sway(socket: &std::ffi::OsStr, (position, size): (Pos2, Vec2)) -> Result<bool, String> {
    // Sway can acknowledge a command before its window transaction commits.
    // Inspect the tree, rather than treating that acknowledgement as placement.
    let tree = sway_request(socket, 4, "")?; // GET_TREE
    let Some(window) = own_window(&tree) else { return Ok(false) };
    let x = position.x.round() as i32;
    let y = position.y.round() as i32;
    let width = size.x.round() as i32;
    let height = size.y.round() as i32;
    // Commit a resize before issuing the move: combining both in one command
    // lets XWayland's delayed resize configure undo the following position.
    let action = if window["border"] != "none" {
        "border none".to_string()
    } else if window["sticky"] != true {
        "sticky enable".to_string()
    } else if window["rect"]["width"] != width || window["rect"]["height"] != height {
        format!("resize set width {width} px height {height} px")
    } else if window["rect"]["x"] != x || window["rect"]["y"] != y {
        format!("move absolute position {x} px {y} px")
    } else {
        return Ok(true);
    };
    // X11 derives WM_CLASS from argv[0], so platform-suffixed downloads have
    // another class. Scope the change to this process, which owns one window.
    let command = format!("[pid={}] {action}", std::process::id());
    let replies = sway_request(socket, 0, &command)?; // RUN_COMMAND
    let replies = replies.as_array().ok_or("Invalid command response")?;
    if replies.iter().all(|reply| reply["success"] == true)
        || replies.iter().any(|reply| {
            reply["error"].as_str().is_some_and(|error| error.contains("No matching node"))
        })
    {
        // The next pass confirms the compositor actually applied the move.
        Ok(false)
    } else {
        Err("Sway refused the window placement request".into())
    }
}

#[cfg(target_os = "linux")]
fn own_window(tree: &serde_json::Value) -> Option<&serde_json::Value> {
    if tree["pid"] == std::process::id() && !tree["window"].is_null() {
        return Some(tree);
    }
    ["nodes", "floating_nodes"]
        .into_iter()
        .find_map(|key| tree[key].as_array()?.iter().find_map(own_window))
}

#[cfg(target_os = "linux")]
fn sway_request(
    socket: &std::ffi::OsStr,
    kind: u32,
    payload: &str,
) -> Result<serde_json::Value, String> {
    use std::io::{Read, Write};
    use std::os::unix::net::UnixStream;
    use std::time::Duration;
    let mut stream = UnixStream::connect(socket).map_err(|e| e.to_string())?;
    stream.set_read_timeout(Some(Duration::from_millis(250))).map_err(|e| e.to_string())?;
    stream.set_write_timeout(Some(Duration::from_millis(250))).map_err(|e| e.to_string())?;
    let mut message = b"i3-ipc".to_vec();
    message.extend_from_slice(&(payload.len() as u32).to_le_bytes());
    message.extend_from_slice(&kind.to_le_bytes());
    message.extend_from_slice(payload.as_bytes());
    stream.write_all(&message).map_err(|e| e.to_string())?;
    let mut header = [0; 14];
    stream.read_exact(&mut header).map_err(|e| e.to_string())?;
    let length = u32::from_le_bytes(header[6..10].try_into().expect("length")) as usize;
    let limit = if kind == 4 { 4 * 1024 * 1024 } else { 65_536 };
    if &header[..6] != b"i3-ipc" || length > limit {
        return Err("Invalid IPC response".into());
    }
    let mut response = vec![0; length];
    stream.read_exact(&mut response).map_err(|e| e.to_string())?;
    serde_json::from_slice(&response).map_err(|e| e.to_string())
}
