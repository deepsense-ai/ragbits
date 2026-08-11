//! Serving the analytics dashboard — a built single-page app, handed out as static files.
//!
//! The dashboard is an *operator* surface, so it lives here rather than inside any agent's chat UI:
//! you open it beside the launcher's own dashboard, not from inside a conversation. It reads its data
//! through the launcher's existing reverse proxy (`/{agent}/api/analytics/facts`) and discovers which
//! agents can answer from `/ragbits/api/agents`, so serving it costs the launcher no new API.
//!
//! Under `/ragbits/`, with the launcher's own API, and not at a bare `/analytics`: everything one path
//! segment deep is an agent (`/{agent}/{*rest}`), so a top-level name would quietly shadow any
//! project actually registered as "analytics".
//!
//! The dist is located, never embedded. Embedding it in the binary would mean `cargo build` could not
//! succeed without a prior `npm run build`, and a stale binary would then serve a stale dashboard with
//! no way to tell. Locating it at runtime mirrors how the launcher already finds the chat UI it hands
//! to agents (`supervisor::default_frontend_dist`).

use axum::http::StatusCode;
use axum::response::{Html, IntoResponse, Redirect, Response};
use axum::routing::get;
use axum::Router;
use tower_http::services::ServeDir;

use crate::brand;

/// Path the dashboard is served under. Also the analytics app's Vite `base`, so its asset URLs
/// resolve; the two must agree.
pub const MOUNT: &str = "/ragbits/analytics";

/// The built dashboard: an explicit `RAGBITS_ANALYTICS_DIST` wins; otherwise the dev checkout's
/// `frontend/apps/analytics/dist`. `None` means nothing is built anywhere, and the route then explains
/// how to build it rather than 404ing at an operator who has no way to know why.
pub fn dist() -> Option<std::path::PathBuf> {
    let candidate = match std::env::var(brand::ENV_ANALYTICS_DIST) {
        Ok(dist) => std::path::PathBuf::from(dist),
        Err(_) => crate::scaffold::find_ragbits_repo().ok()?.join("frontend/apps/analytics/dist"),
    };
    candidate.join("index.html").is_file().then_some(candidate)
}

/// What to say when the dashboard has not been built. A 503 rather than a 404: the route exists and
/// the operator asked for the right thing — the artifact is simply missing, and the fix is one
/// command.
async fn not_built() -> Response {
    (
        StatusCode::SERVICE_UNAVAILABLE,
        Html(format!(
            "<!doctype html><meta charset=utf-8><title>analytics not built</title>\
             <body style=\"font-family:system-ui,sans-serif;margin:3rem auto;max-width:44rem;padding:0 1rem\">\
             <h1 style=\"font-size:1.2rem\">The analytics dashboard is not built</h1>\
             <p>Build it, then reload this page:</p>\
             <pre style=\"background:#8881;padding:.75rem;border-radius:.5rem\">\
cd frontend &amp;&amp; npm install &amp;&amp; npm run build --workspace=apps/analytics</pre>\
             <p style=\"opacity:.75\">Or point <code>{}</code> at an already-built dist.</p></body>",
            brand::ENV_ANALYTICS_DIST
        )),
    )
        .into_response()
}

/// The dashboard's routes, to merge into the launcher's router.
///
/// Generic over the router's state because these handlers need none: serving a directory and issuing
/// a redirect depend on nothing the launcher holds. Naming `AppState` here would couple a static-file
/// server to the agent registry for no reason.
pub fn routes<S>() -> Router<S>
where
    S: Clone + Send + Sync + 'static,
{
    // Without the trailing slash the browser is at `/ragbits/analytics`; the redirect keeps relative
    // links and the History API on the same footing as the served form.
    let router: Router<S> =
        Router::new().route(MOUNT, get(|| async { Redirect::permanent(&format!("{MOUNT}/")) }));
    match dist() {
        // `append_index_html_on_directories` is what makes `/ragbits/analytics/` serve index.html.
        Some(dir) => router.nest_service(
            &format!("{MOUNT}/"),
            ServeDir::new(dir).append_index_html_on_directories(true),
        ),
        None => router.route(&format!("{MOUNT}/"), get(not_built)),
    }
}
