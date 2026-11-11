//! The overlay: one borderless, transparent, always-on-top window in the bottom-right corner of
//! the screen. The hotkey toggles it; hidden, it is moved off-screen and lets the mouse through
//! rather than being unmapped, because a hidden window stops receiving frames on some platforms and
//! the hotkey is polled from the frame loop.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

use eframe::egui::{
    self, Align, Color32, Key, Layout, RichText, Sense, TextureHandle, Vec2, ViewportCommand,
};
use global_hotkey::{GlobalHotKeyEvent, GlobalHotKeyManager, HotKeyState};

use crate::config::Settings;
use crate::figure::{self, Figure, Mood, Pet};
use crate::hotkey::{self, DEFAULT_HOTKEY};
use crate::server::{BootConfig, BootError, Server, TurnEvent};

pub const WINDOW_SIZE: Vec2 = Vec2::new(380.0, 360.0);
const PET_SIZE: f32 = 84.0;
/// The longest pause between two attempts to reach a server that is not answering yet.
const BOOT_RETRY_MAX: Duration = Duration::from_secs(5);
/// Room left for a taskbar or dock.
const MARGIN: Vec2 = Vec2::new(16.0, 56.0);
const OFF_SCREEN: egui::Pos2 = egui::Pos2::new(-10_000.0, -10_000.0);

// Without the `voice` feature nothing records or speaks.
#[cfg_attr(not(feature = "voice"), allow(dead_code))]
enum Msg {
    Booted(Result<BootConfig, String>),
    /// The server is not answering yet; the boot thread asks again.
    WaitingForServer(String),
    /// The pet the person shows, `None` when they hid it.
    PetFound(Result<Option<String>, String>),
    Turn(TurnEvent),
    TurnDone(Result<(), String>),
    Transcribed(Result<String, String>),
    SpeechDone(Result<(), String>),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[cfg_attr(not(feature = "voice"), allow(dead_code))]
enum Phase {
    Idle,
    Recording,
    Transcribing,
    Thinking,
    Speaking,
}

struct Line {
    mine: bool,
    text: String,
}

pub struct DesktopApp {
    settings: Settings,
    server: Arc<Server>,
    boot: Option<BootConfig>,
    hotkeys: Option<GlobalHotKeyManager>,
    hotkey_id: Option<u32>,
    hotkey_label: String,
    shown: bool,
    placed: bool,
    focus_input: bool,
    input: String,
    lines: Vec<Line>,
    status: Option<String>,
    error: Option<String>,
    phase: Phase,
    thread_id: String,
    tx: Sender<Msg>,
    rx: Receiver<Msg>,
    stop_speaking: Arc<AtomicBool>,
    #[cfg(feature = "voice")]
    recording: Option<crate::audio::Recording>,
    figure: Figure,
    symbol: Option<TextureHandle>,
    started: Instant,
}

impl DesktopApp {
    pub fn new(cc: &eframe::CreationContext<'_>, settings: Settings, server: Server) -> Self {
        let (tx, rx) = mpsc::channel();
        let server = Arc::new(server);
        {
            let (server, tx, ctx) = (server.clone(), tx.clone(), cc.egui_ctx.clone());
            // The server may still be starting (the example launches both at once), so an
            // unreachable server is asked again — sooner at first — rather than reported once.
            thread::spawn(move || {
                let mut pause = Duration::from_millis(250);
                let result = loop {
                    match server.boot_config() {
                        Ok(boot) => break Ok(boot),
                        Err(BootError::Refused(e)) => break Err(e),
                        Err(BootError::Unreachable(e)) => {
                            let _ = tx.send(Msg::WaitingForServer(e));
                            ctx.request_repaint();
                            thread::sleep(pause);
                            pause = (pause * 2).min(BOOT_RETRY_MAX);
                        }
                    }
                };
                let _ = tx.send(Msg::Booted(result));
                ctx.request_repaint();
            });
        }
        let symbol =
            settings.symbol_image.as_ref().and_then(|path| match load_logo(&cc.egui_ctx, path) {
                Ok(texture) => Some(texture),
                Err(e) => {
                    eprintln!("ragbits-desktop: {e}");
                    None
                }
            });
        let mut app = Self {
            settings,
            server,
            boot: None,
            hotkeys: None,
            hotkey_id: None,
            hotkey_label: String::new(),
            shown: true,
            placed: false,
            focus_input: true,
            input: String::new(),
            lines: Vec::new(),
            status: Some("Connecting…".to_string()),
            error: None,
            phase: Phase::Idle,
            thread_id: uuid::Uuid::new_v4().to_string(),
            tx,
            rx,
            stop_speaking: Arc::new(AtomicBool::new(false)),
            #[cfg(feature = "voice")]
            recording: None,
            figure: Figure::Symbol,
            symbol,
            started: Instant::now(),
        };
        // A hotkey the person chose works before the server answers; otherwise the server's
        // suggestion is bound once it does.
        if let Some(chosen) = app.settings.hotkey.clone() {
            app.bind_hotkey(&chosen);
        }
        app
    }

    fn bind_hotkey(&mut self, spec: &str) {
        let parsed = match hotkey::parse(spec) {
            Ok(parsed) => parsed,
            Err(e) => {
                self.error = Some(e);
                return;
            }
        };
        if self.hotkeys.is_none() {
            match GlobalHotKeyManager::new() {
                Ok(manager) => self.hotkeys = Some(manager),
                Err(e) => {
                    self.error = Some(format!("Global hotkeys are unavailable here: {e}"));
                    return;
                }
            }
        }
        let manager = self.hotkeys.as_ref().expect("manager");
        match manager.register(parsed) {
            Ok(()) => {
                self.hotkey_id = Some(parsed.id());
                self.hotkey_label = spec.to_string();
            }
            Err(e) => {
                self.error = Some(format!(
                    "Could not bind {spec}: {e} — choose another `hotkey` in config.toml."
                ))
            }
        }
    }

    fn voice_in(&self) -> bool {
        cfg!(feature = "voice")
            && self.settings.voice
            && self.boot.as_ref().is_some_and(|b| b.voice.enabled && b.voice.transcribe)
    }

    fn voice_out(&self) -> bool {
        let suggested = self.boot.as_ref().is_some_and(|b| b.speak_replies);
        cfg!(feature = "voice")
            && self.settings.voice
            && self.settings.speak_replies.unwrap_or(suggested)
            && self.boot.as_ref().is_some_and(|b| b.voice.enabled && b.voice.speak)
    }

    fn busy(&self) -> bool {
        matches!(self.phase, Phase::Transcribing | Phase::Thinking)
    }

    /// Ask which pet the person shows — on boot and each time the figure is called up, so a pet
    /// chosen or hidden in the web widget meanwhile is the one that appears.
    fn fetch_pet(&self, ctx: &egui::Context) {
        let (server, tx, ctx) = (self.server.clone(), self.tx.clone(), ctx.clone());
        thread::spawn(move || {
            let _ = tx.send(Msg::PetFound(server.my_pet()));
            ctx.request_repaint();
        });
    }

    fn show(&mut self, ctx: &egui::Context) {
        if self.boot.as_ref().is_some_and(|b| b.pets) {
            self.fetch_pet(ctx);
        }
        self.shown = true;
        self.placed = false;
        self.focus_input = true;
        ctx.send_viewport_cmd(ViewportCommand::MousePassthrough(false));
        self.place(ctx);
        ctx.send_viewport_cmd(ViewportCommand::Focus);
    }

    fn hide(&mut self, ctx: &egui::Context) {
        self.shown = false;
        self.stop_speaking.store(true, Ordering::Relaxed);
        ctx.send_viewport_cmd(ViewportCommand::MousePassthrough(true));
        ctx.send_viewport_cmd(ViewportCommand::OuterPosition(OFF_SCREEN));
    }

    /// Move the window to the bottom-right corner once the monitor's size is known.
    fn place(&mut self, ctx: &egui::Context) {
        if self.placed {
            return;
        }
        if let Some(monitor) = ctx.input(|i| i.viewport().monitor_size) {
            let corner = (monitor - WINDOW_SIZE - MARGIN).max(Vec2::ZERO);
            ctx.send_viewport_cmd(ViewportCommand::OuterPosition(corner.to_pos2()));
            self.placed = true;
        }
    }

    fn poll_hotkey(&mut self, ctx: &egui::Context) {
        while let Ok(event) = GlobalHotKeyEvent::receiver().try_recv() {
            if Some(event.id) == self.hotkey_id && event.state == HotKeyState::Pressed {
                if self.shown {
                    self.hide(ctx);
                } else {
                    self.show(ctx);
                }
            }
        }
    }

    fn drain(&mut self, ctx: &egui::Context) {
        while let Ok(msg) = self.rx.try_recv() {
            match msg {
                Msg::Booted(Ok(boot)) => {
                    self.status = None;
                    if boot.pets {
                        self.fetch_pet(ctx);
                    }
                    let suggested = boot.hotkey.clone();
                    self.boot = Some(boot);
                    if self.hotkey_id.is_none() {
                        self.bind_hotkey(&suggested);
                    }
                }
                Msg::WaitingForServer(e) => {
                    let waiting = format!("Waiting for {}…", self.server.base());
                    if self.status.as_deref() != Some(waiting.as_str()) {
                        eprintln!("ragbits-desktop: {e} — retrying until it answers");
                        self.status = Some(waiting);
                    }
                }
                Msg::Booted(Err(e)) => {
                    self.status = None;
                    self.error = Some(e);
                    if self.hotkey_id.is_none() {
                        self.bind_hotkey(DEFAULT_HOTKEY);
                    }
                }
                Msg::PetFound(Ok(shown)) => {
                    // A pet the application added to its collection has no frames here.
                    self.figure =
                        shown.as_deref().and_then(Pet::from_id).map_or(Figure::Symbol, Figure::Pet);
                }
                Msg::PetFound(Err(e)) => {
                    eprintln!("ragbits-desktop: could not read the pet, showing the symbol: {e}");
                    self.figure = Figure::Symbol;
                }
                Msg::Turn(TurnEvent::Delta(text)) => {
                    self.status = None;
                    match self.lines.last_mut() {
                        Some(line) if !line.mine => line.text.push_str(&text),
                        _ => self.lines.push(Line { mine: false, text }),
                    }
                }
                Msg::Turn(TurnEvent::MessageStart) => match self.lines.last_mut() {
                    Some(line) if !line.mine && !line.text.is_empty() => line.text.push_str("\n\n"),
                    _ => {}
                },
                Msg::Turn(TurnEvent::Tool(name)) => self.status = Some(format!("Using {name}…")),
                Msg::Turn(TurnEvent::Waiting) => {
                    self.status = Some("Saving the previous reply…".to_string())
                }
                Msg::Turn(TurnEvent::Error(message)) => self.error = Some(message),
                Msg::TurnDone(result) => {
                    self.phase = Phase::Idle;
                    self.status = None;
                    if let Err(e) = result {
                        self.error = Some(e);
                    } else if self.voice_out() && self.error.is_none() {
                        self.speak_last(ctx);
                    }
                }
                Msg::Transcribed(Ok(text)) if !text.is_empty() => {
                    self.phase = Phase::Idle;
                    self.send(ctx, text);
                }
                Msg::Transcribed(Ok(_)) => {
                    self.phase = Phase::Idle;
                    self.status = Some("I didn't catch that — try again?".to_string());
                }
                Msg::Transcribed(Err(e)) => {
                    self.phase = Phase::Idle;
                    self.error = Some(e);
                }
                Msg::SpeechDone(result) => {
                    if self.phase == Phase::Speaking {
                        self.phase = Phase::Idle;
                    }
                    if let Err(e) = result {
                        self.error = Some(e);
                    }
                }
            }
        }
    }

    fn send(&mut self, ctx: &egui::Context, text: String) {
        let text = text.trim().to_string();
        if text.is_empty() || self.busy() {
            return;
        }
        self.stop_speaking.store(true, Ordering::Relaxed);
        self.error = None;
        self.status = None;
        self.phase = Phase::Thinking;
        self.lines.push(Line { mine: true, text: text.clone() });
        let (server, tx, ctx) = (self.server.clone(), self.tx.clone(), ctx.clone());
        let thread_id = self.thread_id.clone();
        let agent = self.boot.as_ref().and_then(|b| b.agent.clone());
        thread::spawn(move || {
            let result = server.run_turn(&thread_id, &text, agent.as_deref(), |event| {
                let _ = tx.send(Msg::Turn(event));
                ctx.request_repaint();
            });
            let _ = tx.send(Msg::TurnDone(result));
            ctx.request_repaint();
        });
    }

    #[cfg(feature = "voice")]
    fn speak_last(&mut self, ctx: &egui::Context) {
        let Some(line) = self.lines.last().filter(|l| !l.mine) else { return };
        let limit = self.boot.as_ref().and_then(|b| b.voice.max_text_chars).unwrap_or(5_000);
        let text: String = line.text.chars().take(limit).collect();
        if text.trim().is_empty() {
            return;
        }
        self.phase = Phase::Speaking;
        let stop = Arc::new(AtomicBool::new(false));
        self.stop_speaking = stop.clone();
        let (server, tx, ctx) = (self.server.clone(), self.tx.clone(), ctx.clone());
        thread::spawn(move || {
            let result = server.speak(&text).and_then(|audio| {
                if stop.load(Ordering::Relaxed) {
                    return Ok(());
                }
                crate::audio::play(audio, stop)
            });
            let _ = tx.send(Msg::SpeechDone(result));
            ctx.request_repaint();
        });
    }

    #[cfg(not(feature = "voice"))]
    fn speak_last(&mut self, _ctx: &egui::Context) {}

    /// Press-and-hold on the microphone: start while held, transcribe and send on release.
    #[cfg(feature = "voice")]
    fn hold_to_talk(&mut self, ctx: &egui::Context, holding: bool) {
        if holding && self.recording.is_none() && self.phase == Phase::Idle {
            self.stop_speaking.store(true, Ordering::Relaxed);
            match crate::audio::Recording::start() {
                Ok(recording) => {
                    self.recording = Some(recording);
                    self.phase = Phase::Recording;
                    self.error = None;
                    self.status = Some("Listening… release to send".to_string());
                }
                Err(e) => self.error = Some(e),
            }
        } else if !holding {
            if let Some(recording) = self.recording.take() {
                self.phase = Phase::Transcribing;
                self.status = Some("Transcribing…".to_string());
                let (server, tx, ctx) = (self.server.clone(), self.tx.clone(), ctx.clone());
                thread::spawn(move || {
                    let result = recording.finish().and_then(|wav| server.transcribe(wav));
                    let _ = tx.send(Msg::Transcribed(result));
                    ctx.request_repaint();
                });
            }
        }
    }

    #[cfg(not(feature = "voice"))]
    fn hold_to_talk(&mut self, _ctx: &egui::Context, _holding: bool) {}

    fn new_conversation(&mut self) {
        self.stop_speaking.store(true, Ordering::Relaxed);
        self.thread_id = uuid::Uuid::new_v4().to_string();
        self.lines.clear();
        self.error = None;
        self.status = None;
        self.focus_input = true;
    }

    fn mood(&self) -> Mood {
        match self.phase {
            Phase::Recording => Mood::Listening,
            Phase::Transcribing | Phase::Thinking => Mood::Thinking,
            Phase::Speaking => Mood::Speaking,
            Phase::Idle if self.error.is_some() => Mood::Troubled,
            Phase::Idle => Mood::Idle,
        }
    }

    fn card(&mut self, ui: &mut egui::Ui, ctx: &egui::Context) {
        let visuals = ui.visuals().clone();
        egui::Frame::none()
            .fill(visuals.window_fill)
            .stroke(visuals.window_stroke)
            .rounding(14.0)
            .shadow(visuals.window_shadow)
            .inner_margin(12.0)
            .show(ui, |ui| {
                ui.set_width(WINDOW_SIZE.x - 40.0);
                ui.with_layout(Layout::top_down(Align::Min), |ui| {
                    ui.horizontal(|ui| {
                        let title = self
                            .boot
                            .as_ref()
                            .map(|b| b.title.clone())
                            .unwrap_or_else(|| "ragbits".into());
                        ui.label(RichText::new(title).strong());
                        ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                            if ui.small_button("✕").on_hover_text("Hide (Esc)").clicked() {
                                self.hide(ctx);
                            }
                            if ui
                                .small_button("New")
                                .on_hover_text("Start a new conversation")
                                .clicked()
                            {
                                self.new_conversation();
                            }
                        });
                    });

                    if !self.lines.is_empty() {
                        egui::ScrollArea::vertical().max_height(150.0).stick_to_bottom(true).show(
                            ui,
                            |ui| {
                                for line in &self.lines {
                                    let text = if line.mine {
                                        RichText::new(&line.text).color(visuals.weak_text_color())
                                    } else {
                                        RichText::new(&line.text)
                                    };
                                    ui.add(egui::Label::new(text).wrap());
                                    ui.add_space(4.0);
                                }
                            },
                        );
                    } else if self.error.is_none() && self.status.is_none() {
                        let hint = if self.hotkey_label.is_empty() {
                            "Ask me anything.".to_string()
                        } else {
                            format!("Ask me anything. {} shows or hides me.", self.hotkey_label)
                        };
                        ui.label(RichText::new(hint).color(visuals.weak_text_color()));
                    }

                    if let Some(status) = &self.status {
                        ui.label(RichText::new(status).italics().color(visuals.weak_text_color()));
                    }
                    if let Some(error) = &self.error {
                        ui.label(RichText::new(error).color(Color32::from_rgb(220, 80, 60)));
                    }

                    ui.add_space(4.0);
                    let (voice_in, busy, phase) = (self.voice_in(), self.busy(), self.phase);
                    ui.horizontal(|ui| {
                        let mic_width = if voice_in { 36.0 } else { 0.0 };
                        let edit = egui::TextEdit::singleline(&mut self.input)
                            .hint_text(if voice_in {
                                "Type, or hold 🎤 to talk"
                            } else {
                                "Type a message"
                            })
                            .desired_width(ui.available_width() - 44.0 - mic_width);
                        let field = ui.add_enabled(!busy && phase != Phase::Recording, edit);
                        if self.focus_input {
                            field.request_focus();
                            self.focus_input = false;
                        }
                        let submitted =
                            field.lost_focus() && ui.input(|i| i.key_pressed(Key::Enter));
                        if self.voice_in() {
                            let label = if self.phase == Phase::Recording { "⏺" } else { "🎤" };
                            let mic = ui
                                .add_enabled(
                                    matches!(
                                        self.phase,
                                        Phase::Idle | Phase::Recording | Phase::Speaking
                                    ),
                                    egui::Button::new(label).sense(Sense::click_and_drag()),
                                )
                                .on_hover_text("Hold to talk");
                            let holding = mic.is_pointer_button_down_on();
                            self.hold_to_talk(ctx, holding);
                        }
                        let send = ui.add_enabled(!self.busy(), egui::Button::new("Send"));
                        if (submitted || send.clicked()) && !self.input.trim().is_empty() {
                            let text = std::mem::take(&mut self.input);
                            self.send(ctx, text);
                            self.focus_input = true;
                        }
                    });
                });
            });
    }
}

impl eframe::App for DesktopApp {
    fn clear_color(&self, _visuals: &egui::Visuals) -> [f32; 4] {
        [0.0, 0.0, 0.0, 0.0]
    }

    fn update(&mut self, ctx: &egui::Context, _frame: &mut eframe::Frame) {
        self.poll_hotkey(ctx);
        self.drain(ctx);
        if !self.shown {
            // The hotkey is polled from here, so frames keep coming while hidden — slowly.
            ctx.request_repaint_after(Duration::from_millis(150));
            return;
        }
        self.place(ctx);
        if ctx.input(|i| i.key_pressed(Key::Escape)) {
            self.hide(ctx);
            return;
        }

        egui::CentralPanel::default().frame(egui::Frame::none()).show(ctx, |ui| {
            ui.with_layout(Layout::bottom_up(Align::Max), |ui| {
                let (rect, figure_response) =
                    ui.allocate_exact_size(Vec2::splat(PET_SIZE), Sense::click());
                let t = self.started.elapsed().as_secs_f32();
                figure::paint_figure(
                    ui.painter(),
                    rect,
                    self.figure,
                    self.mood(),
                    t,
                    self.symbol.as_ref(),
                );
                if figure_response.on_hover_text("Click to type").clicked() {
                    self.focus_input = true;
                }
                ui.add_space(4.0);
                self.card(ui, ctx);
            });
        });
        // The figure is always a little alive.
        ctx.request_repaint_after(Duration::from_millis(33));
    }
}

fn load_logo(ctx: &egui::Context, path: &std::path::Path) -> Result<TextureHandle, String> {
    let image =
        image::open(path).map_err(|e| format!("symbol_image {}: {e}", path.display()))?.to_rgba8();
    let size = [image.width() as usize, image.height() as usize];
    let color = egui::ColorImage::from_rgba_unmultiplied(size, image.as_raw());
    Ok(ctx.load_texture("symbol", color, egui::TextureOptions::LINEAR))
}
