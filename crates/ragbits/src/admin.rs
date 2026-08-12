//! The launcher's own surface: authenticated `/ragbits/api/*` JSON for the CLI and React console.
//! Remote access is guarded by `admin_auth`; loopback keeps the local-development principal.

use axum::extract::{Extension, Path, Query, State};
use axum::http::{Method, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::Json;
use serde::Deserialize;

use crate::brand;
use crate::config::agent_log_path;
use crate::server::AppState;

pub async fn me(
    Extension(principal): Extension<crate::admin_auth::AdminPrincipal>,
) -> Json<serde_json::Value> {
    Json(serde_json::json!(principal))
}

/// Everything the home page shows besides the agent list: overall stats and the (read-only)
/// launcher settings. Settings are edited in config.toml / via the CLI, so the page only points
/// at them.
pub async fn overview(State(state): State<AppState>) -> Json<serde_json::Value> {
    // Clone the registry out of the lock before the health probes — each probe can take up to
    // its 2s timeout, and a submission must not wait behind that.
    let agents = state.config.read().await.agents.clone();
    let mut running = 0usize;
    for (name, record) in &agents {
        if state.supervisor.state(name, record).await == crate::supervisor::AgentState::Healthy {
            running += 1;
        }
    }
    let home = crate::config::home_dir().map(|p| p.display().to_string()).unwrap_or_default();
    let config_path =
        crate::config::config_path().map(|p| p.display().to_string()).unwrap_or_default();
    Json(serde_json::json!({
        "stats": {
            "agents": agents.len(),
            "running": running,
            "uptime_secs": state.started.elapsed().as_secs(),
        },
        "settings": {
            "version": env!("CARGO_PKG_VERSION"),
            "server_port": state.server_port,
            "home_dir": home,
            "config_path": config_path,
        },
        "docs_url": brand::DOCS_URL,
    }))
}

pub async fn list_agents(State(state): State<AppState>) -> Json<serde_json::Value> {
    let config = state.config.read().await;
    let registry = config.agents.clone();
    let public_url = config.server.public_url.clone();
    drop(config);
    let mut agents = Vec::new();
    for (name, record) in &registry {
        let agent_state = state.supervisor.state(name, record).await;
        agents.push(serde_json::json!({
            "name": name,
            "framework": record.framework,
            "port": record.port,
            "socket": record.socket,
            "path": record.path,
            "autostart": record.autostart,
            "state": agent_state,
            "chat_url": crate::config::chat_url_at(name, record, state.server_port, public_url.as_deref()),
            "chat_label": match &record.domain {
                Some(domain) => domain.clone(),
                None => format!("/{name}/"),
            },
        }));
    }
    Json(serde_json::json!({ "agents": agents }))
}

/// One agent in full: the registry record, live state, and — when the agent answers — its own
/// `/api/config`, which is where installed serve extensions announce themselves (`features`),
/// along with auth, connections, and UI configuration. The launcher reports it verbatim under
/// `live`; a stopped or unreachable agent yields `live: null`.
pub async fn agent_details(State(state): State<AppState>, Path(name): Path<String>) -> Response {
    let Some(record) = state.config.read().await.agents.get(&name).cloned() else {
        return (StatusCode::NOT_FOUND, "unknown agent\n").into_response();
    };
    let record = &record;
    let agent_state = state.supervisor.state(&name, record).await;
    let live = match agent_state {
        crate::supervisor::AgentState::Healthy => {
            match state.supervisor.healthy_upstream(&name, record).await {
                Some(upstream) => fetch_agent_config(&state.client, &upstream).await,
                None => None,
            }
        }
        _ => None,
    };
    Json(serde_json::json!({
        "name": name,
        "state": agent_state,
        "chat_url": crate::config::chat_url_at(
            &name,
            record,
            state.server_port,
            state.config.read().await.server.public_url.as_deref(),
        ),
        "log_path": agent_log_path(&name).map(|p| p.display().to_string()).ok(),
        "config": {
            "path": record.path,
            "framework": record.framework,
            "command": record.command,
            "port": record.port,
            "socket": record.socket,
            "autostart": record.autostart,
            "env_file": record.env_file,
            "domain": record.domain,
            "revisions": record.revisions,
        },
        "live": live,
    }))
    .into_response()
}

/// The agent server's `GET /api/config`, or `None` when it can't be fetched — details must
/// degrade to registry-only, never error, when the agent is mid-start or misbehaving.
pub async fn agent_users(State(state): State<AppState>, Path(name): Path<String>) -> Response {
    forward_project_admin(&state, &name, Method::GET, "/api/auth/admin/users", None).await
}

pub async fn update_agent_user(
    State(state): State<AppState>,
    Path((name, user_id)): Path<(String, String)>,
    Json(body): Json<serde_json::Value>,
) -> Response {
    if user_id.is_empty()
        || !user_id.chars().all(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '_' | '-' | '.'))
    {
        return (StatusCode::UNPROCESSABLE_ENTITY, "invalid user id\n").into_response();
    }
    let path = format!("/api/auth/admin/users/{user_id}");
    forward_project_admin(&state, &name, Method::PATCH, &path, Some(body)).await
}

async fn forward_project_admin(
    state: &AppState,
    name: &str,
    method: Method,
    path: &str,
    body: Option<serde_json::Value>,
) -> Response {
    use http_body_util::BodyExt;
    let Some(record) = state.config.read().await.agents.get(name).cloned() else {
        return (StatusCode::NOT_FOUND, "unknown project\n").into_response();
    };
    // A reachable instance's upstream, not the record's: a revisioned project has several. Its
    // user directory lives in that instance's own database — the fragmentation caveat is the
    // revisions ADR's, not this handler's.
    let Some(upstream) = state.supervisor.healthy_upstream(name, &record).await else {
        return (StatusCode::SERVICE_UNAVAILABLE, "project is not running\n").into_response();
    };
    let Ok(uri) = upstream.uri(path) else {
        return (StatusCode::INTERNAL_SERVER_ERROR, "invalid project admin URI\n").into_response();
    };
    let payload = body.map(|value| value.to_string()).unwrap_or_default();
    let request = hyper::Request::builder()
        .method(method)
        .uri(uri)
        .header("authorization", format!("Bearer {}", state.admin_token))
        .header("content-type", "application/json")
        .body(axum::body::Body::from(payload));
    let Ok(request) = request else {
        return (StatusCode::INTERNAL_SERVER_ERROR, "cannot build project request\n")
            .into_response();
    };
    let response = match tokio::time::timeout(
        std::time::Duration::from_secs(5),
        state.client.request(request),
    )
    .await
    {
        Ok(Ok(response)) => response,
        _ => {
            return (StatusCode::BAD_GATEWAY, "project admin endpoint did not answer\n")
                .into_response()
        }
    };
    let status = response.status();
    let bytes = match response.into_body().collect().await {
        Ok(body) => body.to_bytes(),
        Err(_) => return (StatusCode::BAD_GATEWAY, "invalid project response\n").into_response(),
    };
    (status, [("content-type", "application/json")], bytes).into_response()
}

async fn fetch_agent_config(
    client: &crate::proxy::HttpClient,
    upstream: &crate::upstream::Upstream,
) -> Option<serde_json::Value> {
    use http_body_util::BodyExt;

    let uri: hyper::Uri = upstream.uri("/api/config").ok()?;
    let request = hyper::Request::builder()
        .method(hyper::Method::GET)
        .uri(uri)
        .body(axum::body::Body::empty())
        .ok()?;
    let response = tokio::time::timeout(std::time::Duration::from_secs(2), client.request(request))
        .await
        .ok()?
        .ok()?;
    if !response.status().is_success() {
        return None;
    }
    let bytes = response.into_body().collect().await.ok()?.to_bytes();
    serde_json::from_slice(&bytes).ok()
}

pub async fn start_agent(State(state): State<AppState>, Path(name): Path<String>) -> Response {
    let Some(record) = state.config.read().await.agents.get(&name).cloned() else {
        return (StatusCode::NOT_FOUND, "unknown agent\n").into_response();
    };
    match state.supervisor.start(&name, &record).await {
        Ok(()) => Json(serde_json::json!({"status": "starting"})).into_response(),
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response(),
    }
}

/// `POST /ragbits/api/agents`: submit an agent to the *running* server — register it in the live
/// registry, persist the registry file, and (unless `start: false`) start it and wait for its
/// `/health`. This is what lets a daemonized launcher pick up new agents without a restart;
/// `ragbits submit` is its CLI face.
pub async fn submit_agent(
    State(state): State<AppState>,
    Json(request): Json<SubmitRequest>,
) -> Response {
    let spec = request.agent;
    let start = request.start;
    let (name, record) = {
        // Resolve and persist under the write lock, so two concurrent submissions cannot
        // allocate the same port or interleave their registry saves.
        let mut config = state.config.write().await;
        let (name, record) = match crate::config::resolve_record(&config, spec) {
            Ok(resolved) => resolved,
            Err(err) => {
                return (StatusCode::UNPROCESSABLE_ENTITY, format!("{err:#}\n")).into_response()
            }
        };
        config.agents.insert(name.clone(), record.clone());
        if let Err(err) = crate::config::save(&config) {
            // The registry file is the durable record; a submission that only lives in memory
            // would silently vanish on restart. Roll back and refuse.
            config.agents.remove(&name);
            return (StatusCode::INTERNAL_SERVER_ERROR, format!("saving the registry: {err:#}\n"))
                .into_response();
        }
        (name, record)
    };

    let mut agent_state = crate::supervisor::AgentState::Stopped;
    if start {
        if let Err(err) = state.supervisor.start(&name, &record).await {
            return (
                StatusCode::INTERNAL_SERVER_ERROR,
                format!("registered, but failed to start: {err:#}\n"),
            )
                .into_response();
        }
        agent_state = match state.supervisor.await_healthy(&name, &record).await {
            Ok(()) => crate::supervisor::AgentState::Healthy,
            Err(err) => {
                tracing::warn!(agent = %name, "submitted agent not healthy: {err:#}");
                crate::supervisor::AgentState::Starting
            }
        };
    }
    Json(serde_json::json!({
        "name": name,
        "port": record.port,
        "socket": record.socket,
        "upstream": record.upstream().to_string(),
        "framework": record.framework,
        "state": agent_state,
        "chat_url": crate::config::chat_url_at(
            &name,
            &record,
            state.server_port,
            state.config.read().await.server.public_url.as_deref(),
        ),
        "log_path": agent_log_path(&name).map(|p| p.display().to_string()).ok(),
    }))
    .into_response()
}

#[derive(Deserialize)]
pub struct SubmitRequest {
    #[serde(flatten)]
    pub agent: crate::config::AgentSpec,
    /// Start the agent right after registering it (default). `false` registers only.
    #[serde(default = "default_start")]
    pub start: bool,
}

fn default_start() -> bool {
    true
}

pub async fn stop_agent(State(state): State<AppState>, Path(name): Path<String>) -> Response {
    let Some(record) = state.config.read().await.agents.get(&name).cloned() else {
        return (StatusCode::NOT_FOUND, "unknown agent\n").into_response();
    };
    match state.supervisor.stop(&name, &record).await {
        Ok(stopped) => {
            Json(serde_json::json!({"status": if stopped { "stopped" } else { "not-running" }}))
                .into_response()
        }
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response(),
    }
}

#[derive(Deserialize)]
pub struct LogsQuery {
    #[serde(default = "default_tail")]
    tail: usize,
}

fn default_tail() -> usize {
    200
}

pub async fn agent_logs(
    State(state): State<AppState>,
    Path(name): Path<String>,
    Query(query): Query<LogsQuery>,
) -> Response {
    if !state.config.read().await.agents.contains_key(&name) {
        return (StatusCode::NOT_FOUND, "unknown agent\n").into_response();
    }
    let path = match agent_log_path(&name) {
        Ok(path) => path,
        Err(err) => {
            return (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response()
        }
    };
    let content = std::fs::read_to_string(&path).unwrap_or_default();
    let tail: Vec<&str> = content.lines().rev().take(query.tail).collect();
    let tail: Vec<&str> = tail.into_iter().rev().collect();
    (StatusCode::OK, tail.join("\n") + "\n").into_response()
}
