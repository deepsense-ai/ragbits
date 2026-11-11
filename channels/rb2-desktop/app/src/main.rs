//! `ragbits-desktop` — the desktop channel's app (ADR 0263, ADR 0273). It starts hidden; a global
//! hotkey shows the person's pet (or a symbol) in the bottom-right corner of the screen — hold it to
//! talk where the server offers voice, tap it to type — and the project's agent answers over
//! `POST /api/desktop/agui`. What the reply cannot say in text opens the sidebar on the
//! conversation. The first start opens the setup screen: the server, signing in, the hotkey, the pet.

#![cfg_attr(windows, windows_subsystem = "windows")]

mod app;
#[cfg(feature = "voice")]
mod audio;
mod auth;
mod config;
mod figure;
mod hotkey;
mod server;
mod sidebar;

use eframe::egui;

fn main() {
    let settings = match config::Settings::load(std::env::args().skip(1)) {
        Ok(config::Loaded::Run(settings)) => settings,
        Ok(config::Loaded::Help) => {
            print!("{}", config::USAGE);
            if let Some(dir) = config::config_dir() {
                println!("\nSettings file: {}", dir.join("config.toml").display());
            }
            return;
        }
        Err(e) => {
            eprintln!("ragbits-desktop: {e}");
            std::process::exit(2);
        }
    };
    // A token in the settings wins; else what signing in left for this server; else nothing.
    let credential = match (&settings.token, auth::load(&settings.server)) {
        (Some(token), _) => server::Credential::Token(token.clone()),
        (None, Some(saved)) => server::Credential::OAuth(std::sync::Mutex::new(saved)),
        (None, None) => server::Credential::None,
    };
    let server = match server::Server::new(&settings.server, credential) {
        Ok(server) => server,
        Err(e) => {
            eprintln!("ragbits-desktop: {e}");
            std::process::exit(1);
        }
    };
    if let Some(path) = &settings.path {
        eprintln!(
            "ragbits-desktop: settings from {} (if present), talking to {}",
            path.display(),
            server.base()
        );
    }

    x11_only();
    sidebar::init_platform();
    let options = eframe::NativeOptions {
        // Hidden until the hotkey (or the setup screen) calls it up: tiny, off-screen, see `app`.
        viewport: egui::ViewportBuilder::default()
            .with_title("ragbits desktop")
            .with_app_id("ragbits-desktop")
            .with_inner_size(app::HIDDEN_SIZE)
            .with_position(egui::Pos2::new(-10_000.0, -10_000.0))
            .with_decorations(false)
            .with_transparent(true)
            .with_resizable(true)
            .with_taskbar(false)
            .with_mouse_passthrough(true)
            .with_window_level(egui::WindowLevel::AlwaysOnTop),
        event_loop_builder: Some(Box::new(|builder| {
            #[cfg(target_os = "linux")]
            {
                use winit::platform::x11::EventLoopBuilderExtX11;
                builder.with_x11();
            }
            #[cfg(not(target_os = "linux"))]
            let _ = builder;
        })),
        ..Default::default()
    };
    let result = eframe::run_native(
        "ragbits-desktop",
        options,
        Box::new(move |cc| Ok(Box::new(app::DesktopApp::new(cc, settings, server)))),
    );
    if let Err(e) = result {
        eprintln!("ragbits-desktop: {e}");
        std::process::exit(1);
    }
}

/// On Linux the app is an X11 client — under Wayland, through XWayland. A Wayland client may not
/// place its own window (the pad would open wherever the compositor puts it, usually the middle of
/// the screen) nor grab a key for the whole desktop, and the sidebar's webview is an X11 child
/// window. GTK is told the same before it starts.
fn x11_only() {
    #[cfg(target_os = "linux")]
    {
        if std::env::var_os("DISPLAY").is_none() {
            eprintln!(
                "ragbits-desktop: no X11 display (DISPLAY is unset) — the app needs X11 or XWayland"
            );
            std::process::exit(1);
        }
        std::env::set_var("GDK_BACKEND", "x11");
    }
}
