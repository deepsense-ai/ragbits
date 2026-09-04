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
    let Some(record) = state.config.read().await.projects.get(&agent).cloned() else {
        return (StatusCode::NOT_FOUND, format!("unknown agent {agent:?}\n")).into_response();
    };

    // The chat UI is built with relative asset URLs, so the agent's root must carry its
    // trailing slash — `/travel` would resolve `./assets/...` against `/`, not `/travel/`.
    if rest.is_empty() && !request.uri().path().ends_with('/') {
        let query = request.uri().query().map(|q| format!("?{q}")).unwrap_or_default();
        return axum::response::Redirect::permanent(&format!("/{agent}/{query}")).into_response();
    }

    // Which instance answers: the cohort's assigned revision and rendezvous replica when
    // reachable, else the nearest reachable sibling (fail-safe over refusal). The choice is made
    // before the request body is touched — bodies stream un-buffered, so there is no safe retry
    // once the upstream request has begun.
    let (cohort_key, minted) = cohort(request.headers());
    let known = state.instances.get(&state.provider, &agent, &record).await;
    let candidates = crate::routing::candidates(&agent, &record, known, &cohort_key);
    // Set-Cookie only when the choice actually depends on the key — a single-instance agent
    // gets no launcher cookie, keeping its traffic byte-identical to today's.
    let minted = if candidates.len() > 1 { minted } else { None };
    let reachability = state.provider.timeouts().reachability;
    let Some(instance) = pick_reachable(&candidates, reachability).await else {
        return (StatusCode::NOT_FOUND, format!("unknown agent {agent:?}\n")).into_response();
    };

    let query = request.uri().query().map(|q| format!("?{q}")).unwrap_or_default();
    let uri: Uri = match instance.upstream.uri(&format!("/{rest}{query}")) {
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
            stamp_instance(&mut parts.headers, &instance, minted.as_deref());
            // Body::new streams the upstream chunks straight through — SSE frames flow as
            // produced, blob downloads never land in launcher memory.
            Response::from_parts(parts, Body::new(body))
        }
        Err(err) => (
            StatusCode::BAD_GATEWAY,
            format!("agent {agent:?} unreachable on {}: {err}\n", instance.upstream),
        )
            .into_response(),
    }
}

/// The request's cohort key, and the freshly minted value (to Set-Cookie) when it carried none.
fn cohort(headers: &HeaderMap) -> (String, Option<String>) {
    match crate::routing::cohort_from_headers(headers) {
        Some(key) => (key, None),
        None => {
            let minted = crate::routing::mint_cohort();
            (minted.clone(), Some(minted))
        }
    }
}

/// The first candidate that accepts a TCP connection. Only consulted between candidates — with
/// exactly one instance there is nothing to choose, so the single-instance path (including unix
/// sockets and externally-run agents) skips the probe and keeps its exact old behavior.
async fn pick_reachable(
    candidates: &[crate::routing::Instance],
    timeout: std::time::Duration,
) -> Option<crate::routing::Instance> {
    if candidates.len() <= 1 {
        return candidates.first().cloned();
    }
    for candidate in candidates {
        let Some((host, port)) = candidate.upstream.tcp_target() else {
            return Some(candidate.clone()); // a transport a bare connect cannot test
        };
        let connect = tokio::net::TcpStream::connect((host.as_str(), port));
        if tokio::time::timeout(timeout, connect).await.is_ok_and(|r| r.is_ok()) {
            return Some(candidate.clone());
        }
    }
    // Nothing answered the probe: dial the cohort's primary anyway so the client gets the
    // ordinary 502 naming the instance, the same failure it gets when a single agent is down.
    candidates.first().cloned()
}

/// Response stamps: which revision/instance served this request (observability, and the handle
/// tests grab), plus the cohort cookie when this request minted one. Path=/ on purpose — the
/// cohort is a launcher-wide identity for routing, unlike the per-agent session cookie.
fn stamp_instance(
    headers: &mut HeaderMap,
    instance: &crate::routing::Instance,
    minted: Option<&str>,
) {
    if let Ok(value) = HeaderValue::from_str(&instance.revision) {
        headers.insert("x-ragbits-revision", value);
    }
    if let Ok(value) = HeaderValue::from_str(&instance.id) {
        headers.insert("x-ragbits-instance", value);
    }
    if let Some(minted) = minted {
        let cookie = format!(
            "{}={minted}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Lax",
            crate::routing::COHORT_COOKIE
        );
        if let Ok(value) = HeaderValue::from_str(&cookie) {
            headers.append(hyper::header::SET_COOKIE, value);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::{Config, RevisionRecord};
    use axum::http::header::{COOKIE, SET_COOKIE};
    use http_body_util::BodyExt;
    use std::sync::Arc;

    /// A minimal one-request-per-connection HTTP backend that answers with its own tag, so a
    /// test can see which instance served a proxied request. Returns the port and an abort
    /// handle — aborting drops the listener, and the port starts refusing connections.
    async fn backend(tag: &'static str) -> (u16, tokio::task::JoinHandle<()>) {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        let listener = tokio::net::TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let task = tokio::spawn(async move {
            loop {
                let Ok((mut stream, _)) = listener.accept().await else { return };
                tokio::spawn(async move {
                    let mut buf = [0u8; 2048];
                    let _ = stream.read(&mut buf).await;
                    let body = tag.as_bytes();
                    let head = format!(
                        "HTTP/1.1 200 OK\r\ncontent-length: {}\r\nconnection: close\r\n\r\n",
                        body.len()
                    );
                    let _ = stream.write_all(head.as_bytes()).await;
                    let _ = stream.write_all(body).await;
                });
            }
        });
        (port, task)
    }

    fn state_with(config: Config) -> AppState {
        let client = http_client();
        // A registry of its own, in a directory that dies with the test: these tests never register
        // anything, but AppState carries the durable store — and the launcher's signing key with it.
        let registry = std::sync::Arc::new(
            crate::registry::Registry::open_at(
                tempfile::tempdir().unwrap().keep().join("registry.redb"),
            )
            .unwrap(),
        );
        let identity =
            Arc::new(crate::identity::LauncherIdentity::load_or_create(&registry).unwrap());
        AppState {
            registry,
            config: Arc::new(tokio::sync::RwLock::new(config)),
            server_port: 8000,
            provider: Arc::new(crate::provider::Provider::local(
                crate::provider::local::LocalProvider::new(
                    client.clone(),
                    8000,
                    identity.clone(),
                    None,
                    None,
                ),
            )),
            // Left empty on purpose: these tests exercise the miss path, where the view asks the
            // provider and records the answer — the same path a just-registered project takes.
            instances: crate::provider::InstanceView::default(),
            client,
            started: std::time::Instant::now(),
            admin_auth: None,
            identity,
            aggregate: None,
            aggregate_blobs: None,
            analytics_layouts: std::sync::Arc::new(crate::analytics_layout::Store::new(
                std::env::temp_dir().join("ragbits-proxy-test-layouts.json"),
            )),
        }
    }

    async fn proxied(state: &AppState, cookie: Option<&str>) -> Response {
        let mut request = Request::builder().method("GET").uri("/travel/health");
        if let Some(cookie) = cookie {
            request = request.header(COOKIE, cookie);
        }
        let request = request.body(Body::empty()).unwrap();
        let params = Path(vec![
            ("agent".to_string(), "travel".to_string()),
            ("rest".into(), "health".into()),
        ]);
        proxy_to_agent(State(state.clone()), params, request).await
    }

    async fn body_text(response: Response) -> String {
        let bytes = response.into_body().collect().await.unwrap().to_bytes();
        String::from_utf8_lossy(&bytes).into_owned()
    }

    /// The end-to-end contract of revisioned routing: a first request is assigned an instance
    /// and handed a cohort cookie; replaying the cookie lands on the same instance every time;
    /// and when that instance dies, the same cookie fails over to the surviving replica instead
    /// of surfacing a 502.
    #[tokio::test]
    async fn a_cohort_sticks_to_its_instance_and_fails_over_when_it_dies() {
        let (port_a, task_a) = backend("A").await;
        let (port_b, task_b) = backend("B").await;

        let mut config = Config::default();
        config.projects.insert(
            "travel".into(),
            crate::config::ProjectRecord {
                config: serde_json::Value::Null,
                path: std::path::PathBuf::from("/tmp/x"),
                framework: "pydantic_ai".into(),
                command: vec!["true".into()],
                port: 8101,
                socket: None,
                autostart: false,
                env_file: None,
                env: Default::default(),
                domain: None,
                revisions: vec![RevisionRecord {
                    config: serde_json::Value::Null,
                    id: "v1".into(),
                    weight: 1,
                    replicas: 2,
                    ports: vec![port_a, port_b],
                    path: None,
                    command: None,
                    env_file: None,
                }],
            },
        );
        let state = state_with(config);

        // First contact: routed somewhere, stamped, and given a cohort cookie.
        let response = proxied(&state, None).await;
        assert_eq!(response.status(), StatusCode::OK);
        let cookie = response
            .headers()
            .get(SET_COOKIE)
            .expect("first multi-instance response mints a cohort cookie")
            .to_str()
            .unwrap()
            .split(';')
            .next()
            .unwrap()
            .to_string();
        let instance =
            response.headers().get("x-ragbits-instance").unwrap().to_str().unwrap().to_string();
        let first = body_text(response).await;

        // Replaying the cookie is deterministic: same instance, same backend, no re-mint.
        for _ in 0..3 {
            let response = proxied(&state, Some(&cookie)).await;
            assert!(response.headers().get(SET_COOKIE).is_none());
            assert_eq!(
                response.headers().get("x-ragbits-instance").unwrap().to_str().unwrap(),
                instance
            );
            assert_eq!(body_text(response).await, first);
        }

        // Kill the sticky instance; the same cookie must land on the survivor, not on a 502.
        let (survivor, doomed) = if first == "A" { ("B", task_a) } else { ("A", task_b) };
        doomed.abort();
        let _ = doomed.await;
        let response = proxied(&state, Some(&cookie)).await;
        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(body_text(response).await, survivor);
    }

    /// A record without revisions takes the single-instance path: no probe, no cookie, no
    /// launcher-injected stamps beyond the instance headers — its traffic shape is unchanged.
    #[tokio::test]
    async fn a_legacy_agent_gets_no_cohort_cookie() {
        let (port, _task) = backend("solo").await;
        let mut config = Config::default();
        config.projects.insert(
            "travel".into(),
            crate::config::ProjectRecord {
                config: serde_json::Value::Null,
                path: std::path::PathBuf::from("/tmp/x"),
                framework: "pydantic_ai".into(),
                command: vec!["true".into()],
                port,
                socket: None,
                autostart: false,
                env_file: None,
                env: Default::default(),
                domain: None,
                revisions: Vec::new(),
            },
        );
        let state = state_with(config);

        let response = proxied(&state, None).await;
        assert_eq!(response.status(), StatusCode::OK);
        assert!(response.headers().get(SET_COOKIE).is_none());
        assert_eq!(body_text(response).await, "solo");
    }
}
