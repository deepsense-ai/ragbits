//! The app's one window, in four shapes:
//!
//! - **hidden** — while starting: a 1×1 transparent window off-screen that lets the mouse
//!   through. It is moved and shrunk rather than unmapped, because a hidden window stops receiving
//!   frames on some platforms and the frame loop is what reacts to the hotkey.
//! - **the pet** — the resting figure, after boot and when the card is collapsed.
//! - **the pad** — the figure and the card in the bottom-right corner of the screen, while the hotkey
//!   is held or after a tap. With the **sidebar** open, the window grows up the right edge of the
//!   screen and native content fills it above the pad.
//! - **setup** — the configuration screen, on the first start and from the settings button: the server, signing in,
//!   the hotkey, the pet, voice.
//!
//! The hotkey: **hold** it to talk where voice is on — recording starts on the press and the
//! recording is sent on the release; **tap** it to type — the pad shows with the text box focused,
//! and a tap while it shows hides it.

use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use eframe::egui::{
    self, Align, Color32, Key, Layout, Margin, Pos2, Rounding, Sense, TextureHandle, Vec2,
    ViewportCommand,
};
use global_hotkey::hotkey::HotKey;
use global_hotkey::{GlobalHotKeyEvent, GlobalHotKeyManager, HotKeyState};

use crate::auth::{self, Credentials, Metadata};
use crate::config::{self, Choices, Settings};
use crate::figure::{self, Figure, Mood, Pet};
use crate::hotkey::{self, DEFAULT_HOTKEY};
use crate::server::{BootConfig, CallError, Credential, PetCollection, Server, TurnEvent};
use crate::theme::{self, icon, stroke, Look, Weight};

/// The card above the pet.
const CARD_WIDTH: f32 = 400.0;
/// The conversation panel, and the message box and pet below it.
const SIDEBAR_WIDTH: f32 = 460.0;
const SETUP_SIZE: Vec2 = Vec2::new(560.0, 740.0);
/// The figure's box: the pets' 14×18 frames drawn at three screen pixels a pixel.
const PET: Vec2 = Vec2::new(60.0, 64.0);
/// From the pet box's right edge to the drawn pet's, so the card lines up with the pet.
const PET_INSET: f32 = 9.0;
/// Transparent room left and above the cards for their shadow.
const SHADOW_ROOM: f32 = 24.0;
/// The longest pause between two attempts to reach a server that is not answering yet.
const BOOT_RETRY_MAX: Duration = Duration::from_secs(5);
/// Room left for a taskbar or dock below the pad, and above the sidebar.
const MARGIN: Vec2 = Vec2::new(16.0, 56.0);
const TOP_MARGIN: f32 = 32.0;
const OFF_SCREEN: Pos2 = Pos2::new(-10_000.0, -10_000.0);
pub const HIDDEN_SIZE: Vec2 = Vec2::new(1.0, 1.0);
/// A press of the hotkey shorter than this is a tap (type), longer a hold (talk).
const TAP: Duration = Duration::from_millis(350);

// Without the `voice` feature nothing records or speaks.
#[cfg_attr(not(feature = "voice"), allow(dead_code))]
enum Msg {
    /// `GET /api/desktop/config` for connection `generation`, and whether the web channel is there.
    Booted(u64, Result<(BootConfig, bool), String>),
    /// The server is not answering yet; the boot thread asks again.
    WaitingForServer(u64, String),
    /// The pet the person shows, `None` when they hid it.
    PetFound(Result<Option<String>, String>),
    Hotkey(GlobalHotKeyEvent, Instant),
    Turn(TurnEvent),
    TurnDone(Result<(), String>),
    Transcribed(Result<String, String>),
    SpeechDone(Result<(), String>),
    /// The setup screen's check of a server.
    Probed(u64, Result<Probe, String>),
    /// A sign-in was started: send the person to this URL.
    SignInUrl(u64, String),
    SignedIn(u64, Result<Credentials, String>),
    PetSaved(Result<(), String>),
    LocalRequest(serde_json::Value, Sender<bool>),
    Preview(String, String, Result<(Vec<u8>, String), String>),
    Saved(Result<std::path::PathBuf, String>),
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

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum View {
    Hidden,
    Pet,
    Pad,
    Setup,
}

/// Who started the recording in progress; only they end it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[cfg_attr(not(feature = "voice"), allow(dead_code))]
enum RecordedBy {
    Hotkey,
    Button,
}

/// The hotkey, while it is held.
struct Press {
    at: Instant,
    /// Whether the pad was showing before the press: a tap then hides it.
    was_shown: bool,
}

struct Line {
    mine: bool,
    text: String,
}

/// What the setup screen found at a server.
pub struct Probe {
    server: Arc<Server>,
    metadata: Option<Metadata>,
    boot: Result<BootConfig, CallError>,
    pets: Option<PetCollection>,
}

/// The setup screen's state.
#[derive(Default)]
struct Setup {
    server: String,
    token: String,
    generation: u64,
    checking: bool,
    probe: Option<Result<Probe, String>>,
    /// A sign-in in progress in the system browser.
    signing_in: Option<bool>,
    auto_sign_in_server: Option<String>,
    hotkey: String,
    capturing: bool,
    voice: bool,
    transcriber: String,
    local_tools: bool,
    speak_replies: bool,
    pet: Option<String>,
    pet_enabled: bool,
    error: Option<String>,
    /// The server address as typed is not one.
    server_hint: Option<String>,
    /// "Use a token instead", open or closed; `None` until first shown, then decided by the probe.
    token_open: Option<bool>,
}

impl Setup {
    /// Consume the first-run attempt, including failures: retries require a click.
    fn take_auto_sign_in(&mut self) -> bool {
        let Some(origin) = self.auto_sign_in_server.take() else { return false };
        self.server == origin
            && self.token.trim().is_empty()
            && self.signing_in.is_none()
            && self.probe.as_ref().is_some_and(|result| {
                result.as_ref().is_ok_and(|probe| {
                    probe.metadata.is_some() && matches!(probe.boot, Err(CallError::Refused(_)))
                })
            })
    }
}

pub struct DesktopApp {
    settings: Settings,
    server: Arc<Server>,
    /// The connection the boot thread works for; a superseded one stops asking.
    generation: Arc<AtomicU64>,
    boot: Option<BootConfig>,
    web_channel: bool,
    hotkeys: Option<GlobalHotKeyManager>,
    bound: Option<HotKey>,
    hotkey_label: String,
    press: Option<Press>,
    view: View,
    /// The window's place and size as last asked for.
    geometry: Option<(Pos2, Vec2)>,
    hittest_size: Option<Vec2>,
    card_height: f32,
    last_placement: Option<Instant>,
    compositor: crate::compositor::Compositor,
    focus_input: bool,
    input: String,
    lines: Vec<Line>,
    status: Option<String>,
    error: Option<String>,
    phase: Phase,
    thread_id: String,
    /// The turn in flight sent something the card cannot show.
    rich_turn: bool,
    has_rich_content: bool,
    rich_items: Vec<serde_json::Value>,
    previews: std::collections::HashMap<String, crate::sidebar::Preview>,
    sidebar_open: bool,
    markdown_cache: egui_commonmark::CommonMarkCache,
    setup: Option<Setup>,
    /// Set to stop waiting for the sign-in in flight.
    sign_in_cancel: Arc<AtomicBool>,
    tx: Sender<Msg>,
    rx: Receiver<Msg>,
    stop_speaking: Arc<AtomicBool>,
    stop_tools: Arc<AtomicBool>,
    active_session: Option<String>,
    local_request: Option<(serde_json::Value, Sender<bool>)>,
    #[cfg(feature = "voice")]
    recording: Option<(crate::audio::Recording, RecordedBy)>,
    figure: Figure,
    symbol: Option<TextureHandle>,
    started: Instant,
}

impl DesktopApp {
    pub fn new(cc: &eframe::CreationContext<'_>, settings: Settings, server: Server) -> Self {
        theme::install(&cc.egui_ctx);
        let (tx, rx) = mpsc::channel();
        // The hotkey wakes the frame loop at once rather than at the next slow tick.
        {
            let (tx, ctx) = (Mutex::new(tx.clone()), cc.egui_ctx.clone());
            GlobalHotKeyEvent::set_event_handler(Some(move |event: GlobalHotKeyEvent| {
                let _ = tx.lock().expect("hotkey sender").send(Msg::Hotkey(event, Instant::now()));
                ctx.request_repaint();
            }));
        }
        let symbol =
            settings.symbol_image.as_ref().and_then(|path| match load_logo(&cc.egui_ctx, path) {
                Ok(texture) => Some(texture),
                Err(e) => {
                    eprintln!("ragbits-desktop: {e}");
                    None
                }
            });
        let setup_first = settings.setup;
        let mut app = Self {
            settings,
            server: Arc::new(server),
            generation: Arc::new(AtomicU64::new(0)),
            boot: None,
            web_channel: false,
            hotkeys: None,
            bound: None,
            hotkey_label: String::new(),
            press: None,
            view: View::Hidden,
            geometry: None,
            hittest_size: None,
            card_height: 100.0,
            last_placement: None,
            compositor: crate::compositor::Compositor::new(),
            focus_input: false,
            input: String::new(),
            lines: Vec::new(),
            status: Some("Connecting…".to_string()),
            error: None,
            phase: Phase::Idle,
            thread_id: uuid::Uuid::new_v4().to_string(),
            rich_turn: false,
            has_rich_content: false,
            rich_items: Vec::new(),
            previews: Default::default(),
            sidebar_open: false,
            markdown_cache: Default::default(),
            setup: None,
            sign_in_cancel: Arc::new(AtomicBool::new(false)),
            tx,
            rx,
            stop_speaking: Arc::new(AtomicBool::new(false)),
            stop_tools: Arc::new(AtomicBool::new(false)),
            active_session: None,
            local_request: None,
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
        app.connect(&cc.egui_ctx);
        if setup_first {
            app.open_setup(&cc.egui_ctx);
            if auth::load(&app.settings.server).is_none() {
                app.setup.as_mut().expect("setup").auto_sign_in_server =
                    app.settings.first_sign_in_server.clone();
            }
        }
        app
    }

    // ---- connecting ----

    /// Ask the current server for its config — again while it is not up yet — and whether it runs
    /// the web channel. An answer for an older connection is ignored.
    fn connect(&mut self, ctx: &egui::Context) {
        let generation = self.generation.fetch_add(1, Ordering::SeqCst) + 1;
        self.boot = None;
        self.status = Some("Connecting…".to_string());
        let (server, tx, ctx, current) =
            (self.server.clone(), self.tx.clone(), ctx.clone(), self.generation.clone());
        thread::spawn(move || {
            let mut pause = Duration::from_millis(250);
            let result = loop {
                if current.load(Ordering::SeqCst) != generation {
                    return;
                }
                match server.boot_config() {
                    Ok(boot) => break Ok((boot, server.has_web_channel())),
                    Err(CallError::Refused(e)) => break Err(e),
                    Err(CallError::Unreachable(e)) => {
                        let _ = tx.send(Msg::WaitingForServer(generation, e));
                        ctx.request_repaint();
                        thread::sleep(pause);
                        pause = (pause * 2).min(BOOT_RETRY_MAX);
                    }
                }
            };
            let _ = tx.send(Msg::Booted(generation, result));
            ctx.request_repaint();
        });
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
        self.unbind_hotkey();
        let manager = self.hotkeys.as_ref().expect("manager");
        match manager.register(parsed) {
            Ok(()) => {
                self.bound = Some(parsed);
                self.hotkey_label = spec.to_string();
            }
            Err(e) => {
                self.error = Some(format!(
                    "Could not bind {spec}: {e} — choose another hotkey in the settings."
                ))
            }
        }
    }

    fn unbind_hotkey(&mut self) {
        if let (Some(manager), Some(bound)) = (&self.hotkeys, self.bound.take()) {
            let _ = manager.unregister(bound);
        }
    }

    fn voice_in(&self) -> bool {
        cfg!(feature = "voice")
            && self.settings.voice
            && (self.settings.transcriber == "voxtype"
                || self.boot.as_ref().is_some_and(|b| b.voice.enabled && b.voice.transcribe))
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

    /// Ask which pet the person shows — on boot and each time the pad is called up, so a pet
    /// chosen or hidden in the web widget meanwhile is the one that appears.
    fn fetch_pet(&self, ctx: &egui::Context) {
        let (server, tx, ctx) = (self.server.clone(), self.tx.clone(), ctx.clone());
        thread::spawn(move || {
            let _ = tx.send(Msg::PetFound(server.my_pet()));
            ctx.request_repaint();
        });
    }

    // ---- showing and hiding ----

    /// Show the pad. Focused (to type) or not — a hold to talk leaves the person's keyboard in
    /// the application they are working in.
    fn show_pad(&mut self, ctx: &egui::Context, focus: bool) {
        if self.view != View::Pad && self.boot.as_ref().is_some_and(|b| b.pets) {
            self.fetch_pet(ctx);
        }
        self.view = View::Pad;
        ctx.send_viewport_cmd(ViewportCommand::MousePassthrough(false));
        self.place(ctx);
        if focus {
            self.focus(ctx);
        }
    }

    fn focus(&mut self, ctx: &egui::Context) {
        self.focus_input = true;
        ctx.send_viewport_cmd(ViewportCommand::Focus);
    }

    fn hide(&mut self, ctx: &egui::Context) {
        self.view = View::Pet;
        self.press = None;
        self.stop_speaking.store(true, Ordering::Relaxed);
        self.cancel_recording();
        ctx.send_viewport_cmd(ViewportCommand::MousePassthrough(false));
        self.place(ctx);
    }

    /// The window's place and size for the current view: the pad in the bottom-right corner,
    /// growing up the screen's right edge with the sidebar; setup in the middle; hidden off-screen.
    fn pad_height(&self) -> f32 {
        (SHADOW_ROOM + self.card_height + 8.0 + PET.y).clamp(170.0, 560.0)
    }

    fn geometry(&self, monitor: Vec2) -> (Pos2, Vec2) {
        match self.view {
            View::Hidden => (OFF_SCREEN, HIDDEN_SIZE),
            View::Pet => {
                let size = PET + Vec2::splat(12.0);
                ((monitor - size - MARGIN).max(Vec2::ZERO).to_pos2(), size)
            }
            View::Setup => {
                let size = SETUP_SIZE.min(monitor - Vec2::splat(2.0 * MARGIN.x));
                (((monitor - size) / 2.0).max(Vec2::ZERO).to_pos2(), size)
            }
            View::Pad => {
                let size = if self.sidebar_open {
                    let height = (monitor.y - MARGIN.y - TOP_MARGIN).max(self.pad_height());
                    Vec2::new(SHADOW_ROOM + SIDEBAR_WIDTH, height)
                } else {
                    Vec2::new(SHADOW_ROOM + CARD_WIDTH + PET_INSET, self.pad_height())
                };
                ((monitor - size - MARGIN).max(Vec2::ZERO).to_pos2(), size)
            }
        }
    }

    /// Move and size the window for the current view once the monitor's size is known; only
    /// what changed is sent.
    fn place(&mut self, ctx: &egui::Context) {
        let monitor = ctx.input(|i| i.viewport().monitor_size);
        let wanted = match (self.view, monitor) {
            (View::Hidden, _) => self.geometry(Vec2::ZERO),
            (_, Some(monitor)) => self.geometry(monitor),
            (_, None) => return,
        };
        if self.geometry == Some(wanted) {
            // Some window managers center a utility window when it is first mapped,
            // after our initial configure request. Reapply the corner once it is visible.
            let displaced = matches!(self.view, View::Pet | View::Pad)
                && ctx
                    .input(|i| i.viewport().outer_rect)
                    .is_some_and(|rect| rect.min.distance(wanted.0) > 2.0);
            if !displaced
                || self.last_placement.is_some_and(|at| at.elapsed() < Duration::from_millis(500))
            {
                return;
            }
        }
        let (position, size) = wanted;
        ctx.send_viewport_cmd(ViewportCommand::InnerSize(size));
        ctx.send_viewport_cmd(ViewportCommand::OuterPosition(position));
        self.geometry = Some(wanted);
        self.last_placement = Some(Instant::now());
        if self.view != View::Hidden {
            self.compositor.place(position, size);
        }
    }

    fn open_sidebar(&mut self) {
        self.sidebar_open = true;
    }

    fn close_sidebar(&mut self) {
        self.sidebar_open = false;
    }

    // ---- the hotkey ----

    fn on_hotkey(&mut self, ctx: &egui::Context, event: GlobalHotKeyEvent, at: Instant) {
        if Some(event.id) != self.bound.map(|b| b.id()) || self.view == View::Setup {
            return;
        }
        match event.state {
            HotKeyState::Pressed => {
                if self.press.is_some() {
                    return;
                }
                let was_shown = self.view == View::Pad;
                if !was_shown {
                    self.show_pad(ctx, false);
                }
                // Recording starts on the press, so nothing said while holding is lost; a tap
                // throws it away.
                if self.voice_in() && matches!(self.phase, Phase::Idle | Phase::Speaking) {
                    self.start_recording(RecordedBy::Hotkey);
                }
                self.press = Some(Press { at, was_shown });
            }
            HotKeyState::Released => {
                let Some(press) = self.press.take() else { return };
                let held = at.saturating_duration_since(press.at) >= TAP;
                if self.recording_by() == Some(RecordedBy::Hotkey) {
                    if held {
                        self.finish_recording(ctx);
                        return;
                    }
                    self.cancel_recording();
                }
                if press.was_shown && !held {
                    self.hide(ctx);
                } else {
                    self.focus(ctx);
                }
            }
        }
    }

    // ---- what the workers said ----

    fn drain(&mut self, ctx: &egui::Context) {
        while let Ok(msg) = self.rx.try_recv() {
            match msg {
                Msg::Hotkey(event, at) => self.on_hotkey(ctx, event, at),
                Msg::Booted(generation, _) | Msg::WaitingForServer(generation, _)
                    if generation != self.generation.load(Ordering::SeqCst) => {}
                Msg::Booted(_, Ok((boot, web_channel))) => {
                    self.status = None;
                    self.error = None;
                    self.web_channel = web_channel;
                    if boot.pets {
                        self.fetch_pet(ctx);
                    }
                    let suggested = boot.hotkey.clone();
                    self.boot = Some(boot);
                    if self.view == View::Hidden {
                        self.hide(ctx);
                    }
                    if self.bound.is_none() {
                        self.bind_hotkey(&suggested);
                    }
                }
                Msg::WaitingForServer(_, e) => {
                    let waiting = format!("Waiting for {}…", self.server.base());
                    if self.status.as_deref() != Some(waiting.as_str()) {
                        eprintln!("ragbits-desktop: {e} — retrying until it answers");
                        self.status = Some(waiting);
                    }
                }
                Msg::Booted(_, Err(e)) => {
                    self.status = None;
                    self.error = Some(e);
                    if self.bound.is_none() {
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
                Msg::Turn(TurnEvent::Rich) => self.rich_turn = true,
                Msg::Turn(TurnEvent::Content(value)) => {
                    self.rich_turn = true;
                    self.rich_items.push(value);
                }
                Msg::Turn(TurnEvent::Session(id)) => {
                    self.active_session = Some(id.clone());
                    if self.stop_tools.load(Ordering::Relaxed) {
                        self.cancel_turn();
                        continue;
                    }
                    if self.settings.local_tools {
                        self.poll_local_tools(ctx, id);
                    }
                }
                Msg::Preview(conversation, id, result) => {
                    if conversation == self.thread_id {
                        let preview = result
                            .and_then(|(bytes, mime)| {
                                crate::sidebar::Preview::from_bytes(ctx, &id, &bytes, &mime)
                            })
                            .unwrap_or_else(crate::sidebar::Preview::Failed);
                        self.previews.insert(id, preview);
                    }
                }
                Msg::Saved(result) => match result {
                    Ok(path) => self.status = Some(format!("Saved to {}", path.display())),
                    Err(error) => self.error = Some(error),
                },
                Msg::LocalRequest(request, response) => {
                    if self.local_request.is_some() || self.phase != Phase::Thinking {
                        let _ = response.send(false);
                    } else {
                        self.local_request = Some((request, response));
                        self.show_pad(ctx, false);
                    }
                }
                Msg::TurnDone(result) => {
                    self.active_session = None;
                    self.stop_tools.store(true, Ordering::Relaxed);
                    self.local_request = None;
                    self.phase = Phase::Idle;
                    self.status = None;
                    // The stored turn is what the web channel shows, so the sidebar opens (or
                    // catches up) once the turn has ended.
                    let rich = std::mem::take(&mut self.rich_turn);
                    self.has_rich_content |= rich;
                    self.load_previews(ctx);
                    if rich
                        || self.lines.last().is_some_and(|line| {
                            !line.mine && crate::sidebar::needs_sidebar(&line.text)
                        })
                    {
                        self.open_sidebar();
                        self.show_pad(ctx, false);
                    }
                    if let Err(e) = result {
                        self.error = Some(e);
                    } else if self.voice_out() && self.error.is_none() {
                        self.speak_last(ctx);
                    }
                }
                Msg::Transcribed(_) if self.stop_tools.load(Ordering::Relaxed) => {
                    self.phase = Phase::Idle;
                    self.status = None;
                }
                Msg::Transcribed(Ok(text)) if !text.is_empty() => {
                    self.phase = Phase::Idle;
                    self.status = None;
                    self.send(ctx, text);
                }
                Msg::Transcribed(Ok(_)) => {
                    self.phase = Phase::Idle;
                    self.status = Some("I didn't catch that — try again?".to_string());
                }
                Msg::Transcribed(Err(e)) => {
                    self.phase = Phase::Idle;
                    self.status = None;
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
                Msg::Probed(generation, result) => {
                    if let Some(setup) = self.setup.as_mut().filter(|s| s.generation == generation)
                    {
                        setup.checking = false;
                        if let Ok(probe) = &result {
                            if let Some(pets) = &probe.pets {
                                setup.pet = Some(pets.selected.clone());
                                setup.pet_enabled = pets.enabled;
                            }
                        }
                        setup.probe = Some(result);
                        if setup.take_auto_sign_in() {
                            self.start_sign_in(ctx);
                        }
                    }
                }
                Msg::SignInUrl(generation, url) => {
                    let Some(setup) = self.setup.as_mut().filter(|s| s.generation == generation)
                    else {
                        continue;
                    };
                    setup.signing_in = Some(false);
                    eprintln!("ragbits-desktop: sign-in: opening the browser");
                    if let Err(e) = auth::open_in_browser(&url) {
                        setup.error = Some(format!("{e} — open {url} yourself."));
                    }
                }
                Msg::SignedIn(generation, result) => {
                    let Some(setup) = self.setup.as_mut().filter(|s| s.generation == generation)
                    else {
                        continue;
                    };
                    setup.signing_in = None;
                    // The worker saved the credentials before it told the browser it was done.
                    match result {
                        Ok(_) => {
                            setup.token.clear();
                            self.probe(ctx);
                        }
                        Err(e) => setup.error = Some(e),
                    }
                    ctx.send_viewport_cmd(ViewportCommand::Focus);
                }
                Msg::PetSaved(Err(e)) => self.error = Some(e),
                Msg::PetSaved(Ok(())) => self.fetch_pet(ctx),
            }
        }
    }

    fn load_previews(&mut self, ctx: &egui::Context) {
        for item in &self.rich_items {
            let Some(id) = crate::sidebar::blob_id(item) else {
                continue;
            };
            if self.previews.contains_key(&id) || self.previews.len() >= 16 {
                continue;
            }
            self.previews.insert(id.clone(), crate::sidebar::Preview::Loading);
            let (server, tx, ctx, conversation) =
                (self.server.clone(), self.tx.clone(), ctx.clone(), self.thread_id.clone());
            thread::spawn(move || {
                let result = server.blob(&id);
                let _ = tx.send(Msg::Preview(conversation, id, result));
                ctx.request_repaint();
            });
        }
    }

    fn save_artifact(&self, ctx: &egui::Context, id: String, name: String) {
        let (server, tx, ctx) = (self.server.clone(), self.tx.clone(), ctx.clone());
        thread::spawn(move || {
            let result = server
                .blob(&id)
                .and_then(|(bytes, _)| crate::sidebar::save_file(&name, &id, &bytes));
            let _ = tx.send(Msg::Saved(result));
            ctx.request_repaint();
        });
    }

    fn cancel_turn(&mut self) {
        self.stop_tools.store(true, Ordering::Relaxed);
        self.stop_speaking.store(true, Ordering::Relaxed);
        self.local_request = None;
        if let Some(id) = self.active_session.take() {
            let server = self.server.clone();
            thread::spawn(move || {
                let _ = server.cancel_session(&id);
            });
        }
        self.status = Some("Stopping…".into());
    }

    fn poll_local_tools(&self, ctx: &egui::Context, session: String) {
        let (server, tx, ctx, stop) =
            (self.server.clone(), self.tx.clone(), ctx.clone(), self.stop_tools.clone());
        thread::spawn(move || {
            while !stop.load(Ordering::Relaxed) {
                let request = match server.local_request(&session) {
                    Ok(r) => r,
                    Err(_) => break,
                };
                let Some(id) = request["id"].as_str().map(str::to_string) else {
                    continue;
                };
                let (approve, decision) = mpsc::channel();
                if tx.send(Msg::LocalRequest(request.clone(), approve)).is_err() {
                    break;
                }
                ctx.request_repaint();
                let started = Instant::now();
                let approved = loop {
                    if stop.load(Ordering::Relaxed) || started.elapsed() > Duration::from_secs(100)
                    {
                        break false;
                    }
                    match decision.recv_timeout(Duration::from_millis(100)) {
                        Ok(answer) => break answer,
                        Err(mpsc::RecvTimeoutError::Disconnected) => break false,
                        Err(_) => {}
                    }
                };
                let result = if approved && !stop.load(Ordering::Relaxed) {
                    // Let the approval prompt disappear before capturing the desktop.
                    thread::sleep(Duration::from_millis(200));
                    crate::local_tools::execute(&request, &stop)
                        .unwrap_or_else(|e| serde_json::json!({"error": e}))
                } else {
                    serde_json::json!({"error": "The person declined the desktop action"})
                };
                let _ = server.local_result(&session, &id, &result);
            }
        });
    }

    // ---- a turn ----

    fn send(&mut self, ctx: &egui::Context, text: String) {
        let text = text.trim().to_string();
        if text.is_empty() || self.busy() {
            return;
        }
        self.stop_speaking.store(true, Ordering::Relaxed);
        self.error = None;
        self.status = None;
        self.phase = Phase::Thinking;
        self.rich_turn = false;
        self.lines.push(Line { mine: true, text: text.clone() });
        let (server, tx, ctx) = (self.server.clone(), self.tx.clone(), ctx.clone());
        let thread_id = self.thread_id.clone();
        let agent = self.boot.as_ref().and_then(|b| b.agent.clone());
        let local_tools = self.settings.local_tools;
        self.stop_tools = Arc::new(AtomicBool::new(false));
        thread::spawn(move || {
            let result =
                server.run_turn(&thread_id, &text, agent.as_deref(), local_tools, |event| {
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

    // ---- recording ----

    #[cfg(feature = "voice")]
    fn recording_by(&self) -> Option<RecordedBy> {
        self.recording.as_ref().map(|(_, by)| *by)
    }

    #[cfg(not(feature = "voice"))]
    fn recording_by(&self) -> Option<RecordedBy> {
        None
    }

    #[cfg(feature = "voice")]
    fn start_recording(&mut self, by: RecordedBy) {
        if self.recording.is_some() {
            return;
        }
        self.stop_speaking.store(true, Ordering::Relaxed);
        self.stop_tools = Arc::new(AtomicBool::new(false));
        match crate::audio::Recording::start() {
            Ok(recording) => {
                self.recording = Some((recording, by));
                self.phase = Phase::Recording;
                self.error = None;
                self.status = Some(match by {
                    RecordedBy::Hotkey => "Listening… let go to send".to_string(),
                    RecordedBy::Button => "Listening… release to send".to_string(),
                });
            }
            Err(e) => self.error = Some(e),
        }
    }

    #[cfg(not(feature = "voice"))]
    fn start_recording(&mut self, _by: RecordedBy) {}

    /// Stop, transcribe what was said and send it.
    #[cfg(feature = "voice")]
    fn finish_recording(&mut self, ctx: &egui::Context) {
        let Some((recording, _)) = self.recording.take() else { return };
        self.phase = Phase::Transcribing;
        self.status = Some("Transcribing…".to_string());
        let (server, tx, ctx) = (self.server.clone(), self.tx.clone(), ctx.clone());
        let local = self.settings.transcriber == "voxtype";
        let cancelled = self.stop_tools.clone();
        thread::spawn(move || {
            let result = recording.finish().and_then(|wav| {
                if local {
                    crate::audio::voxtype(wav, &cancelled)
                } else {
                    server.transcribe(wav)
                }
            });
            let _ = tx.send(Msg::Transcribed(result));
            ctx.request_repaint();
        });
    }

    #[cfg(not(feature = "voice"))]
    fn finish_recording(&mut self, _ctx: &egui::Context) {}

    /// Drop the recording unsent (a tap, or the pad hidden mid-recording).
    fn cancel_recording(&mut self) {
        #[cfg(feature = "voice")]
        if self.recording.take().is_some() {
            self.phase = Phase::Idle;
            self.status = None;
        }
    }

    fn new_conversation(&mut self) {
        self.stop_speaking.store(true, Ordering::Relaxed);
        self.thread_id = uuid::Uuid::new_v4().to_string();
        self.lines.clear();
        self.has_rich_content = false;
        self.rich_items.clear();
        self.previews.clear();
        self.error = None;
        self.status = None;
        self.focus_input = true;
        self.close_sidebar();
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

    // ---- setup ----

    fn open_setup(&mut self, ctx: &egui::Context) {
        let hotkey = if self.hotkey_label.is_empty() {
            self.settings
                .hotkey
                .clone()
                .or_else(|| self.boot.as_ref().map(|b| b.hotkey.clone()))
                .unwrap_or_else(|| DEFAULT_HOTKEY.to_string())
        } else {
            self.hotkey_label.clone()
        };
        let suggested_speak = self.boot.as_ref().is_none_or(|b| b.speak_replies);
        self.setup = Some(Setup {
            server: self.settings.server.clone(),
            token: self.settings.token.clone().unwrap_or_default(),
            generation: 0,
            checking: false,
            probe: None,
            signing_in: None,
            auto_sign_in_server: None,
            hotkey,
            capturing: false,
            voice: self.settings.voice,
            transcriber: self.settings.transcriber.clone(),
            local_tools: self.settings.local_tools,
            speak_replies: self.settings.speak_replies.unwrap_or(suggested_speak),
            pet: None,
            pet_enabled: true,
            error: None,
            server_hint: None,
            token_open: None,
        });
        self.close_sidebar();
        self.view = View::Setup;
        ctx.send_viewport_cmd(ViewportCommand::MousePassthrough(false));
        self.place(ctx);
        ctx.send_viewport_cmd(ViewportCommand::Focus);
        self.probe(ctx);
    }

    /// Check the server the setup screen names: whether it answers, whether it offers sign-in,
    /// whether the person is signed in (or the token works), and their pets.
    fn probe(&mut self, ctx: &egui::Context) {
        // A new check outdates a sign-in in progress (its answer would be dropped as stale and the
        // screen would wait on it forever), so it is cancelled here, visibly.
        if self.setup.as_ref().is_some_and(|s| s.signing_in.is_some()) {
            eprintln!("ragbits-desktop: sign-in: cancelled by a new check of the server");
            self.sign_in_cancel.store(true, Ordering::SeqCst);
        }
        let Some(setup) = self.setup.as_mut() else { return };
        setup.signing_in = None;
        setup.generation += 1;
        setup.error = None;
        setup.server_hint = None;
        let token = Some(setup.token.trim().to_string()).filter(|t| !t.is_empty());
        let server = match config::checked_server(&setup.server, token.as_deref()) {
            Ok(server) => server,
            Err(e) => {
                setup.probe = None;
                setup.server_hint = Some(e);
                return;
            }
        };
        setup.server = server.clone();
        setup.checking = true;
        let (tx, ctx, generation) = (self.tx.clone(), ctx.clone(), setup.generation);
        thread::spawn(move || {
            let result = probe(&server, token);
            let _ = tx.send(Msg::Probed(generation, result));
            ctx.request_repaint();
        });
    }

    fn start_sign_in(&mut self, ctx: &egui::Context) {
        let Some(setup) = self.setup.as_mut() else { return };
        let Some(Ok(probe)) = &setup.probe else { return };
        let Some(metadata) = probe.metadata.clone() else { return };
        setup.auto_sign_in_server = None;
        setup.generation += 1;
        setup.error = None;
        setup.signing_in = Some(false);
        let server = setup.server.clone();
        let (tx, ctx, generation) = (self.tx.clone(), ctx.clone(), setup.generation);
        self.sign_in_cancel.store(true, Ordering::SeqCst);
        let cancelled = Arc::new(AtomicBool::new(false));
        self.sign_in_cancel = cancelled.clone();
        thread::spawn(move || {
            let result = crate::server::http_client().and_then(|http| {
                let previous = auth::load(&server);
                let pending = auth::begin(&http, &server, metadata, previous.as_ref())?;
                let _ = tx.send(Msg::SignInUrl(generation, pending.authorize_url.clone()));
                ctx.request_repaint();
                pending.finish(&http, &cancelled)
            });
            let _ = tx.send(Msg::SignedIn(generation, result));
            ctx.request_repaint();
        });
    }

    /// Save the setup screen's choices and start on them.
    fn finish_setup(&mut self, ctx: &egui::Context) {
        let Some(mut setup) = self.setup.take() else { return };
        let Some(Ok(probe)) = setup.probe.take() else {
            self.setup = Some(setup);
            return;
        };
        let token = Some(setup.token.trim().to_string()).filter(|t| !t.is_empty());
        let choices = Choices {
            server: setup.server.clone(),
            token: token.clone(),
            hotkey: setup.hotkey.clone(),
            voice: setup.voice,
            transcriber: setup.transcriber.clone(),
            local_tools: setup.local_tools,
            speak_replies: setup.speak_replies,
        };
        let path = self
            .settings
            .path
            .clone()
            .or_else(|| config::config_dir().map(|dir| dir.join("config.toml")));
        if let Some(path) = &path {
            if let Err(e) = config::save(path, &choices) {
                setup.error = Some(e);
                setup.probe = Some(Ok(probe));
                self.setup = Some(setup);
                return;
            }
        }
        self.settings.server = choices.server;
        self.settings.token = token;
        self.settings.hotkey = Some(choices.hotkey.clone());
        self.settings.voice = choices.voice;
        self.settings.speak_replies = Some(choices.speak_replies);
        self.settings.setup = false;
        self.settings.path = path;
        // Another server means another conversation.
        if probe.server.base() != self.server.base() {
            self.new_conversation();
        }
        self.server = probe.server.clone();
        self.bind_hotkey(&choices.hotkey);
        if let (Some(pets), Some(chosen)) = (&probe.pets, setup.pet.clone()) {
            if pets.selected != chosen || pets.enabled != setup.pet_enabled {
                let (server, tx, ctx, enabled) =
                    (self.server.clone(), self.tx.clone(), ctx.clone(), setup.pet_enabled);
                thread::spawn(move || {
                    let _ = tx.send(Msg::PetSaved(server.select_pet(&chosen, enabled).map(|_| ())));
                    ctx.request_repaint();
                });
            }
        }
        self.connect(ctx);
        // Once, so the person sees where it lives; from now on it waits for the hotkey.
        self.show_pad(ctx, true);
    }

    fn cancel_setup(&mut self, ctx: &egui::Context) {
        self.cancel_sign_in();
        self.setup = None;
        if !self.hotkey_label.is_empty() && self.bound.is_none() {
            let label = self.hotkey_label.clone();
            self.bind_hotkey(&label);
        }
        self.hide(ctx);
    }

    fn setup_ui(&mut self, ctx: &egui::Context, _frame: &eframe::Frame) {
        // Capture the hotkey from the next combination pressed.
        if self.setup.as_ref().is_some_and(|s| s.capturing) {
            let pressed = ctx.input(|i| {
                i.events.iter().find_map(|event| match event {
                    egui::Event::Key { key, pressed: true, modifiers, .. } => {
                        Some((*key, *modifiers))
                    }
                    _ => None,
                })
            });
            if let Some((key, modifiers)) = pressed {
                let restore = self.hotkey_label.clone();
                let setup = self.setup.as_mut().expect("setup");
                if key == Key::Escape {
                    setup.capturing = false;
                } else if let Some(spec) = hotkey::from_egui(modifiers, key) {
                    setup.hotkey = spec;
                    setup.capturing = false;
                }
                if !setup.capturing && !restore.is_empty() {
                    self.bind_hotkey(&restore);
                }
            }
        } else if ctx.input(|i| i.key_pressed(Key::Escape))
            && self.setup.as_ref().is_some_and(|s| s.signing_in.is_none())
            && !self.first_start()
        {
            self.cancel_setup(ctx);
            return;
        }

        let screen = ctx.screen_rect();
        ctx.layer_painter(egui::LayerId::background()).rect(
            screen.shrink(0.5),
            12.0,
            theme::BG,
            stroke(1.0, theme::SURFACE),
        );
        egui::TopBottomPanel::top("setup-header")
            .frame(egui::Frame::none().inner_margin(Margin {
                left: 24.0,
                right: 16.0,
                top: 14.0,
                bottom: 12.0,
            }))
            .show_separator_line(false)
            .show(ctx, |ui| self.setup_header(ui, ctx));
        egui::TopBottomPanel::bottom("setup-footer")
            .frame(egui::Frame::none().inner_margin(Margin::symmetric(24.0, 16.0)))
            .show_separator_line(false)
            .show(ctx, |ui| {
                let top = ui.max_rect().top() - 16.0;
                ui.painter().hline(screen.x_range().shrink(1.0), top, stroke(1.0, theme::SURFACE));
                self.setup_footer(ui, ctx);
            });
        egui::CentralPanel::default()
            .frame(egui::Frame::none().inner_margin(Margin::symmetric(24.0, 0.0)))
            .show(ctx, |ui| {
                egui::ScrollArea::vertical().show(ui, |ui| self.setup_form(ui, ctx));
            });
        ctx.request_repaint_after(Duration::from_millis(100));
    }

    /// No settings file yet: the setup screen cannot be closed without saving, only quit.
    fn first_start(&self) -> bool {
        !self.settings.path.as_ref().is_some_and(|path| path.exists())
    }

    fn cancel_sign_in(&mut self) {
        self.sign_in_cancel.store(true, Ordering::SeqCst);
        if let Some(setup) = self.setup.as_mut() {
            setup.signing_in = None;
            setup.auto_sign_in_server = None;
            setup.generation += 1;
        }
    }

    /// The figure that will sit in the corner, the title, Quit and — once there are settings to
    /// go back to — closing without saving.
    fn setup_header(&mut self, ui: &mut egui::Ui, ctx: &egui::Context) {
        let figure = match self.setup.as_ref() {
            Some(setup) if setup.pet_enabled => {
                setup.pet.as_deref().and_then(Pet::from_id).map_or(self.figure, Figure::Pet)
            }
            Some(_) => Figure::Symbol,
            None => self.figure,
        };
        let mut cancel = false;
        ui.horizontal(|ui| {
            ui.spacing_mut().item_spacing.x = 4.0;
            let (rect, _) = ui.allocate_exact_size(Vec2::splat(LOGO), Sense::hover());
            figure::paint_figure(
                ui.painter(),
                rect,
                figure,
                Mood::Idle,
                self.started.elapsed().as_secs_f32(),
                self.symbol.as_ref(),
            );
            ui.add_space(4.0);
            ui.label(theme::text("ragbits desktop", Weight::SemiBold, 18.0, theme::TEXT));
            ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                if !self.first_start()
                    && theme::icon_button(ui, icon::MINUS, "Close without saving (Esc)").clicked()
                {
                    cancel = true;
                }
                if theme::button(ui, "Quit", Look::ghost(), true)
                    .on_hover_text("Quit ragbits desktop")
                    .clicked()
                {
                    ctx.send_viewport_cmd(ViewportCommand::Close);
                }
            });
        });
        ui.horizontal(|ui| {
            ui.add_space(LOGO + 8.0);
            ui.label(theme::text(
                "Your project's agent, one hotkey away. Set it up once.",
                Weight::Light,
                13.0,
                theme::MUTED,
            ));
        });
        if cancel {
            self.cancel_setup(ctx);
        }
    }

    /// What saving does, or why it cannot, and Save and start.
    fn setup_footer(&mut self, ui: &mut egui::Ui, ctx: &egui::Context) {
        let Some(setup) = self.setup.as_ref() else { return };
        let connected = matches!(&setup.probe, Some(Ok(p)) if p.boot.is_ok());
        let ready = connected && !setup.checking && !setup.capturing;
        let mut save = false;
        ui.horizontal(|ui| {
            ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                let look = Look::primary().height(40.0).pill().sized(14.0);
                let pad = Look { pad: 20.0, ..look };
                save = theme::button(ui, "Save and start", pad, ready)
                    .on_disabled_hover_text("Connect to the server first")
                    .clicked();
                ui.add_space(8.0);
                ui.with_layout(Layout::left_to_right(Align::Center), |ui| match &setup.error {
                    Some(error) => {
                        theme::notice(ui, icon::WARNING_CIRCLE, error, theme::WARN);
                    }
                    None => {
                        ui.add(
                            egui::Label::new(theme::text(
                                "Your pet stays in the corner; click it or press the hotkey.",
                                Weight::Light,
                                12.0,
                                theme::MUTED,
                            ))
                            .wrap(),
                        );
                    }
                });
            });
        });
        if save {
            self.finish_setup(ctx);
        }
    }

    fn setup_form(&mut self, ui: &mut egui::Ui, ctx: &egui::Context) {
        let bound_label = self.hotkey_label.clone();
        let mut capture: Option<bool> = None;
        let (mut connect, mut sign_in, mut sign_out) = (false, false, false);
        let t = self.started.elapsed().as_secs_f32();
        let symbol = self.symbol.clone();
        let Some(setup) = self.setup.as_mut() else { return };
        let connected = matches!(&setup.probe, Some(Ok(p)) if p.boot.is_ok());
        let signed_in = matches!(&setup.probe, Some(Ok(p)) if p.server.signed_in());

        // 1. The server.
        setting_row(ui, "Server", 8.0, |ui| {
            ui.horizontal(|ui| {
                let connect_width = 84.0;
                let width = (ui.available_width() - connect_width - 8.0).max(0.0);
                let entered = ui
                    .allocate_ui(Vec2::new(width, 36.0), |ui| {
                        ui.set_width(width);
                        let edit = egui::TextEdit::singleline(&mut setup.server)
                            .hint_text("https://assistant.example.com");
                        let field = theme::field(ui, edit, egui::Id::new("setup-server"), 36.0);
                        field.lost_focus() && ui.input(|i| i.key_pressed(Key::Enter))
                    })
                    .inner;
                if theme::button(ui, "Connect", Look::outline(), !setup.checking).clicked()
                    || entered
                {
                    connect = true;
                }
            });
            if let Some(hint) = &setup.server_hint {
                theme::notice(ui, icon::WARNING_CIRCLE, hint, theme::WARN);
            }
            match &setup.probe {
                _ if setup.checking => {
                    theme::notice(ui, icon::CIRCLE_NOTCH, "Checking…", theme::MUTED);
                }
                None => {}
                Some(Err(e)) => unreachable_box(ui, e),
                Some(Ok(p)) => match &p.boot {
                    Ok(boot) => {
                        let text = format!("Connected to {}", boot.title);
                        theme::notice(ui, icon::CHECK_CIRCLE, &text, theme::OK);
                    }
                    Err(CallError::Unreachable(e)) => unreachable_box(ui, e),
                    Err(CallError::Refused(_)) if !signed_in && p.metadata.is_some() => {
                        let text = "This server needs you to sign in.";
                        theme::notice(ui, icon::LOCK_SIMPLE, text, theme::WARN);
                    }
                    Err(CallError::Refused(e)) => {
                        theme::notice(ui, icon::WARNING_CIRCLE, e, theme::WARN);
                    }
                },
            }
        });

        // 2. The account.
        if let Some(Ok(p)) = &setup.probe {
            let account = p.boot.as_ref().ok().and_then(|b| b.account.clone());
            setting_row(ui, "Account", 6.0, |ui| {
                if signed_in {
                    ui.horizontal(|ui| {
                        ui.spacing_mut().item_spacing.x = 10.0;
                        avatar(ui, account.as_deref());
                        let mut job = egui::text::LayoutJob::default();
                        let state = if connected { "Signed in" } else { "Signed in, but refused" };
                        append(&mut job, state, Weight::Regular, theme::TEXT);
                        if let Some(account) = &account {
                            append(&mut job, &format!(" · {account}"), Weight::Light, theme::MUTED);
                        }
                        ui.label(job);
                        ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                            if theme::button(ui, "Sign out", Look::ghost(), true).clicked() {
                                sign_out = true;
                            }
                        });
                    });
                } else if p.metadata.is_some() {
                    ui.horizontal(|ui| {
                        ui.spacing_mut().item_spacing.x = 12.0;
                        let label = format!("Sign in {}", icon::ARROW_UP_RIGHT);
                        if theme::button(ui, &label, Look::primary(), setup.signing_in.is_none())
                            .on_hover_text(
                                "Sign in with the server's own page and allow ragbits desktop",
                            )
                            .clicked()
                        {
                            sign_in = true;
                        }
                        if setup.signing_in.is_some() {
                            spinner_line(ui, "Finish signing in in your browser…", t);
                        }
                    });
                    if connected && setup.token.trim().is_empty() {
                        let text = "This server lets you in without signing in.";
                        ui.label(theme::text(text, Weight::Light, 12.0, theme::MUTED));
                    }
                } else if connected && setup.token.trim().is_empty() {
                    let text = "This server needs no sign-in.";
                    ui.label(theme::text(text, Weight::Light, 13.0, theme::MUTED));
                }
                if !signed_in {
                    let open = *setup.token_open.get_or_insert(
                        !setup.token.is_empty() || (p.metadata.is_none() && !connected),
                    );
                    let caret = if open { icon::CARET_DOWN } else { icon::CARET_RIGHT };
                    let disclosure = ui
                        .add(
                            egui::Label::new(theme::text(
                                format!("{caret}  Use a token instead"),
                                Weight::Regular,
                                13.0,
                                theme::SOFT,
                            ))
                            .sense(Sense::click()),
                        )
                        .on_hover_cursor(egui::CursorIcon::PointingHand);
                    if disclosure.clicked() {
                        setup.token_open = Some(!open);
                    }
                    if open {
                        ui.horizontal(|ui| {
                            ui.add_space(14.0);
                            ui.vertical(|ui| {
                                ui.label(theme::text(
                                    "An embed token or a service account key your administrator gave you.",
                                    Weight::Light,
                                    12.0,
                                    theme::MUTED,
                                ));
                                ui.horizontal(|ui| {
                                    let width = (ui.available_width() - 72.0 - 8.0).max(0.0);
                                    ui.allocate_ui(Vec2::new(width, 36.0), |ui| {
                                        ui.set_width(width);
                                        let edit = egui::TextEdit::singleline(&mut setup.token)
                                            .password(true);
                                        theme::field(ui, edit, egui::Id::new("setup-token"), 36.0);
                                    });
                                    if theme::button(ui, "Check", Look::outline(), true).clicked() {
                                        connect = true;
                                    }
                                });
                            });
                        });
                    }
                }
            });
        }

        // 3. The hotkey.
        let voice_offered = matches!(
            &setup.probe,
            Some(Ok(Probe { boot: Ok(b), .. })) if b.voice.enabled && b.voice.transcribe
        ) && cfg!(feature = "voice");
        setting_row(ui, "Hotkey", 6.0, |ui| {
            if setup.capturing {
                ui.horizontal(|ui| {
                    let width = (ui.available_width() - 70.0).max(0.0);
                    let (rect, _) = ui.allocate_exact_size(Vec2::new(width, 32.0), Sense::hover());
                    ui.painter().rect_filled(rect, 8.0, theme::blue_tint());
                    dashed_rect(ui.painter(), rect.shrink(0.5), theme::BLUE);
                    ui.painter().text(
                        rect.left_center() + Vec2::new(12.0, 0.0),
                        egui::Align2::LEFT_CENTER,
                        format!("{}  Press the keys…", icon::KEYBOARD),
                        theme::font(Weight::Regular, 13.0),
                        theme::TEXT,
                    );
                    if theme::button(ui, "Cancel", Look::ghost().height(32.0), true).clicked() {
                        setup.capturing = false;
                        capture = Some(false);
                    }
                });
            } else {
                ui.horizontal(|ui| {
                    ui.spacing_mut().item_spacing.x = 6.0;
                    for key in setup.hotkey.split('+').map(str::trim).filter(|k| !k.is_empty()) {
                        theme::keycap(ui, key);
                    }
                    ui.add_space(6.0);
                    if theme::button(ui, "Change", Look::ghost(), true).clicked() {
                        setup.capturing = true;
                        capture = Some(true);
                    }
                });
            }
            let hint = if voice_offered && setup.voice {
                "Hold it to talk, tap it to type. Tap again (or Esc) to hide."
            } else {
                "Tap it to type. Tap again (or Esc) to hide."
            };
            ui.label(theme::text(hint, Weight::Light, 12.0, theme::MUTED));
        });

        // 4. Where speech becomes text.
        setting_row(ui, "Transcription", 7.0, |ui| {
            theme::segmented(
                ui,
                &mut setup.transcriber,
                &[("server", "Server provider"), ("voxtype", "VoxType (on this computer)")],
            );
        });

        // 5. What the agent may do on this computer.
        setting_row(ui, "Device access", 0.0, |ui| {
            ui.horizontal_top(|ui| {
                let width = (ui.available_width() - 34.0 - 12.0).max(0.0);
                ui.allocate_ui_with_layout(
                    Vec2::new(width, 0.0),
                    Layout::top_down(Align::Min),
                    |ui| {
                        ui.set_width(width);
                        ui.spacing_mut().item_spacing.y = 4.0;
                        ui.label(theme::text(
                            "Allow requests for screenshots and local commands",
                            Weight::Regular,
                            13.0,
                            theme::TEXT,
                        ));
                        ui.add(
                            egui::Label::new(theme::text(
                                "Each device action asks for approval here. Commands run as your desktop user.",
                                Weight::Light,
                                12.0,
                                theme::MUTED,
                            ))
                            .wrap(),
                        );
                    },
                );
                ui.add_space(4.0);
                theme::toggle(ui, &mut setup.local_tools, true);
            });
        });

        // 6. The pet.
        if let Some(Ok(Probe { pets: Some(pets), .. })) = &setup.probe {
            setting_row(ui, "Pet", 0.0, |ui| {
                ui.horizontal_wrapped(|ui| {
                    ui.spacing_mut().item_spacing = Vec2::new(10.0, 10.0);
                    for pet in pets.pets.iter().filter(|p| p.unlocked) {
                        let chosen =
                            setup.pet_enabled && setup.pet.as_deref() == Some(pet.id.as_str());
                        let shown = Pet::from_id(&pet.id).map_or(Figure::Symbol, Figure::Pet);
                        let mood = if chosen { Mood::Speaking } else { Mood::Idle };
                        let clicked = pet_card(ui, &pet.name, chosen, |painter, rect| {
                            figure::paint_figure(painter, rect, shown, mood, t, symbol.as_ref());
                        });
                        if clicked {
                            setup.pet = Some(pet.id.clone());
                            setup.pet_enabled = true;
                        }
                    }
                    let clicked = pet_card(ui, "None", !setup.pet_enabled, |painter, rect| {
                        let center = rect.center() + Vec2::new(0.0, 2.0);
                        painter.circle_filled(center, 20.0, theme::BLUE);
                        painter.text(
                            center,
                            egui::Align2::CENTER_CENTER,
                            icon::CHAT_DOTS,
                            theme::font(Weight::Regular, 22.0),
                            theme::TEXT,
                        );
                    });
                    if clicked {
                        setup.pet_enabled = false;
                    }
                });
                ui.label(theme::text(
                    "The same pet as in the web chat; you earn more by using it.",
                    Weight::Light,
                    12.0,
                    theme::MUTED,
                ));
            });
        }

        // 7. Voice.
        if let Some(Ok(Probe { boot: Ok(boot), .. })) = &setup.probe {
            setting_row(ui, "Voice", 0.0, |ui| {
                let quiet = |ui: &mut egui::Ui, text: &str| {
                    ui.add(
                        egui::Label::new(theme::text(text, Weight::Light, 13.0, theme::MUTED))
                            .wrap(),
                    );
                };
                if !cfg!(feature = "voice") {
                    quiet(ui, "This build of the app is text only.");
                } else if !boot.voice.enabled && setup.transcriber != "voxtype" {
                    quiet(
                        ui,
                        "Select VoxType for local transcription, or configure a server voice provider.",
                    );
                } else {
                    if boot.voice.transcribe || setup.transcriber == "voxtype" {
                        switch_line(ui, "Hold the hotkey to talk", &mut setup.voice, true);
                    }
                    if boot.voice.speak {
                        let enabled = setup.voice;
                        switch_line(ui, "Read replies aloud", &mut setup.speak_replies, enabled);
                    }
                }
            });
        }
        ui.add_space(8.0);

        // The current hotkey is let go while a new one is pressed, or its grab would swallow it.
        match capture {
            Some(true) => self.unbind_hotkey(),
            Some(false) if !bound_label.is_empty() => self.bind_hotkey(&bound_label),
            _ => {}
        }
        if connect {
            self.probe(ctx);
        }
        if sign_in {
            self.start_sign_in(ctx);
        }
        if sign_out {
            auth::forget();
            self.probe(ctx);
        }
    }

    // ---- the pad ----

    /// The card above the pet. `compact` — while the conversation panel is open — is only what
    /// needs an answer (a desktop action, an error) and the message box.
    fn card(&mut self, ui: &mut egui::Ui, ctx: &egui::Context, compact: bool, width: f32) {
        // Laid out at last frame's height, so it sits right in a bottom-up or sideways column
        // too; the window is sized from the same measure.
        let size = Vec2::new(width, self.card_height);
        let rendered = ui
            .allocate_ui_with_layout(size, Layout::top_down(Align::Min), |ui| {
                egui::Frame::none()
                    .fill(theme::BG)
                    .stroke(stroke(1.0, theme::SURFACE))
                    .rounding(12.0)
                    .shadow(theme::card_shadow())
                    .inner_margin(if compact { Margin::same(8.0) } else { Margin::ZERO })
                    .show(ui, |ui| {
                        ui.set_width((width - if compact { 18.0 } else { 2.0 }).max(0.0));
                        self.card_inside(ui, ctx, compact);
                    })
                    .response
                    .rect
            })
            .inner;
        if (rendered.height() - self.card_height).abs() > 0.5 {
            self.card_height = rendered.height();
            ctx.request_repaint();
        }
    }

    fn card_inside(&mut self, ui: &mut egui::Ui, ctx: &egui::Context, compact: bool) {
        ui.spacing_mut().item_spacing.y = 0.0;
        if !compact {
            self.card_header(ui, ctx);
        }
        let body = if compact {
            Margin { left: 4.0, right: 4.0, top: 4.0, bottom: 4.0 }
        } else {
            Margin { left: 16.0, right: 16.0, top: 2.0, bottom: 12.0 }
        };
        // With nothing to say the message box follows the header directly.
        if self.has_body(compact) {
            egui::Frame::none().inner_margin(body).show(ui, |ui| {
                ui.spacing_mut().item_spacing.y = 8.0;
                ui.set_width(ui.available_width());
                self.card_body(ui, compact);
            });
        }
        let pad = if compact {
            Margin::ZERO
        } else {
            Margin { left: 10.0, right: 10.0, top: 0.0, bottom: 10.0 }
        };
        egui::Frame::none().inner_margin(pad).show(ui, |ui| self.message_box(ui, ctx));
    }

    fn card_header(&mut self, ui: &mut egui::Ui, ctx: &egui::Context) {
        let title = self.boot.as_ref().map_or_else(|| "ragbits".to_string(), |b| b.title.clone());
        egui::Frame::none()
            .inner_margin(Margin { left: 16.0, right: 10.0, top: 10.0, bottom: 6.0 })
            .show(ui, |ui| {
                ui.horizontal(|ui| {
                    ui.spacing_mut().item_spacing.x = 4.0;
                    ui.label(theme::text(title, Weight::SemiBold, 13.0, theme::TEXT));
                    ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                        if theme::icon_button(ui, icon::X, "Hide (Esc)").clicked() {
                            self.hide(ctx);
                        }
                        if theme::icon_button(ui, icon::GEAR_SIX, "Settings").clicked()
                            && !self.busy()
                        {
                            self.open_setup(ctx);
                        }
                        if theme::icon_button(ui, icon::SIDEBAR_SIMPLE, "Open conversation")
                            .clicked()
                        {
                            self.open_sidebar();
                        }
                        if theme::icon_button(ui, icon::NOTE_PENCIL, "New conversation").clicked()
                            && !self.busy()
                        {
                            self.new_conversation();
                        }
                    });
                });
            });
    }

    /// Whether [`Self::card_body`] has anything to show.
    fn has_body(&self, compact: bool) -> bool {
        self.local_request.is_some()
            || self.busy()
            || (!compact && self.lines.last().is_some_and(|line| !line.mine))
            || self.phase == Phase::Recording
            || self.status.is_some()
            || self.error.is_some()
    }

    /// Between the header and the message box: what the agent is doing or said, a desktop action
    /// to answer, an error.
    fn card_body(&mut self, ui: &mut egui::Ui, compact: bool) {
        let t = self.started.elapsed().as_secs_f32();
        if self.local_request.is_some() {
            self.approval(ui);
        }
        let reply = self.lines.last().filter(|line| !line.mine).map(|line| line.text.clone());
        let asked = self.lines.iter().rev().find(|line| line.mine).map(|line| line.text.clone());
        let streaming = self.phase == Phase::Thinking
            && reply.is_some()
            && self.lines.len() >= 2
            && self.lines[self.lines.len() - 2].mine;
        if !compact {
            if self.busy() {
                if let Some(asked) = &asked {
                    ui.add(
                        egui::Label::new(theme::text(asked, Weight::Light, 13.0, theme::MUTED))
                            .wrap(),
                    );
                }
                if let (true, Some(reply)) = (streaming, &reply) {
                    egui::ScrollArea::vertical()
                        .max_height(200.0)
                        .stick_to_bottom(true)
                        .show(ui, |ui| streaming_text(ui, reply, t));
                } else {
                    self.working(ui, t);
                }
            } else if let Some(reply) = &reply {
                let rich = crate::sidebar::needs_sidebar(reply);
                if rich {
                    let summary = crate::sidebar::summary(reply);
                    ui.label(theme::text(summary, Weight::Light, 13.0, theme::MUTED));
                } else {
                    egui::ScrollArea::vertical().max_height(200.0).show(ui, |ui| {
                        crate::sidebar::markdown(ui, &mut self.markdown_cache, reply);
                    });
                }
                if (rich || self.has_rich_content) && rich_link(ui).clicked() {
                    self.open_sidebar();
                }
            }
        } else if self.busy() {
            self.working(ui, t);
        }
        if self.phase == Phase::Recording {
            let text = self.status.clone().unwrap_or_else(|| "Listening…".into());
            theme::notice(ui, icon::MICROPHONE, &text, theme::BLUE);
        } else if let Some(status) = self.status.clone().filter(|_| !self.busy()) {
            ui.add(egui::Label::new(theme::text(status, Weight::Light, 13.0, theme::MUTED)).wrap());
        }
        if let Some(error) = self.error.clone() {
            theme::notice(ui, icon::WARNING_CIRCLE, &error, theme::WARN);
        }
    }

    /// Thinking — or what the agent is doing — and Stop.
    fn working(&mut self, ui: &mut egui::Ui, t: f32) {
        ui.horizontal(|ui| {
            ui.spacing_mut().item_spacing.x = 10.0;
            theme::thinking_dots(ui, t);
            let doing = self.status.clone().unwrap_or_else(|| "Thinking".into());
            ui.label(theme::text(doing, Weight::Regular, 13.0, theme::SOFT));
            ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                let look = Look {
                    stroke: theme::LINE,
                    color: theme::TEXT,
                    height: 26.0,
                    size: 12.0,
                    lead: 14.0,
                    ..Look::ghost()
                }
                .pill();
                let stop = theme::button(ui, "Stop", look, true);
                // A filled square: Phosphor Light's stop is an outline.
                let square = egui::Rect::from_center_size(
                    stop.rect.left_center() + Vec2::new(look.pad + 4.0, 0.0),
                    Vec2::splat(8.0),
                );
                ui.painter().rect_filled(square, 1.5, theme::TEXT);
                if stop.clicked() {
                    self.cancel_turn();
                }
            });
        });
    }

    /// A desktop action waiting for the person's answer.
    fn approval(&mut self, ui: &mut egui::Ui) {
        let Some((request, _)) = self.local_request.as_ref() else { return };
        let screenshot = request["name"] == "screenshot";
        let command = request
            .pointer("/arguments/command")
            .and_then(serde_json::Value::as_str)
            .map(str::to_string);
        let cwd = request
            .pointer("/arguments/cwd")
            .and_then(serde_json::Value::as_str)
            .map(str::to_string);
        let (glyph, question) = if screenshot {
            (icon::MONITOR, "Share a screenshot with the agent?")
        } else {
            (icon::TERMINAL_WINDOW, "Run this command on your computer?")
        };
        theme::notice(ui, glyph, question, theme::TEXT);
        if let Some(command) = command {
            egui::Frame::none()
                .fill(theme::SURFACE)
                .rounding(8.0)
                .inner_margin(Margin::symmetric(10.0, 8.0))
                .show(ui, |ui| {
                    ui.set_width(ui.available_width());
                    egui::ScrollArea::vertical().max_height(110.0).show(ui, |ui| {
                        ui.add(
                            egui::Label::new(theme::text(command, Weight::Mono, 12.0, theme::TEXT))
                                .wrap()
                                .selectable(true),
                        );
                    });
                });
        }
        if let Some(cwd) = cwd {
            ui.label(theme::text(format!("Folder: {cwd}"), Weight::Light, 12.0, theme::MUTED));
        }
        let mut answer = None;
        ui.horizontal(|ui| {
            if theme::button(ui, "Allow once", Look::primary(), true).clicked() {
                answer = Some(true);
            }
            if theme::button(ui, "Decline", Look::outline().height(32.0), true).clicked() {
                answer = Some(false);
            }
        });
        if let Some(answer) = answer {
            if let Some((_, response)) = self.local_request.take() {
                let _ = response.send(answer);
            }
        }
    }

    /// The message box: the text, the microphone where voice is on, and send.
    fn message_box(&mut self, ui: &mut egui::Ui, ctx: &egui::Context) {
        let (voice_in, busy, phase) = (self.voice_in(), self.busy(), self.phase);
        let input_id = egui::Id::new("desktop-message-input");
        let focused = ui.memory(|m| m.has_focus(input_id));
        let typed = !self.input.trim().is_empty();
        egui::Frame::none()
            .fill(theme::SURFACE)
            .stroke(stroke(1.0, if focused { theme::BLUE } else { theme::LINE }))
            .rounding(10.0)
            .inner_margin(Margin { left: 12.0, right: 4.0, top: 4.0, bottom: 4.0 })
            .show(ui, |ui| {
                ui.horizontal(|ui| {
                    ui.spacing_mut().item_spacing.x = 6.0;
                    let mic_width = if voice_in { 30.0 } else { 0.0 };
                    if self.focus_input
                        && !busy
                        && phase != Phase::Recording
                        && ctx.input(|i| i.focused)
                    {
                        // Set focus before the widget consumes this frame's keys. OS focus
                        // arrives asynchronously after the global hotkey reveals the window.
                        ui.memory_mut(|memory| memory.request_focus(input_id));
                        self.focus_input = false;
                    }
                    let hint = if voice_in {
                        "Type, or hold the microphone to speak"
                    } else {
                        "Type a message"
                    };
                    let edit = egui::TextEdit::singleline(&mut self.input)
                        .id(input_id)
                        .frame(false)
                        .font(theme::font(Weight::Regular, 14.0))
                        .text_color(theme::TEXT)
                        .hint_text(theme::text(hint, Weight::Regular, 14.0, theme::MUTED))
                        .vertical_align(Align::Center)
                        .min_size(Vec2::new(0.0, 30.0))
                        .desired_width((ui.available_width() - 36.0 - mic_width).max(0.0));
                    let field = ui.add_enabled(!busy && phase != Phase::Recording, edit);
                    let submitted = field.lost_focus() && ui.input(|i| i.key_pressed(Key::Enter));
                    if voice_in {
                        let recording = self.phase == Phase::Recording;
                        let (rect, mic) =
                            ui.allocate_exact_size(Vec2::splat(30.0), Sense::click_and_drag());
                        let usable =
                            matches!(self.phase, Phase::Idle | Phase::Recording | Phase::Speaking);
                        let color = if recording {
                            theme::BLUE
                        } else if usable && mic.hovered() {
                            theme::TEXT
                        } else {
                            theme::MUTED
                        };
                        ui.painter().text(
                            rect.center(),
                            egui::Align2::CENTER_CENTER,
                            icon::MICROPHONE,
                            theme::font(Weight::Regular, 18.0),
                            color,
                        );
                        let holding =
                            usable && mic.on_hover_text("Hold to talk").is_pointer_button_down_on();
                        if holding && self.recording_by().is_none() && !self.busy() {
                            self.start_recording(RecordedBy::Button);
                        } else if !holding && self.recording_by() == Some(RecordedBy::Button) {
                            self.finish_recording(ctx);
                        }
                    }
                    let ready = typed && !self.busy();
                    let (rect, send) = ui.allocate_exact_size(
                        Vec2::splat(30.0),
                        if ready { Sense::click() } else { Sense::hover() },
                    );
                    let fill = match (ready, send.hovered()) {
                        (true, true) => theme::BLUE_DARK,
                        (true, false) => theme::BLUE,
                        _ => theme::LINE,
                    };
                    ui.painter().rect_filled(rect, 8.0, fill);
                    ui.painter().text(
                        rect.center(),
                        egui::Align2::CENTER_CENTER,
                        icon::ARROW_UP,
                        theme::font(Weight::Regular, 16.0),
                        theme::TEXT,
                    );
                    let send = send.on_hover_text("Send (Enter)");
                    if (submitted || send.clicked()) && ready {
                        let text = std::mem::take(&mut self.input);
                        self.send(ctx, text);
                        self.focus_input = true;
                    }
                });
            });
    }

    /// The conversation panel: every message, user's on the right in a bubble, the agent's as
    /// rendered Markdown, then content the reply carried.
    fn conversation_panel(&mut self, ui: &mut egui::Ui, ctx: &egui::Context) {
        let mut save_requests = Vec::new();
        let title =
            self.boot.as_ref().map_or_else(|| "Conversation".to_string(), |b| b.title.clone());
        let t = self.started.elapsed().as_secs_f32();
        egui::Frame::none()
            .fill(theme::BG)
            .stroke(stroke(1.0, theme::SURFACE))
            .rounding(12.0)
            .shadow(theme::card_shadow())
            .show(ui, |ui| {
                ui.set_width(ui.available_width());
                ui.set_height(ui.available_height());
                ui.spacing_mut().item_spacing.y = 0.0;
                let header = egui::Frame::none()
                    .inner_margin(Margin { left: 16.0, right: 10.0, top: 12.0, bottom: 12.0 })
                    .show(ui, |ui| {
                        ui.horizontal(|ui| {
                            ui.spacing_mut().item_spacing.x = 4.0;
                            ui.label(theme::text(&title, Weight::SemiBold, 14.0, theme::TEXT));
                            ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                                if theme::icon_button(ui, icon::X, "Close the conversation")
                                    .clicked()
                                {
                                    self.close_sidebar();
                                }
                                if self.web_channel {
                                    let label = format!("Open in browser {}", icon::ARROW_UP_RIGHT);
                                    if theme::button(ui, &label, Look::ghost(), true).clicked() {
                                        let url = self.server.conversation_url(&self.thread_id);
                                        if let Err(e) = auth::open_in_browser(&url) {
                                            self.error = Some(e);
                                        }
                                    }
                                }
                            });
                        });
                    });
                let rect = header.response.rect;
                ui.painter().hline(rect.x_range(), rect.bottom(), stroke(1.0, theme::SURFACE));
                egui::ScrollArea::vertical()
                    .stick_to_bottom(true)
                    .auto_shrink([false, false])
                    .show(ui, |ui| {
                        egui::Frame::none().inner_margin(16.0).show(ui, |ui| {
                            ui.set_width(ui.available_width());
                            ui.spacing_mut().item_spacing.y = 14.0;
                            if self.lines.is_empty() {
                                ui.label(theme::text(
                                    "Nothing here yet — ask something below.",
                                    Weight::Light,
                                    14.0,
                                    theme::MUTED,
                                ));
                            }
                            let streaming = self.phase == Phase::Thinking;
                            let count = self.lines.len();
                            for (index, line) in self.lines.iter().enumerate() {
                                if line.mine {
                                    bubble(ui, &line.text);
                                } else if streaming && index + 1 == count {
                                    streaming_text(ui, &line.text, t);
                                } else {
                                    crate::sidebar::markdown(
                                        ui,
                                        &mut self.markdown_cache,
                                        &line.text,
                                    );
                                }
                            }
                            if self.busy() && self.lines.last().is_some_and(|l| l.mine) {
                                ui.horizontal(|ui| {
                                    ui.spacing_mut().item_spacing.x = 10.0;
                                    theme::thinking_dots(ui, t);
                                    let doing =
                                        self.status.clone().unwrap_or_else(|| "Thinking".into());
                                    ui.label(theme::text(
                                        doing,
                                        Weight::Regular,
                                        13.0,
                                        theme::SOFT,
                                    ));
                                });
                            }
                            for item in &self.rich_items {
                                egui::Frame::none()
                                    .stroke(stroke(1.0, theme::SURFACE))
                                    .rounding(8.0)
                                    .inner_margin(12.0)
                                    .show(ui, |ui| {
                                        ui.set_width(ui.available_width());
                                        ui.spacing_mut().item_spacing.y = 8.0;
                                        let title = item
                                            .get("name")
                                            .or_else(|| item.get("title"))
                                            .and_then(serde_json::Value::as_str);
                                        ui.label(theme::text(
                                            title.unwrap_or("Content from your assistant"),
                                            Weight::SemiBold,
                                            13.0,
                                            theme::TEXT,
                                        ));
                                        if let Some(text) = item
                                            .get("description")
                                            .or_else(|| item.get("text"))
                                            .and_then(serde_json::Value::as_str)
                                        {
                                            crate::sidebar::markdown(
                                                ui,
                                                &mut self.markdown_cache,
                                                text,
                                            );
                                        }
                                        if let Some(kind) =
                                            item.get("mimeType").and_then(serde_json::Value::as_str)
                                        {
                                            ui.label(theme::text(
                                                kind,
                                                Weight::Mono,
                                                11.0,
                                                theme::MUTED,
                                            ));
                                        }
                                        if let Some(id) = crate::sidebar::blob_id(item) {
                                            if let Some(preview) = self.previews.get(&id) {
                                                preview.show(ui);
                                            }
                                            let label = format!(
                                                "{} Save to Downloads",
                                                icon::DOWNLOAD_SIMPLE
                                            );
                                            let look = Look::outline().height(32.0);
                                            if theme::button(ui, &label, look, true).clicked() {
                                                save_requests.push((
                                                    id,
                                                    title.unwrap_or("artifact").to_string(),
                                                ));
                                            }
                                        }
                                    });
                            }
                            if (self.rich_turn || self.has_rich_content) && self.web_channel {
                                ui.horizontal_wrapped(|ui| {
                                    ui.label(theme::text(
                                        "More content is available in the web conversation.",
                                        Weight::Light,
                                        13.0,
                                        theme::MUTED,
                                    ));
                                    ui.hyperlink_to(
                                        "View content and respond",
                                        self.server.conversation_url(&self.thread_id),
                                    );
                                });
                            }
                        });
                    });
            });
        for (id, name) in save_requests {
            self.save_artifact(ctx, id, name);
        }
    }

    fn pad_ui(&mut self, ctx: &egui::Context, _frame: &eframe::Frame) {
        if ctx.input(|i| i.key_pressed(Key::Escape)) {
            self.hide(ctx);
            return;
        }
        let t = self.started.elapsed().as_secs_f32();
        let room = Margin { left: SHADOW_ROOM, right: 0.0, top: SHADOW_ROOM, bottom: 0.0 };
        if self.sidebar_open {
            // The message box sits left of the pet, the panel above both.
            egui::TopBottomPanel::bottom("pad-bottom")
                .frame(
                    egui::Frame::none().inner_margin(Margin { left: SHADOW_ROOM, ..Margin::ZERO }),
                )
                .show_separator_line(false)
                .show(ctx, |ui| {
                    ui.with_layout(Layout::right_to_left(Align::Max), |ui| {
                        ui.spacing_mut().item_spacing.x = 2.0;
                        self.pet(ui, ctx, t);
                        self.card(ui, ctx, true, SIDEBAR_WIDTH - PET.x - 2.0);
                    });
                });
            egui::CentralPanel::default()
                .frame(egui::Frame::none().inner_margin(Margin {
                    bottom: 16.0,
                    right: PET_INSET,
                    ..room
                }))
                .show(ctx, |ui| self.conversation_panel(ui, ctx));
        } else {
            egui::CentralPanel::default().frame(egui::Frame::none().inner_margin(room)).show(
                ctx,
                |ui| {
                    ui.with_layout(Layout::bottom_up(Align::Max), |ui| {
                        self.pet(ui, ctx, t);
                        ui.add_space(8.0);
                        let size = Vec2::new(CARD_WIDTH + PET_INSET, self.card_height);
                        ui.allocate_ui_with_layout(size, Layout::top_down(Align::Min), |ui| {
                            self.card(ui, ctx, false, CARD_WIDTH);
                        });
                    });
                },
            );
        }
        // The figure is always a little alive.
        ctx.request_repaint_after(Duration::from_millis(33));
    }

    /// The figure in the pad's corner; a click focuses the message box.
    fn pet(&mut self, ui: &mut egui::Ui, _ctx: &egui::Context, t: f32) {
        let (rect, response) = ui.allocate_exact_size(PET, Sense::click());
        figure::paint_figure(ui.painter(), rect, self.figure, self.mood(), t, self.symbol.as_ref());
        if response.on_hover_text("Click to type").clicked() {
            self.focus_input = true;
        }
    }
}

/// A figure box that draws the pets at two screen pixels a pixel (`paint_figure` keeps 8% a side).
const LOGO: f32 = 44.0;

/// One row of the settings: the label in a fixed column, the controls beside it, a line above.
fn setting_row(ui: &mut egui::Ui, label: &str, label_top: f32, add: impl FnOnce(&mut egui::Ui)) {
    let top = ui.cursor().top();
    ui.painter().hline(ui.max_rect().x_range(), top, stroke(1.0, theme::SURFACE));
    ui.add_space(16.0);
    ui.horizontal_top(|ui| {
        ui.spacing_mut().item_spacing.x = 16.0;
        ui.allocate_ui_with_layout(Vec2::new(112.0, 0.0), Layout::top_down(Align::Min), |ui| {
            ui.set_width(112.0);
            ui.add_space(label_top);
            ui.label(theme::text(label, Weight::SemiBold, 13.0, theme::TEXT));
        });
        ui.vertical(|ui| {
            ui.spacing_mut().item_spacing.x = 8.0;
            ui.set_width(ui.available_width());
            add(ui);
        });
    });
    ui.add_space(16.0);
}

/// A server that did not answer, with the error in full.
fn unreachable_box(ui: &mut egui::Ui, error: &str) {
    egui::Frame::none()
        .fill(theme::SURFACE)
        .stroke(stroke(1.0, theme::LINE))
        .rounding(8.0)
        .inner_margin(Margin::symmetric(12.0, 10.0))
        .show(ui, |ui| {
            ui.set_width(ui.available_width());
            ui.spacing_mut().item_spacing.y = 6.0;
            theme::notice(ui, icon::WARNING_CIRCLE, "Could not reach this server", theme::WARN);
            ui.add(egui::Label::new(theme::text(error, Weight::Mono, 11.0, theme::MUTED)).wrap());
        });
}

/// The signed-in person's initial on a blue disc.
fn avatar(ui: &mut egui::Ui, account: Option<&str>) {
    let (rect, _) = ui.allocate_exact_size(Vec2::splat(28.0), Sense::hover());
    ui.painter().circle_filled(rect.center(), 14.0, theme::BLUE);
    let initial = account
        .and_then(|a| a.chars().find(|c| c.is_alphanumeric()))
        .map(|c| c.to_uppercase().to_string());
    let (glyph, weight) = match &initial {
        Some(initial) => (initial.as_str(), Weight::SemiBold),
        None => (icon::USER, Weight::Regular),
    };
    ui.painter().text(
        rect.center(),
        egui::Align2::CENTER_CENTER,
        glyph,
        theme::font(weight, if initial.is_some() { 12.0 } else { 15.0 }),
        theme::TEXT,
    );
}

fn append(job: &mut egui::text::LayoutJob, text: &str, weight: Weight, color: Color32) {
    let format =
        egui::TextFormat { font_id: theme::font(weight, 13.0), color, ..Default::default() };
    job.append(text, 0.0, format);
}

/// A muted line behind a turning circle: something is under way elsewhere.
fn spinner_line(ui: &mut egui::Ui, text: &str, t: f32) {
    ui.horizontal(|ui| {
        ui.spacing_mut().item_spacing.x = 6.0;
        let (rect, _) = ui.allocate_exact_size(Vec2::splat(14.0), Sense::hover());
        let start = t * 5.0;
        let points: Vec<Pos2> = (0..=16)
            .map(|i| {
                let a = start + i as f32 / 16.0 * std::f32::consts::PI * 1.4;
                rect.center() + Vec2::angled(a) * 5.5
            })
            .collect();
        ui.painter().add(egui::Shape::line(points, stroke(1.2, theme::MUTED)));
        ui.label(theme::text(text, Weight::Light, 13.0, theme::MUTED));
    });
    ui.ctx().request_repaint();
}

fn dashed_rect(painter: &egui::Painter, rect: egui::Rect, color: Color32) {
    let points = [
        rect.left_top(),
        rect.right_top(),
        rect.right_bottom(),
        rect.left_bottom(),
        rect.left_top(),
    ];
    painter.extend(egui::Shape::dashed_line(&points, stroke(1.0, color), 5.0, 3.0));
}

/// A pet to choose: the figure over its name, outlined in blue when it is the chosen one.
fn pet_card(
    ui: &mut egui::Ui,
    name: &str,
    chosen: bool,
    paint: impl FnOnce(&egui::Painter, egui::Rect),
) -> bool {
    let (rect, response) = ui.allocate_exact_size(Vec2::new(80.0, 80.0), Sense::click());
    let painter = ui.painter();
    if chosen {
        painter.rect(rect.shrink(1.0), 12.0, theme::blue_tint(), stroke(2.0, theme::BLUE));
    } else {
        let edge = if response.hovered() { theme::LINE } else { theme::SURFACE };
        painter.rect_stroke(rect.shrink(1.0), 12.0, stroke(2.0, edge));
    }
    let figure = egui::Rect::from_center_size(
        egui::pos2(rect.center().x, rect.top() + 6.0 + LOGO / 2.0),
        Vec2::splat(LOGO),
    );
    paint(painter, figure);
    let (weight, color) =
        if chosen { (Weight::Medium, theme::TEXT) } else { (Weight::Regular, theme::SOFT) };
    painter.text(
        egui::pos2(rect.center().x, rect.bottom() - 8.0),
        egui::Align2::CENTER_BOTTOM,
        name,
        theme::font(weight, 12.0),
        color,
    );
    response.on_hover_cursor(egui::CursorIcon::PointingHand).on_hover_text(name).clicked()
}

/// A labelled switch.
fn switch_line(ui: &mut egui::Ui, label: &str, on: &mut bool, enabled: bool) {
    ui.horizontal(|ui| {
        ui.label(theme::text(
            label,
            Weight::Regular,
            13.0,
            if enabled { theme::TEXT } else { theme::MUTED },
        ));
        ui.with_layout(Layout::right_to_left(Align::Center), |ui| theme::toggle(ui, on, enabled));
    });
}

/// The user's message: right-aligned, in a bubble.
fn bubble(ui: &mut egui::Ui, text: &str) {
    let max = ui.available_width() * 0.8;
    ui.with_layout(Layout::right_to_left(Align::Min), |ui| {
        egui::Frame::none()
            .fill(theme::SURFACE)
            .rounding(Rounding { nw: 12.0, ne: 12.0, sw: 12.0, se: 4.0 })
            .inner_margin(Margin::symmetric(12.0, 8.0))
            .show(ui, |ui| {
                ui.set_max_width(max - 24.0);
                ui.with_layout(Layout::top_down(Align::Min), |ui| {
                    ui.add(
                        egui::Label::new(theme::text(text, Weight::Regular, 14.0, theme::TEXT))
                            .wrap(),
                    );
                });
            });
    });
}

/// A reply still arriving: plain text and a blue caret after its last character.
fn streaming_text(ui: &mut egui::Ui, text: &str, t: f32) {
    let galley = egui::WidgetText::from(theme::text(text, Weight::Light, 14.0, theme::READ))
        .into_galley(
            ui,
            Some(egui::TextWrapMode::Wrap),
            (ui.available_width() - 4.0).max(0.0),
            egui::TextStyle::Body,
        );
    let (rect, _) = ui.allocate_exact_size(galley.size() + Vec2::new(4.0, 0.0), Sense::hover());
    let end = galley.rows.last().map_or(Pos2::ZERO, |row| row.rect.right_center());
    ui.painter().galley(rect.min, galley, theme::READ);
    if (t * 2.0).fract() < 0.6 {
        let caret = egui::Rect::from_center_size(
            rect.min + end.to_vec2() + Vec2::new(3.0, 0.0),
            Vec2::new(2.0, 15.0),
        );
        ui.painter().rect_filled(caret, 0.0, theme::BLUE);
    }
}

/// The pad's way to a reply it leaves to the conversation panel.
fn rich_link(ui: &mut egui::Ui) -> egui::Response {
    let response = egui::Frame::none()
        .stroke(stroke(1.0, theme::SURFACE))
        .rounding(8.0)
        .inner_margin(Margin::symmetric(10.0, 8.0))
        .show(ui, |ui| {
            ui.set_width(ui.available_width());
            ui.horizontal(|ui| {
                ui.spacing_mut().item_spacing.x = 8.0;
                ui.label(theme::text(icon::SIDEBAR_SIMPLE, Weight::Regular, 16.0, theme::BLUE));
                ui.label(theme::text(
                    "Rich reply opened in the conversation panel",
                    Weight::Regular,
                    13.0,
                    theme::SOFT,
                ));
                ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                    ui.label(theme::text(icon::ARROW_RIGHT, Weight::Regular, 14.0, theme::SOFT));
                });
            });
        })
        .response;
    let response = ui.interact(response.rect, ui.id().with("rich-link"), Sense::click());
    if response.hovered() {
        ui.painter().rect_filled(response.rect, 8.0, Color32::from_white_alpha(6));
    }
    response.on_hover_cursor(egui::CursorIcon::PointingHand)
}

/// The setup screen's check, on a worker thread.
fn probe(server: &str, token: Option<String>) -> Result<Probe, String> {
    let http = crate::server::http_client()?;
    let metadata = auth::discover(&http, server)?;
    let credential = match (token, auth::load(server)) {
        (Some(token), _) => Credential::Token(token),
        (None, Some(saved)) => Credential::OAuth(Mutex::new(saved)),
        (None, None) => Credential::None,
    };
    let server = Arc::new(Server::new(server, credential)?);
    let boot = server.boot_config();
    let pets = match &boot {
        Ok(b) if b.pets => server.pets().ok(),
        _ => None,
    };
    Ok(Probe { server, metadata, boot, pets })
}

impl Drop for DesktopApp {
    fn drop(&mut self) {
        self.stop_tools.store(true, Ordering::Relaxed);
        self.stop_speaking.store(true, Ordering::Relaxed);
        self.sign_in_cancel.store(true, Ordering::Relaxed);
        self.generation.fetch_add(1, Ordering::SeqCst);
        self.local_request = None;
        crate::process::cancel_all();
    }
}

impl eframe::App for DesktopApp {
    fn clear_color(&self, _visuals: &egui::Visuals) -> [f32; 4] {
        [0.0, 0.0, 0.0, 0.0]
    }

    fn update(&mut self, ctx: &egui::Context, frame: &mut eframe::Frame) {
        self.drain(ctx);
        self.place(ctx);
        let size = ctx.input(|i| i.viewport().inner_rect.map(|rect| rect.size()));
        if self.view != View::Hidden && size != self.hittest_size {
            // winit restores X11's input shape using its current cached size.
            // A later Sway resize needs the shape refreshed at the actual size.
            ctx.send_viewport_cmd(ViewportCommand::MousePassthrough(false));
            self.hittest_size = size;
        }
        match self.view {
            View::Hidden => {
                // The hotkey wakes the loop itself; this slow tick only keeps it turning.
                ctx.request_repaint_after(Duration::from_millis(500));
            }
            View::Pet => {
                egui::CentralPanel::default().frame(egui::Frame::none()).show(ctx, |ui| {
                    let (rect, response) = ui.allocate_exact_size(PET, Sense::click());
                    figure::paint_figure(
                        ui.painter(),
                        rect,
                        self.figure,
                        self.mood(),
                        self.started.elapsed().as_secs_f32(),
                        self.symbol.as_ref(),
                    );
                    if response.on_hover_text("Talk to your assistant").clicked() {
                        self.show_pad(ctx, true);
                    }
                });
                ctx.request_repaint_after(Duration::from_millis(33));
            }
            View::Setup => self.setup_ui(ctx, frame),
            View::Pad => self.pad_ui(ctx, frame),
        }
    }
}

fn load_logo(ctx: &egui::Context, path: &std::path::Path) -> Result<TextureHandle, String> {
    let image =
        image::open(path).map_err(|e| format!("symbol_image {}: {e}", path.display()))?.to_rgba8();
    let size = [image.width() as usize, image.height() as usize];
    let color = egui::ColorImage::from_rgba_unmultiplied(size, image.as_raw());
    Ok(ctx.load_texture("symbol", color, egui::TextureOptions::LINEAR))
}

#[cfg(test)]
mod first_sign_in_tests {
    use super::*;

    fn first_run() -> Setup {
        Setup {
            server: "https://desk.example".into(),
            auto_sign_in_server: Some("https://desk.example".into()),
            probe: Some(Ok(Probe {
                server: Arc::new(Server::new("https://desk.example", Credential::None).unwrap()),
                metadata: Some(Metadata {
                    issuer: "https://desk.example".into(),
                    authorization_endpoint: "https://desk.example/authorize".into(),
                    token_endpoint: "https://desk.example/token".into(),
                    registration_endpoint: "https://desk.example/register".into(),
                }),
                boot: Err(CallError::Refused("Sign in".into())),
                pets: None,
            })),
            ..Default::default()
        }
    }

    #[test]
    fn first_run_starts_sign_in_once_and_does_not_retry_a_failure() {
        let mut setup = first_run();
        assert!(setup.take_auto_sign_in());
        assert!(!setup.take_auto_sign_in());
        setup.error = Some("Cancelled or timed out".into());
        assert!(!setup.take_auto_sign_in());
    }

    #[test]
    fn changing_server_or_supplying_credentials_requires_a_click() {
        let mut setup = first_run();
        setup.server = "https://other.example".into();
        assert!(!setup.take_auto_sign_in());
        setup.server = "https://desk.example".into();
        assert!(!setup.take_auto_sign_in());
        let mut setup = first_run();
        setup.token = "my-token".into();
        assert!(!setup.take_auto_sign_in());
        let mut setup = first_run();
        setup.signing_in = Some(false);
        assert!(!setup.take_auto_sign_in());
    }

    #[test]
    fn offline_or_non_oauth_servers_do_not_open_the_browser() {
        let mut setup = first_run();
        setup.probe = Some(Err("Offline".into()));
        assert!(!setup.take_auto_sign_in());
        let mut setup = first_run();
        setup.probe.as_mut().unwrap().as_mut().unwrap().metadata = None;
        assert!(!setup.take_auto_sign_in());
        let mut setup = first_run();
        setup.probe.as_mut().unwrap().as_mut().unwrap().boot =
            Err(CallError::Unreachable("Offline".into()));
        assert!(!setup.take_auto_sign_in());
    }

    #[test]
    fn already_connected_or_reopened_setup_does_not_sign_in() {
        let mut setup = first_run();
        setup.probe.as_mut().unwrap().as_mut().unwrap().boot =
            Ok(serde_json::from_value(serde_json::json!({"title":"Desk", "hotkey":"Ctrl+K"}))
                .unwrap());
        assert!(!setup.take_auto_sign_in());
        let mut setup = first_run();
        setup.auto_sign_in_server = None;
        assert!(!setup.take_auto_sign_in());
    }
}
