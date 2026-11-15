//! The app's one window, in four shapes:
//!
//! - **hidden** — while starting: a 1×1 transparent window off-screen that lets the mouse
//!   through. It is moved and shrunk rather than unmapped, because a hidden window stops receiving
//!   frames on some platforms and the frame loop is what reacts to the hotkey.
//! - **the pet** — the resting figure, after boot and when the card is collapsed.
//! - **the pad** — the figure and the card in the bottom-right corner of the screen, while the hotkey
//!   is held or after a tap. With the **sidebar** open, the window grows up the right edge of the
//!   screen and native content fills it above the pad.
//! - **setup** — the configuration screen, on the first start and from ⚙: the server, signing in,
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
    self, Align, Color32, Key, Layout, Pos2, RichText, Sense, TextureHandle, Vec2, ViewportCommand,
};
use global_hotkey::hotkey::HotKey;
use global_hotkey::{GlobalHotKeyEvent, GlobalHotKeyManager, HotKeyState};

use crate::auth::{self, Credentials, Metadata};
use crate::config::{self, Choices, Settings};
use crate::figure::{self, Figure, Mood, Pet};
use crate::hotkey::{self, DEFAULT_HOTKEY};
use crate::server::{BootConfig, CallError, Credential, PetCollection, Server, TurnEvent};

/// The pad: the figure above the card.
pub const PAD_SIZE: Vec2 = Vec2::new(380.0, 250.0);
const SIDEBAR_WIDTH: f32 = 460.0;
const SETUP_SIZE: Vec2 = Vec2::new(560.0, 660.0);
const PET_SIZE: f32 = 84.0;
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
struct Setup {
    server: String,
    token: String,
    generation: u64,
    checking: bool,
    probe: Option<Result<Probe, String>>,
    /// A sign-in in progress in the system browser.
    signing_in: Option<bool>,
    hotkey: String,
    capturing: bool,
    voice: bool,
    transcriber: String,
    local_tools: bool,
    speak_replies: bool,
    pet: Option<String>,
    pet_enabled: bool,
    error: Option<String>,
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
            card_height: PAD_SIZE.y - PET_SIZE - 8.0,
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
                self.error =
                    Some(format!("Could not bind {spec}: {e} — choose another hotkey in ⚙."))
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
        if self.local_request.is_some() {
            // Leave room for the bounded command preview and both decisions.
            return 320.0;
        }
        (self.card_height + PET_SIZE + 8.0).clamp(170.0, 320.0)
    }

    fn geometry(&self, monitor: Vec2) -> (Pos2, Vec2) {
        match self.view {
            View::Hidden => (OFF_SCREEN, HIDDEN_SIZE),
            View::Pet => {
                let size = Vec2::splat(PET_SIZE + 12.0);
                ((monitor - size - MARGIN).max(Vec2::ZERO).to_pos2(), size)
            }
            View::Setup => {
                let size = SETUP_SIZE.min(monitor - Vec2::splat(2.0 * MARGIN.x));
                (((monitor - size) / 2.0).max(Vec2::ZERO).to_pos2(), size)
            }
            View::Pad => {
                let size = if self.sidebar_open {
                    Vec2::new(SIDEBAR_WIDTH, (monitor.y - MARGIN.y - TOP_MARGIN).max(PAD_SIZE.y))
                } else {
                    Vec2::new(PAD_SIZE.x, self.pad_height())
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
                    }
                }
                Msg::SignInUrl(generation, url) => {
                    let Some(setup) = self.setup.as_mut().filter(|s| s.generation == generation)
                    else {
                        continue;
                    };
                    setup.signing_in = Some(false);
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
                    match result.and_then(|creds| auth::save(&creds)) {
                        Ok(()) => {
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
            hotkey,
            capturing: false,
            voice: self.settings.voice,
            transcriber: self.settings.transcriber.clone(),
            local_tools: self.settings.local_tools,
            speak_replies: self.settings.speak_replies.unwrap_or(suggested_speak),
            pet: None,
            pet_enabled: true,
            error: None,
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
        let Some(setup) = self.setup.as_mut() else { return };
        setup.generation += 1;
        setup.error = None;
        let token = Some(setup.token.trim().to_string()).filter(|t| !t.is_empty());
        let server = match config::checked_server(&setup.server, token.as_deref()) {
            Ok(server) => server,
            Err(e) => {
                setup.probe = Some(Err(e));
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

        let visuals = ctx.style().visuals.clone();
        egui::CentralPanel::default()
            .frame(
                egui::Frame::none()
                    .fill(visuals.window_fill)
                    .stroke(visuals.window_stroke)
                    .rounding(12.0)
                    .inner_margin(16.0),
            )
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
            setup.generation += 1;
        }
    }

    fn setup_form(&mut self, ui: &mut egui::Ui, ctx: &egui::Context) {
        let first_start = self.first_start();
        let bound_label = self.hotkey_label.clone();
        let mut capture: Option<bool> = None;
        let weak = ui.visuals().weak_text_color();
        let (mut connect, mut sign_in, mut sign_out, mut save, mut cancel) =
            (false, false, false, false, false);
        let t = self.started.elapsed().as_secs_f32();
        let symbol = self.symbol.clone();
        let Some(setup) = self.setup.as_mut() else { return };

        ui.horizontal(|ui| {
            ui.label(RichText::new("ragbits desktop").strong().size(20.0));
            ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                if !first_start
                    && ui.small_button("✕").on_hover_text("Close without saving (Esc)").clicked()
                {
                    cancel = true;
                }
                if ui.small_button("Quit").on_hover_text("Quit ragbits desktop").clicked() {
                    ctx.send_viewport_cmd(ViewportCommand::Close);
                }
            });
        });
        ui.label(
            RichText::new("Your project's agent, one hotkey away. Set it up once.").color(weak),
        );
        ui.add_space(12.0);

        // 1. The server.
        ui.label(RichText::new("Server").strong());
        ui.horizontal(|ui| {
            let field = ui.add(
                egui::TextEdit::singleline(&mut setup.server)
                    .hint_text("https://assistant.example.com")
                    .desired_width(ui.available_width() - 90.0),
            );
            let entered = field.lost_focus() && ui.input(|i| i.key_pressed(Key::Enter));
            if ui.add_enabled(!setup.checking, egui::Button::new("Connect")).clicked() || entered {
                connect = true;
            }
        });
        ui.add_space(4.0);
        let probe = setup.probe.as_ref();
        let connected = matches!(probe, Some(Ok(p)) if p.boot.is_ok());
        match probe {
            _ if setup.checking => {
                ui.label(RichText::new("Checking…").italics().color(weak));
            }
            None => {}
            Some(Err(e)) => {
                ui.colored_label(ERROR, e);
            }
            Some(Ok(p)) => match &p.boot {
                Ok(boot) => {
                    ui.colored_label(OK, format!("✔ Connected to {}", boot.title));
                }
                Err(CallError::Unreachable(e)) => {
                    ui.colored_label(ERROR, e);
                }
                Err(CallError::Refused(e)) => {
                    ui.colored_label(ERROR, e);
                }
            },
        }
        ui.add_space(12.0);

        // 2. The account.
        if let Some(Ok(p)) = setup.probe.as_ref() {
            ui.label(RichText::new("Account").strong());
            let signed_in = p.server.signed_in();
            if signed_in {
                ui.horizontal(|ui| {
                    ui.label(if connected { "Signed in." } else { "Signed in, but refused." });
                    if ui.small_button("Sign out").clicked() {
                        sign_out = true;
                    }
                });
            } else if p.metadata.is_some() {
                if connected && setup.token.trim().is_empty() {
                    ui.label(
                        RichText::new("This server lets you in without signing in.").color(weak),
                    );
                }
                ui.horizontal(|ui| {
                    if ui
                        .add_enabled(setup.signing_in.is_none(), egui::Button::new("Sign in…"))
                        .on_hover_text("Sign in with the server's own page and allow ragbits desktop")
                        .clicked()
                    {
                        sign_in = true;
                    }
                    if setup.signing_in == Some(false) {
                        ui.label(
                            RichText::new("Finish signing in in your browser…")
                                .italics()
                                .color(weak),
                        );
                    }
                });
            } else if connected && setup.token.trim().is_empty() {
                ui.label(RichText::new("This server needs no sign-in.").color(weak));
            }
            if !signed_in {
                egui::CollapsingHeader::new("Use a token instead")
                    .default_open(!setup.token.is_empty() || (p.metadata.is_none() && !connected))
                    .show(ui, |ui| {
                        ui.label(
                            RichText::new("An embed token or a service account key your administrator gave you.")
                                .color(weak),
                        );
                        ui.horizontal(|ui| {
                            ui.add(
                                egui::TextEdit::singleline(&mut setup.token)
                                    .password(true)
                                    .desired_width(ui.available_width() - 90.0),
                            );
                            if ui.button("Check").clicked() {
                                connect = true;
                            }
                        });
                    });
            }
            ui.add_space(12.0);
        }

        // 3. The hotkey.
        ui.label(RichText::new("Hotkey").strong());
        ui.horizontal(|ui| {
            let label = if setup.capturing {
                RichText::new("Press the keys…").italics()
            } else {
                RichText::new(&setup.hotkey).monospace()
            };
            ui.label(label);
            let text = if setup.capturing { "Cancel" } else { "Change…" };
            if ui.small_button(text).clicked() {
                setup.capturing = !setup.capturing;
                capture = Some(setup.capturing);
            }
        });
        let voice_offered = matches!(
            setup.probe.as_ref(),
            Some(Ok(Probe { boot: Ok(b), .. })) if b.voice.enabled && b.voice.transcribe
        ) && cfg!(feature = "voice");
        ui.label(
            RichText::new(if voice_offered && setup.voice {
                "Hold it to talk, tap it to type. Tap again (or Esc) to hide."
            } else {
                "Tap it to type. Tap again (or Esc) to hide."
            })
            .color(weak),
        );
        ui.add_space(12.0);

        ui.horizontal(|ui| {
            ui.label("Transcription");
            ui.selectable_value(&mut setup.transcriber, "server".into(), "Server provider");
            ui.selectable_value(
                &mut setup.transcriber,
                "voxtype".into(),
                "VoxType (on this computer)",
            );
        });
        ui.checkbox(&mut setup.local_tools, "Allow requests for screenshots and local commands");
        ui.small("Each device action asks for approval here. Commands run as your desktop user.");
        ui.add_space(12.0);

        // 4. The pet.
        if let Some(Ok(Probe { pets: Some(pets), .. })) = setup.probe.as_ref() {
            ui.label(RichText::new("Pet").strong());
            ui.horizontal_wrapped(|ui| {
                for pet in pets.pets.iter().filter(|p| p.unlocked) {
                    let chosen = setup.pet_enabled && setup.pet.as_deref() == Some(pet.id.as_str());
                    ui.vertical(|ui| {
                        let (rect, response) =
                            ui.allocate_exact_size(Vec2::splat(64.0), Sense::click());
                        if chosen {
                            ui.painter().rect_stroke(
                                rect,
                                8.0,
                                (2.0, ui.visuals().selection.bg_fill),
                            );
                        }
                        let shown = Pet::from_id(&pet.id).map_or(Figure::Symbol, Figure::Pet);
                        let mood = if chosen { Mood::Speaking } else { Mood::Idle };
                        figure::paint_figure(
                            ui.painter(),
                            rect.shrink(6.0),
                            shown,
                            mood,
                            t,
                            symbol.as_ref(),
                        );
                        if response.on_hover_text(&pet.name).clicked() {
                            setup.pet = Some(pet.id.clone());
                            setup.pet_enabled = true;
                        }
                        ui.label(RichText::new(&pet.name).small());
                    });
                }
                ui.vertical(|ui| {
                    let (rect, response) =
                        ui.allocate_exact_size(Vec2::splat(64.0), Sense::click());
                    if !setup.pet_enabled {
                        ui.painter().rect_stroke(rect, 8.0, (2.0, ui.visuals().selection.bg_fill));
                    }
                    figure::paint_figure(
                        ui.painter(),
                        rect.shrink(6.0),
                        Figure::Symbol,
                        Mood::Idle,
                        t,
                        symbol.as_ref(),
                    );
                    if response.on_hover_text("No pet: show the symbol").clicked() {
                        setup.pet_enabled = false;
                    }
                    ui.label(RichText::new("None").small());
                });
            });
            ui.label(
                RichText::new("The same pet as in the web chat; you earn more by using it.")
                    .color(weak),
            );
            ui.add_space(12.0);
        }

        // 5. Voice.
        if let Some(Ok(Probe { boot: Ok(boot), .. })) = setup.probe.as_ref() {
            ui.label(RichText::new("Voice").strong());
            if !cfg!(feature = "voice") {
                ui.label(RichText::new("This build of the app is text only.").color(weak));
            } else if !boot.voice.enabled && setup.transcriber != "voxtype" {
                ui.label(
                    RichText::new("Select VoxType for local transcription, or configure a server voice provider.")
                        .color(weak),
                );
            } else {
                if boot.voice.transcribe || setup.transcriber == "voxtype" {
                    ui.checkbox(&mut setup.voice, "Hold the hotkey to talk");
                }
                if boot.voice.speak {
                    ui.add_enabled(
                        setup.voice,
                        egui::Checkbox::new(&mut setup.speak_replies, "Read replies aloud"),
                    );
                }
            }
            ui.add_space(12.0);
        }

        if let Some(error) = &setup.error {
            ui.colored_label(ERROR, error);
        }
        ui.add_space(8.0);
        ui.horizontal(|ui| {
            let ready = connected && !setup.checking && !setup.capturing;
            if ui
                .add_enabled(ready, egui::Button::new(RichText::new("Save and start").strong()))
                .on_disabled_hover_text("Connect to the server first")
                .clicked()
            {
                save = true;
            }
            if first_start {
                ui.label(
                    RichText::new("Your pet stays in the corner; click it or press the hotkey.")
                        .color(weak),
                );
            }
        });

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
        if save {
            self.finish_setup(ctx);
        }
        if cancel {
            self.cancel_setup(ctx);
        }
    }

    // ---- the pad ----

    fn card(&mut self, ui: &mut egui::Ui, ctx: &egui::Context) {
        let visuals = ui.visuals().clone();
        let rendered = egui::Frame::none()
            .fill(visuals.window_fill)
            .stroke(visuals.window_stroke)
            .rounding(14.0)
            .shadow(visuals.window_shadow)
            .inner_margin(12.0)
            .show(ui, |ui| {
                ui.set_width(PAD_SIZE.x - 40.0);
                ui.with_layout(Layout::top_down(Align::Min), |ui| {
                    ui.horizontal(|ui| {
                        let title = self
                            .boot
                            .as_ref()
                            .map(|b| b.title.clone())
                            .unwrap_or_else(|| "ragbits".into());
                        ui.label(RichText::new(title).strong());
                        ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                            if ui.small_button("x").on_hover_text("Hide (Esc)").clicked() {
                                self.hide(ctx);
                            }
                            if ui
                                .add_enabled(!self.busy(), egui::Button::new("...").small())
                                .on_hover_text("Settings")
                                .clicked()
                            {
                                self.open_setup(ctx);
                            }
                            if ui
                                .add_enabled(!self.busy(), egui::Button::new("New").small())
                                .on_hover_text("Start a new conversation")
                                .clicked()
                            {
                                self.new_conversation();
                            }
                            if self.web_channel {
                                let (text, hover) = if self.sidebar_open {
                                    ("-", "Close the sidebar")
                                } else {
                                    ("+", "Show the conversation in the sidebar")
                                };
                                if ui.small_button(text).on_hover_text(hover).clicked() {
                                    if self.sidebar_open {
                                        self.close_sidebar();
                                    } else {
                                        self.open_sidebar();
                                    }
                                }
                            }
                        });
                    });

                    if let Some(line) = self.lines.last().filter(|_| !self.sidebar_open) {
                        egui::ScrollArea::vertical().max_height(80.0).stick_to_bottom(true).show(
                            ui,
                            |ui| {
                                let text = if line.mine {
                                    RichText::new(&line.text).color(visuals.weak_text_color())
                                } else {
                                    RichText::new(&line.text)
                                };
                                ui.add(egui::Label::new(text).wrap());
                            },
                        );
                    } else if !self.sidebar_open && self.error.is_none() && self.status.is_none() {
                        let hint = match (self.hotkey_label.is_empty(), self.voice_in()) {
                            (true, _) => "Ask me anything.".to_string(),
                            (false, true) => {
                                format!("Hold {} to talk, or type.", self.hotkey_label)
                            }
                            (false, false) => {
                                format!("Ask me anything. {} shows or hides me.", self.hotkey_label)
                            }
                        };
                        ui.label(RichText::new(hint).color(visuals.weak_text_color()));
                    }

                    if let Some(status) = &self.status {
                        ui.label(RichText::new(status).italics().color(visuals.weak_text_color()));
                    }
                    if let Some(error) = &self.error {
                        ui.label(RichText::new(error).color(ERROR));
                    }

                    ui.add_space(4.0);
                    if self.busy() && ui.button("Stop").clicked() {
                        self.cancel_turn();
                    }
                    let (voice_in, busy, phase) = (self.voice_in(), self.busy(), self.phase);
                    ui.horizontal(|ui| {
                        let mic_width = if voice_in { 36.0 } else { 0.0 };
                        let input_id = egui::Id::new("desktop-message-input");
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
                        let edit = egui::TextEdit::singleline(&mut self.input)
                            .id(input_id)
                            .hint_text(if voice_in {
                                "Type, or hold Talk to speak"
                            } else {
                                "Type a message"
                            })
                            .desired_width(ui.available_width() - 44.0 - mic_width);
                        let field = ui.add_enabled(!busy && phase != Phase::Recording, edit);
                        let submitted =
                            field.lost_focus() && ui.input(|i| i.key_pressed(Key::Enter));
                        if voice_in {
                            let label =
                                if self.phase == Phase::Recording { "Release" } else { "Talk" };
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
                            if holding && self.recording_by().is_none() && !self.busy() {
                                self.start_recording(RecordedBy::Button);
                            } else if !holding && self.recording_by() == Some(RecordedBy::Button) {
                                self.finish_recording(ctx);
                            }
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
        self.card_height = rendered.response.rect.height();
    }

    fn pad_ui(&mut self, ctx: &egui::Context, _frame: &eframe::Frame) {
        if ctx.input(|i| i.key_pressed(Key::Escape)) {
            self.hide(ctx);
            return;
        }
        let mut save_requests = Vec::new();
        if self.sidebar_open {
            egui::TopBottomPanel::top("reply_sidebar")
                .exact_height((ctx.screen_rect().height() - self.pad_height()).max(120.0))
                .show(ctx, |ui| {
                    ui.horizontal(|ui| {
                        ui.strong("Conversation");
                        if ui.button("Open in browser").clicked() {
                            if let Err(e) = auth::open_in_browser(
                                &self.server.conversation_url(&self.thread_id),
                            ) {
                                self.error = Some(e);
                            }
                        }
                        if ui.button("Close").clicked() {
                            self.close_sidebar();
                        }
                    });
                    egui::ScrollArea::vertical().stick_to_bottom(true).show(ui, |ui| {
                        for line in &self.lines {
                            if line.mine {
                                ui.strong(&line.text);
                            } else {
                                crate::sidebar::markdown(ui, &mut self.markdown_cache, &line.text);
                            }
                            ui.add_space(10.0);
                        }
                        for item in &self.rich_items {
                            egui::Frame::group(ui.style()).show(ui, |ui| {
                                let title = item
                                    .get("name")
                                    .or_else(|| item.get("title"))
                                    .and_then(serde_json::Value::as_str);
                                ui.strong(title.unwrap_or("Content from your assistant"));
                                if let Some(text) = item
                                    .get("description")
                                    .or_else(|| item.get("text"))
                                    .and_then(serde_json::Value::as_str)
                                {
                                    crate::sidebar::markdown(ui, &mut self.markdown_cache, text);
                                }
                                if let Some(kind) =
                                    item.get("mimeType").and_then(serde_json::Value::as_str)
                                {
                                    ui.small(kind);
                                }
                                if let Some(id) = crate::sidebar::blob_id(item) {
                                    if let Some(preview) = self.previews.get(&id) {
                                        preview.show(ui);
                                    }
                                    if ui.button("Save file to Downloads").clicked() {
                                        save_requests
                                            .push((id, title.unwrap_or("artifact").to_string()));
                                    }
                                }
                                ui.hyperlink_to(
                                    "Open in browser",
                                    self.server.conversation_url(&self.thread_id),
                                );
                            });
                        }
                        if self.rich_turn || self.has_rich_content {
                            ui.label("More content is available in the web conversation.");
                            ui.hyperlink_to(
                                "View content and respond",
                                self.server.conversation_url(&self.thread_id),
                            );
                        }
                    });
                });
        }

        for (id, name) in save_requests {
            self.save_artifact(ctx, id, name);
        }

        if self.local_request.is_some() {
            egui::Window::new("Desktop action")
                .anchor(egui::Align2::CENTER_CENTER, Vec2::ZERO)
                .default_width(330.0)
                .collapsible(false)
                .resizable(true)
                .show(ctx, |ui| {
                    let (request, _) = self.local_request.as_ref().expect("request");
                    ui.label(if request["name"] == "screenshot" {
                        "Share a screenshot with the agent?"
                    } else {
                        "Run this command on your computer?"
                    });
                    if let Some(command) =
                        request.pointer("/arguments/command").and_then(serde_json::Value::as_str)
                    {
                        egui::ScrollArea::vertical().max_height(130.0).show(ui, |ui| {
                            ui.add(
                                egui::Label::new(RichText::new(command).monospace())
                                    .wrap()
                                    .selectable(true),
                            );
                        });
                    }
                    if let Some(cwd) =
                        request.pointer("/arguments/cwd").and_then(serde_json::Value::as_str)
                    {
                        ui.label(format!("Folder: {cwd}"));
                    }
                    ui.horizontal(|ui| {
                        for (label, answer) in [("Allow once", true), ("Decline", false)] {
                            if ui.button(label).clicked() {
                                if let Some((_, response)) = self.local_request.take() {
                                    let _ = response.send(answer);
                                }
                            }
                        }
                    });
                });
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
                ui.allocate_ui_with_layout(
                    ui.available_size(),
                    Layout::top_down(Align::Min),
                    |ui| self.card(ui, ctx),
                );
            });
        });
        // The figure is always a little alive.
        ctx.request_repaint_after(Duration::from_millis(33));
    }
}

const ERROR: Color32 = Color32::from_rgb(220, 80, 60);
const OK: Color32 = Color32::from_rgb(60, 160, 90);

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
                    let (rect, response) =
                        ui.allocate_exact_size(Vec2::splat(PET_SIZE), Sense::click());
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
