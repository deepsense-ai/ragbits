//! `ragbits-desktop` — the desktop channel's app (ADR 0263). A global hotkey shows the person's pet
//! (or a symbol) in the bottom-right corner of the screen; type to it, or hold the microphone to talk where the server
//! offers voice, and it answers through the project's agent over `POST /api/desktop/agui`.

#![cfg_attr(windows, windows_subsystem = "windows")]

mod app;
#[cfg(feature = "voice")]
mod audio;
mod config;
mod figure;
mod hotkey;
mod server;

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
    let server = match server::Server::new(&settings.server, settings.token.clone()) {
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

    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_title("ragbits desktop")
            .with_app_id("ragbits-desktop")
            .with_inner_size(app::WINDOW_SIZE)
            .with_decorations(false)
            .with_transparent(true)
            .with_resizable(false)
            .with_taskbar(false)
            .with_window_level(egui::WindowLevel::AlwaysOnTop),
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
