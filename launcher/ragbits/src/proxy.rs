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

/// The console's cookies are launcher identity and must never cross into an agent. The sessions
/// are root-scoped and the setup cookie rides every `/api` request (ADR 0148), so browsers send
/// them on agent routes too — a root project serves its own `/api/*` — and forwarding any of them
/// would hand an agent backend a credential for the launcher's own admin surface: the session is
/// a bearer, and the OIDC state is the only thing binding a sign-in to the browser that began it.
/// Exactly those names are removed; the rest of the cookie header — an agent's own session, the
/// cohort cookie — passes untouched.
fn strip_console_session(headers: &mut HeaderMap) {
    let kept: Vec<String> = headers
        .get_all(hyper::header::COOKIE)
        .iter()
        .filter_map(|value| value.to_str().ok())
        .flat_map(|value| value.split(';'))
        .map(str::trim)
        .filter(|pair| {
            pair.split_once('=').map(|(name, _)| !is_console_cookie(name)).unwrap_or(true)
        })
        .map(str::to_owned)
        .collect();
    headers.remove(hyper::header::COOKIE);
    if !kept.is_empty() {
        if let Ok(value) = hyper::header::HeaderValue::from_str(&kept.join("; ")) {
            headers.insert(hyper::header::COOKIE, value);
        }
    }
}

/// Whether a cookie name belongs to the console rather than to an agent. Trimmed and compared
/// case-sensitively, as cookie names are.
fn is_console_cookie(name: &str) -> bool {
    let name = name.trim();
    crate::admin_accounts::CONSOLE_COOKIES.contains(&name)
}

/// Drop any upstream `Set-Cookie` for one of the console's cookies, keeping the rest.
fn strip_console_set_cookie(headers: &mut HeaderMap) {
    let kept: Vec<hyper::header::HeaderValue> = headers
        .get_all(hyper::header::SET_COOKIE)
        .iter()
        .filter(|value| {
            value
                .to_str()
                .map(|text| {
                    text.split(';')
                        .next()
                        .and_then(|pair| pair.split_once('='))
                        .map(|(name, _)| !is_console_cookie(name))
                        .unwrap_or(true)
                })
                // A non-UTF-8 Set-Cookie cannot be inspected, so it does not pass: on this one
                // header, failing closed beats forwarding what we cannot read.
                .unwrap_or(false)
        })
        .cloned()
        .collect();
    headers.remove(hyper::header::SET_COOKIE);
    for value in kept {
        headers.append(hyper::header::SET_COOKIE, value);
    }
}

fn strip_hop_by_hop(headers: &mut HeaderMap) {
    for name in HOP_BY_HOP {
        headers.remove(*name);
    }
}

/// Console API namespaces stay local; the root project's remaining API routes are proxied.
fn is_launcher_api(path: &str) -> bool {
    const PREFIXES: &[&str] = &[
        "/api/admins",
        "/api/agents",
        "/api/aggregate",
        "/api/analytics/layouts",
        "/api/console",
        "/api/login",
        "/api/logout",
        "/api/me",
        "/api/overview",
        "/api/password",
        "/api/plugins",
        "/api/provider",
        "/api/registry",
        "/api/revocations",
        "/api/roles",
        "/api/session",
        "/api/setup",
        "/api/users",
    ];
    // Claimed as exact paths only: a root project's permissions extension serves
    // `/api/permissions/{me,scopes,roles,users}` beneath the console's catalog read, and the
    // widget's scope-gated controls stay shut when `/me` never reaches it.
    const EXACT: &[&str] = &["/api", "/api/permissions"];
    EXACT.contains(&path)
        || PREFIXES.iter().any(|prefix| {
            path == *prefix || path.strip_prefix(prefix).is_some_and(|rest| rest.starts_with('/'))
        })
}

pub async fn proxy_to_agent(
    State(state): State<AppState>,
    Path(params): Path<Vec<(String, String)>>,
    request: Request,
) -> Response {
    let root_agent = std::env::var("RAGBITS_ROOT_PROJECT").ok();
    let agent =
        params.iter().find(|(k, _)| k == "agent").map(|(_, v)| v.clone()).unwrap_or_default();
    let rest = params.iter().find(|(k, _)| k == "rest").map(|(_, v)| v.clone()).unwrap_or_default();
    let (agent, rest) = match &root_agent {
        Some(root) => (root.clone(), request.uri().path().trim_start_matches('/').to_owned()),
        None => (agent, rest),
    };

    // Console namespaces must not fall through to the project's SPA. A root project also
    // owns API routes (config, conversations, and application extensions), so `/api/*` as
    // a whole cannot be reserved for the launcher. Explicit launcher routes take precedence.
    let path = request.uri().path();
    let is_legacy_launcher_path = (path == "/ragbits" || path.starts_with("/ragbits/"))
        && !state.config.read().await.projects.contains_key("ragbits");
    if is_legacy_launcher_path
        || is_launcher_api(path)
        || (root_agent.is_none() && path.starts_with("/api/"))
        || path == "/admin"
        || path.starts_with("/admin/")
    {
        return (StatusCode::NOT_FOUND, format!("no launcher route at {path}\n")).into_response();
    }

    // Clone the record out of the read lock: the proxied request (an SSE stream, a blob
    // download) can live for minutes, and must not hold the registry locked for its duration.
    let Some(record) = state.config.read().await.projects.get(&agent).cloned() else {
        return (StatusCode::NOT_FOUND, format!("unknown agent {agent:?}\n")).into_response();
    };

    // The chat UI is built with relative asset URLs, so the agent's root must carry its
    // trailing slash — `/travel` would resolve `./assets/...` against `/`, not `/travel/`.
    if root_agent.is_none() && rest.is_empty() && !request.uri().path().ends_with('/') {
        let query = request.uri().query().map(|q| format!("?{q}")).unwrap_or_default();
        return axum::response::Redirect::permanent(&format!("/{agent}/{query}")).into_response();
    }

    // Which instance answers: the cohort's assigned revision and rendezvous replica when
    // reachable, else the nearest reachable sibling (fail-safe over refusal). The choice is made
    // before the request body is touched — bodies stream un-buffered, so there is no safe retry
    // once the upstream request has begun.
    let (cohort_key, minted) = cohort(request.headers());
    let discovered = state.instances.get(&state.provider, &agent, &record).await;
    let mut known = Vec::new();
    for instance in discovered {
        if state.provider.owns_instance(&instance).await {
            known.push(instance);
        }
    }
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

    let shared = crate::shared_auth::enabled(&state).await;
    let application_identity = if shared {
        match crate::shared_auth::current(&state, request.headers()) {
            Ok(identity) => identity,
            Err(_) => return StatusCode::SERVICE_UNAVAILABLE.into_response(),
        }
    } else {
        None
    };
    let (mut parts, body) = request.into_parts();
    parts.headers.remove(crate::shared_auth::ASSERTION);
    if let Some(identity) = application_identity {
        parts.headers.insert(
            crate::shared_auth::ASSERTION,
            state.identity.mint_user(&instance.id, &identity).parse().expect("signed assertion"),
        );
    }
    strip_hop_by_hop(&mut parts.headers);
    strip_console_session(&mut parts.headers);
    parts.headers.remove(hyper::header::HOST); // hyper sets the upstream host itself
    let prefix = if root_agent.is_some() { String::new() } else { format!("/{agent}") };
    if let Ok(prefix) = HeaderValue::from_str(&prefix) {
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
            // An agent must not set (or clear) any console cookie: the response lands on the
            // shared origin, a longer-path duplicate outranks the real cookie, and the operator
            // would silently start administering as whoever the agent chose (ADR 0070). Setting
            // the OIDC state is the same attack one step earlier — plant a state the agent knows
            // and the operator completes the *agent's* sign-in. Only those names are dropped; an
            // agent's own Set-Cookie passes.
            strip_console_set_cookie(&mut parts.headers);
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

    async fn state_with(config: Config) -> AppState {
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
        let local = crate::provider::local::LocalProvider::new(
            client.clone(),
            8000,
            identity.clone(),
            crate::project_config::ProjectHandoff::new(
                "http://127.0.0.1:8000".into(),
                identity.clone(),
            ),
            None,
            crate::config::StorageConfig::default(),
        );
        for (name, record) in &config.projects {
            for instance in crate::routing::instances(name, record) {
                local.attach_test_process(&instance.id).await;
            }
        }
        AppState {
            scheduler: crate::scheduler::for_tests(registry.clone(), identity.clone()),
            registry,
            config: Arc::new(tokio::sync::RwLock::new(config)),
            server_port: 8000,
            public_url: None,
            provider: Arc::new(crate::provider::Provider::local(local)),
            // Left empty on purpose: these tests exercise the miss path, where the view asks the
            // provider and records the answer — the same path a just-registered project takes.
            instances: crate::provider::InstanceView::default(),
            client,
            started: std::time::Instant::now(),
            admin_auth: None,
            identity,
            analytics_layouts: std::sync::Arc::new(crate::analytics_layout::Store::new(
                std::env::temp_dir().join("ragbits-proxy-test-layouts.json"),
            )),
            console_throttles: std::sync::Arc::new(crate::admin_accounts::Throttles::default()),
            console_providers: std::sync::Arc::new(
                crate::console_oidc::ConsoleProviders::build(&[]).unwrap(),
            ),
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

    #[test]
    fn root_project_api_routes_are_not_launcher_namespaces() {
        for path in [
            "/api/release-notes/latest",
            "/api/config",
            "/api/conversations",
            "/api/tools",
            "/api/user/preferences",
            "/api/scheduled-tasks",
            "/api/auth/config",
            // A root project's own OAuth flow; the launcher mounts these only with a console
            // provider configured, so they must otherwise fall through to the project.
            "/api/auth/login/google",
            "/api/auth/callback/google",
            "/api/users-custom",
            // The permissions extension's own routes, under the console's exact catalog path.
            "/api/permissions/me",
            "/api/permissions/scopes",
        ] {
            assert!(!is_launcher_api(path), "{path}");
        }
        for path in [
            "/api",
            "/api/permissions",
            "/api/aggregate/projects",
            "/api/agents/missing",
            "/api/console/missing",
            "/api/users",
            "/api/users/missing",
            "/api/analytics/layouts/missing",
        ] {
            assert!(is_launcher_api(path), "{path}");
        }
    }

    /// The end-to-end contract of revisioned routing: a first request is assigned an instance
    /// and handed a cohort cookie; replaying the cookie lands on the same instance every time;
    /// and when that instance dies, the same cookie fails over to the surviving replica instead
    /// of surfacing a 502.
    /// A console API path no launcher route claimed is the launcher's own 404 — not the root
    /// project's chat page, and not `unknown agent`. That mix-up is what made a stale console
    /// bundle look like a broken project.
    #[tokio::test]
    async fn a_launcher_path_is_never_handed_to_an_agent() {
        let state = state_with(Config::default()).await;
        let request = Request::builder()
            .method("GET")
            .uri("/api/aggregate/projects")
            .body(Body::empty())
            .unwrap();
        let params = Path(vec![
            ("agent".to_string(), "ragbits".to_string()),
            ("rest".into(), "api/aggregate/projects".into()),
        ]);
        let response = proxy_to_agent(State(state.clone()), params, request).await;
        assert_eq!(response.status(), StatusCode::NOT_FOUND);
        let body = response.into_body().collect().await.unwrap().to_bytes();
        assert_eq!(
            String::from_utf8_lossy(&body),
            "no launcher route at /api/aggregate/projects\n"
        );
    }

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
        let state = state_with(config).await;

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
    /// Both directions, one rule: a cookie the console owns never reaches an agent, and an agent
    /// never sets one. The OIDC state is here because it was the name the first cut forgot — the
    /// session was stripped, the state was forwarded, and a state an agent can read *and* plant is
    /// the whole login-CSRF binding handed to the attacker (ADR 0070).
    #[test]
    fn every_console_cookie_is_stripped_on_the_way_to_an_agent() {
        let mut headers = HeaderMap::new();
        headers.insert(
            hyper::header::COOKIE,
            "ragbits_admin_session=operator; ragbits_oidc_state=in-flight; agent_own=keep; cohort=keep"
                .parse()
                .unwrap(),
        );
        super::strip_console_session(&mut headers);
        let forwarded = headers.get(hyper::header::COOKIE).unwrap().to_str().unwrap();
        assert!(!forwarded.contains("ragbits_admin_session"), "session forwarded: {forwarded}");
        assert!(!forwarded.contains("ragbits_oidc_state"), "oidc state forwarded: {forwarded}");
        assert!(forwarded.contains("agent_own=keep"));
        assert!(forwarded.contains("cohort=keep"));
    }

    #[test]
    fn every_console_cookie_is_stripped_on_the_way_back_from_an_agent() {
        let mut headers = HeaderMap::new();
        for cookie in [
            "ragbits_admin_session=planted; Path=/ragbits",
            "ragbits_oidc_state=planted; Path=/api/auth/callback",
            "agent_own=fine; Path=/",
        ] {
            headers.append(hyper::header::SET_COOKIE, cookie.parse().unwrap());
        }
        super::strip_console_set_cookie(&mut headers);
        let kept: Vec<&str> = headers
            .get_all(hyper::header::SET_COOKIE)
            .iter()
            .map(|v| v.to_str().unwrap())
            .collect();
        assert_eq!(kept, vec!["agent_own=fine; Path=/"], "an agent set a console cookie");
    }

    /// The header with every console cookie removed must not be forwarded as an empty one.
    #[test]
    fn a_cookie_header_of_nothing_but_console_cookies_is_removed_entirely() {
        let mut headers = HeaderMap::new();
        headers.insert(
            hyper::header::COOKIE,
            "ragbits_admin_session=operator; ragbits_oidc_state=in-flight".parse().unwrap(),
        );
        super::strip_console_session(&mut headers);
        assert!(headers.get(hyper::header::COOKIE).is_none());
    }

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
        let state = state_with(config).await;

        let response = proxied(&state, None).await;
        assert_eq!(response.status(), StatusCode::OK);
        assert!(response.headers().get(SET_COOKIE).is_none());
        assert_eq!(body_text(response).await, "solo");

        // The listener still answers, but after stopping our child it is no longer ours.
        // A cached routing view must not keep forwarding requests to that port.
        let record = state.config.read().await.projects["travel"].clone();
        state.provider.stop("travel", &record).await.unwrap();
        assert_eq!(
            state.provider.state("travel", &record).await,
            crate::provider::ProjectState::Stopped
        );
        assert!(state.provider.healthy_upstream("travel", &record).await.is_none());
        assert_eq!(proxied(&state, None).await.status(), StatusCode::NOT_FOUND);
    }
}
