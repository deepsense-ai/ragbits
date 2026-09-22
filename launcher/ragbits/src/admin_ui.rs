//! The React operator console embedded in and served by the Rust launcher.
//!
//! Embedding keeps the launcher a single deployable binary. Rebuild `launcher/console` before
//! committing UI changes; the generated files in that app's `dist/` are intentional crate assets.
//! The console includes the analytics page, so the dist carries Perspective's WASM engine (~3 MB) —
//! the price of the analytics dashboard needing no separately-located dist.

use axum::extract::Path;
use axum::http::{header, StatusCode};
use axum::response::{IntoResponse, Redirect, Response};
use axum::routing::get;
use axum::Router;
use include_dir::{include_dir, Dir};

const MOUNT: &str = "/ragbits/admin";
static DIST: Dir<'_> = include_dir!("$CARGO_MANIFEST_DIR/../console/dist");

pub fn routes<S>() -> Router<S>
where
    S: Clone + Send + Sync + 'static,
{
    Router::new()
        .route(MOUNT, get(|| async { Redirect::permanent(crate::brand::CONSOLE_PATH) }))
        .route(crate::brand::CONSOLE_PATH, get(|| async { asset_response(String::new()) }))
        .route("/ragbits/admin/{*path}", get(asset))
        // The analytics dashboard used to be its own app at /ragbits/analytics; it is now the
        // console's analytics page, and old links keep working.
        .route("/ragbits/analytics", get(|| async { Redirect::permanent("/ragbits/admin/analytics") }))
        .route("/ragbits/analytics/", get(|| async { Redirect::permanent("/ragbits/admin/analytics") }))
}

async fn asset(Path(path): Path<String>) -> Response {
    asset_response(path)
}

fn asset_response(path: String) -> Response {
    let requested = if path.is_empty() { "index.html" } else { path.as_str() };
    // Unknown extensionless paths are client-side routes. Missing concrete assets stay a 404 so a
    // stale HTML/asset mismatch is visible rather than answered with HTML as JavaScript.
    let file = DIST.get_file(requested).or_else(|| {
        (!requested.rsplit('/').next().unwrap_or_default().contains('.'))
            .then(|| DIST.get_file("index.html"))
            .flatten()
    });
    let Some(file) = file else {
        return (StatusCode::NOT_FOUND, "admin asset not found\n").into_response();
    };
    let mime = mime_guess::from_path(file.path()).first_or_octet_stream();
    ([(header::CONTENT_TYPE, mime.as_ref())], file.contents()).into_response()
}

pub async fn home() -> Response {
    Redirect::temporary("/ragbits/admin/").into_response()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_asset_referenced_by_the_embedded_html_exists() {
        let html = DIST.get_file("index.html").unwrap().contents_utf8().unwrap();
        let mut count = 0;
        for attribute in ["src=\"", "href=\""] {
            for part in html.split(attribute).skip(1) {
                let url = part.split('"').next().unwrap();
                if let Some(path) = url.strip_prefix("/ragbits/admin/") {
                    count += 1;
                    assert!(
                        DIST.get_file(path).is_some(),
                        "embedded console asset missing: {path}"
                    );
                }
            }
        }
        assert!(count >= 2, "expected the console's script and stylesheet");
    }
}
