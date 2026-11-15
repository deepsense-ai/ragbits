//! Execution happens here, on the desktop, after the person approves the displayed request.
use base64::Engine;
use serde_json::{json, Value};
use std::{process::Command, sync::atomic::AtomicBool, time::Duration};

pub fn execute(request: &Value, cancelled: &AtomicBool) -> Result<Value, String> {
    let args = &request["arguments"];
    match request["name"].as_str() {
        Some("run_command") => {
            let text = args["command"]
                .as_str()
                .filter(|s| !s.trim().is_empty())
                .ok_or("No command supplied")?;
            #[cfg(windows)]
            let mut cmd = {
                let mut c = Command::new("cmd");
                c.args(["/C", text]);
                c
            };
            #[cfg(not(windows))]
            let mut cmd = {
                let mut c = Command::new("sh");
                c.args(["-lc", text]);
                c
            };
            if let Some(cwd) = args["cwd"].as_str() {
                cmd.current_dir(cwd);
            }
            let out = crate::process::run(&mut cmd, cancelled, Duration::from_secs(60))?;
            Ok(
                json!({"exit_code":out.code,"stdout":String::from_utf8_lossy(&out.stdout),"stderr":String::from_utf8_lossy(&out.stderr), "output_limit_bytes":65536}),
            )
        }
        Some("screenshot") => screenshot(cancelled),
        _ => Err("Unknown desktop tool".into()),
    }
}

fn screenshot(cancelled: &AtomicBool) -> Result<Value, String> {
    let dir = std::env::temp_dir().join(format!("ragbits-screen-{}", uuid::Uuid::new_v4()));
    std::fs::create_dir(&dir).map_err(|e| e.to_string())?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700))
            .map_err(|e| e.to_string())?;
    }
    let path = dir.join("screen.png");
    let result = (|| {
        #[cfg(target_os = "linux")]
        let mut cmd = if std::env::var_os("WAYLAND_DISPLAY").is_some() {
            let mut c = Command::new("grim");
            c.arg(&path);
            c
        } else {
            let mut c = Command::new("scrot");
            c.arg(&path);
            c
        };
        #[cfg(target_os = "macos")]
        let mut cmd = {
            let mut c = Command::new("screencapture");
            c.arg("-x").arg(&path);
            c
        };
        #[cfg(windows)]
        let mut cmd = {
            let mut c = Command::new("powershell");
            c.env("RAGBITS_CAPTURE_PATH", &path).args(["-NoProfile", "-Command", "Add-Type -AssemblyName System.Windows.Forms; Add-Type -AssemblyName System.Drawing; $r=[System.Windows.Forms.SystemInformation]::VirtualScreen; $b=New-Object System.Drawing.Bitmap($r.Width,$r.Height); $g=[System.Drawing.Graphics]::FromImage($b); $g.CopyFromScreen($r.Left,$r.Top,0,0,$b.Size); $b.Save($env:RAGBITS_CAPTURE_PATH); $g.Dispose(); $b.Dispose()"]);
            c
        };
        let output = crate::process::run(&mut cmd, cancelled, Duration::from_secs(15))?;
        if output.code != Some(0) {
            return Err("Screenshot failed. On Linux install grim (Wayland) or scrot (X11).".into());
        }
        let bytes = std::fs::read(&path).map_err(|e| e.to_string())?;
        let image = image::load_from_memory(&bytes).map_err(|e| e.to_string())?;
        let image = if image.width() > 1920 || image.height() > 1080 {
            image.thumbnail(1920, 1080)
        } else {
            image
        };
        let mut png = std::io::Cursor::new(Vec::new());
        image.write_to(&mut png, image::ImageFormat::Png).map_err(|e| e.to_string())?;
        Ok(
            json!({"media_type":"image/png", "image_base64":base64::engine::general_purpose::STANDARD.encode(png.into_inner())}),
        )
    })();
    let _ = std::fs::remove_dir_all(dir);
    result
}
