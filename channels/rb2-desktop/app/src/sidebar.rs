//! The sidebar: the system webview (wry) as a child of the pad's window, showing what the card
//! cannot — the conversation as the web channel renders it, rich items and all — and the server's
//! sign-in and consent pages during setup. One webview, kept for the app's life, with its own
//! persistent data directory, so signing in once inside it is also the web channel's session.
//!
//! Built without the `sidebar` feature, there is no webview: the same calls open the default
//! browser instead.

use eframe::egui;

/// Where the webview keeps its cookies and storage.
#[cfg(feature = "sidebar")]
fn data_dir() -> Option<std::path::PathBuf> {
    directories::ProjectDirs::from("ai", "ragbits", "ragbits-desktop")
        .map(|dirs| dirs.data_local_dir().join("webview"))
}

/// Before the window exists: on Linux, GTK, which WebKitGTK runs on, on the X11 display the window
/// is on.
pub fn init_platform() {
    #[cfg(all(feature = "sidebar", target_os = "linux"))]
    if let Err(e) = gtk::init() {
        eprintln!("ragbits-desktop: GTK did not start, so there is no sidebar: {e}");
    }
}

#[cfg(feature = "sidebar")]
pub struct Sidebar {
    context: wry::WebContext,
    view: Option<wry::WebView>,
    url: Option<String>,
    visible: bool,
    broken: bool,
}

#[cfg(feature = "sidebar")]
impl Sidebar {
    pub fn new() -> Self {
        Self {
            context: wry::WebContext::new(data_dir()),
            view: None,
            url: None,
            visible: false,
            broken: false,
        }
    }

    /// Whether pages open inside the app (rather than in the browser).
    pub fn embedded(&self) -> bool {
        #[cfg(target_os = "linux")]
        if !gtk::is_initialized_main_thread() {
            return false;
        }
        !self.broken
    }

    pub fn visible(&self) -> bool {
        self.visible
    }

    /// Run GTK's pending work: WebKitGTK paints and loads from GTK's main loop, which nothing else
    /// turns while eframe owns the thread.
    pub fn pump(&self) {
        #[cfg(target_os = "linux")]
        if gtk::is_initialized_main_thread() {
            while gtk::events_pending() {
                gtk::main_iteration_do(false);
            }
        }
    }

    /// Show `url` in `rect` (the window's points). The page is loaded again only when it is another
    /// URL or `reload` asks — a turn that ended in the open conversation.
    pub fn show(
        &mut self,
        frame: &eframe::Frame,
        url: &str,
        rect: egui::Rect,
        reload: bool,
    ) -> Result<(), String> {
        if !self.embedded() {
            self.url = Some(url.to_string());
            return crate::auth::open_in_browser(url);
        }
        let bounds = bounds(rect);
        match &self.view {
            Some(view) => {
                if reload || self.url.as_deref() != Some(url) {
                    view.load_url(url).map_err(|e| format!("sidebar: {e}"))?;
                }
                view.set_bounds(bounds).map_err(|e| format!("sidebar: {e}"))?;
                view.set_visible(true).map_err(|e| format!("sidebar: {e}"))?;
            }
            None => {
                let built = wry::WebViewBuilder::new_with_web_context(&mut self.context)
                    .with_url(url)
                    .with_bounds(bounds)
                    .with_focused(false)
                    .build_as_child(frame);
                match built {
                    Ok(view) => self.view = Some(view),
                    Err(e) => {
                        self.broken = true;
                        eprintln!("ragbits-desktop: no webview here ({e}); opening the browser");
                        self.url = Some(url.to_string());
                        return crate::auth::open_in_browser(url);
                    }
                }
            }
        }
        self.url = Some(url.to_string());
        self.visible = true;
        Ok(())
    }

    /// Follow the window: the sidebar's place after a resize.
    pub fn place(&self, rect: egui::Rect) {
        if let (Some(view), true) = (&self.view, self.visible) {
            let _ = view.set_bounds(bounds(rect));
        }
    }

    pub fn hide(&mut self) {
        if let Some(view) = &self.view {
            let _ = view.set_visible(false);
            let _ = view.focus_parent();
        }
        self.visible = false;
    }
}

#[cfg(feature = "sidebar")]
fn bounds(rect: egui::Rect) -> wry::Rect {
    wry::Rect {
        position: wry::dpi::LogicalPosition::new(rect.min.x as f64, rect.min.y as f64).into(),
        size: wry::dpi::LogicalSize::new(
            rect.width().max(1.0) as f64,
            rect.height().max(1.0) as f64,
        )
        .into(),
    }
}

/// Without a webview: every page opens in the default browser, once per URL.
#[cfg(not(feature = "sidebar"))]
pub struct Sidebar {
    url: Option<String>,
}

#[cfg(not(feature = "sidebar"))]
impl Sidebar {
    pub fn new() -> Self {
        Self { url: None }
    }

    pub fn embedded(&self) -> bool {
        false
    }

    pub fn visible(&self) -> bool {
        false
    }

    pub fn pump(&self) {}

    pub fn show(
        &mut self,
        _frame: &eframe::Frame,
        url: &str,
        _rect: egui::Rect,
        reload: bool,
    ) -> Result<(), String> {
        if !reload && self.url.as_deref() == Some(url) {
            return Ok(());
        }
        self.url = Some(url.to_string());
        crate::auth::open_in_browser(url)
    }

    pub fn place(&self, _rect: egui::Rect) {}

    pub fn hide(&mut self) {}
}
