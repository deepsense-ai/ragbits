//! Path-per-agent reverse proxy: `/{agent}/{*rest}` → the agent's upstream (loopback TCP port,
//! or a unix socket when the record is registered with one) at `/{rest}`.
//!
//! The passthrough must cover the Python server's full surface — `POST /agui` (SSE), `/api/*`,
//! `/blobs/*` (streamed bodies both ways), `/health`, and the statically hosted chat UI — so both
//! request and response bodies are streamed, never buffered, and no compression layer is mounted
//! on these routes. Disconnect propagation is free by construction: when the client drops, axum
//! drops the response future, hyper drops the upstream connection, and the Python server's
//! existing cancellation path fires (the constitution's cancellation rule, end to end).

use axum::body::Body;
use axum::extract::{Path, Request, State};
use axum::http::{HeaderMap, HeaderValue, StatusCode, Uri};
use axum::response::{IntoResponse, Response};
use hyper_util::client::legacy::Client;
use hyper_util::rt::TokioExecutor;

use crate::server::AppState;
use crate::upstream::AgentConnector;

pub type HttpClient = Client<AgentConnector, Body>;

pub fn http_client() -> HttpClient {
    Client::builder(TokioExecutor::new()).build(AgentConnector::new())
}

/// Hop-by-hop headers (RFC 9110 §7.6.1) never cross a proxy; everything else passes verbatim.
const HOP_BY_HOP: &[&str] = &[
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
];

fn strip_hop_by_hop(headers: &mut HeaderMap) {
    for name in HOP_BY_HOP {
        headers.remove(*name);
    }
}

pub async fn proxy_to_agent(
    State(state): State<AppState>,
    Path(params): Path<Vec<(String, String)>>,
    request: Request,
) -> Response {
    let agent =
        params.iter().find(|(k, _)| k == "agent").map(|(_, v)| v.clone()).unwrap_or_default();
    let rest = params.iter().find(|(k, _)| k == "rest").map(|(_, v)| v.clone()).unwrap_or_default();

    // Clone the record out of the read lock: the proxied request (an SSE stream, a blob
    // download) can live for minutes, and must not hold the registry locked for its duration.
    let Some(record) = state.config.read().await.agents.get(&agent).cloned() else {
        return (StatusCode::NOT_FOUND, format!("unknown agent {agent:?}\n")).into_response();
    };

    // The chat UI is built with relative asset URLs, so the agent's root must carry its
    // trailing slash — `/travel` would resolve `./assets/...` against `/`, not `/travel/`.
    if rest.is_empty() && !request.uri().path().ends_with('/') {
        let query = request.uri().query().map(|q| format!("?{q}")).unwrap_or_default();
        return axum::response::Redirect::permanent(&format!("/{agent}/{query}")).into_response();
    }

    let query = request.uri().query().map(|q| format!("?{q}")).unwrap_or_default();
    let uri: Uri = match record.upstream().uri(&format!("/{rest}{query}")) {
        Ok(uri) => uri,
        Err(_) => return (StatusCode::BAD_REQUEST, "unroutable path\n").into_response(),
    };

    let (mut parts, body) = request.into_parts();
    strip_hop_by_hop(&mut parts.headers);
    parts.headers.remove(hyper::header::HOST); // hyper sets the upstream host itself
    if let Ok(prefix) = HeaderValue::from_str(&format!("/{agent}")) {
        parts.headers.insert("x-forwarded-prefix", prefix);
    }

    let mut upstream = hyper::Request::builder().method(parts.method).uri(uri);
    if let Some(headers) = upstream.headers_mut() {
        *headers = parts.headers;
    }
    let upstream = match upstream.body(body) {
        Ok(request) => request,
        Err(err) => return (StatusCode::BAD_REQUEST, format!("{err}\n")).into_response(),
    };

    match state.client.request(upstream).await {
        Ok(response) => {
            let (mut parts, body) = response.into_parts();
            strip_hop_by_hop(&mut parts.headers);
            // Body::new streams the upstream chunks straight through — SSE frames flow as
            // produced, blob downloads never land in launcher memory.
            Response::from_parts(parts, Body::new(body))
        }
        Err(err) => (
            StatusCode::BAD_GATEWAY,
            format!("agent {agent:?} unreachable on {}: {err}\n", record.upstream()),
        )
            .into_response(),
    }
}
