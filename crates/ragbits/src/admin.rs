//! The launcher's own surface: `/ragbits/api/*` JSON for the CLI and home page, `/` for humans.
//! Bound to 127.0.0.1 only and unauthenticated — a local dev tool. Any non-local bind must grow
//! auth first (hard requirement, not a TODO).

use axum::extract::{Path, Query, State};
use axum::http::StatusCode;
use axum::response::{Html, IntoResponse, Response};
use axum::Json;
use serde::Deserialize;

use crate::brand;
use crate::config::agent_log_path;
use crate::server::AppState;

const DASHBOARD: &str = include_str!("../assets/admin/index.html");

pub async fn dashboard() -> Html<String> {
    Html(
        DASHBOARD
            .replace("{{BRAND_DISPLAY}}", brand::BRAND_DISPLAY)
            .replace("{{DOCS_URL}}", brand::DOCS_URL),
    )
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
    let registry = state.config.read().await.agents.clone();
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
            "chat_url": crate::config::chat_url(name, record, state.server_port),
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
            fetch_agent_config(&state.client, &record.upstream()).await
        }
        _ => None,
    };
    Json(serde_json::json!({
        "name": name,
        "state": agent_state,
        "chat_url": crate::config::chat_url(&name, record, state.server_port),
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
        },
        "live": live,
    }))
    .into_response()
}

/// The agent server's `GET /api/config`, or `None` when it can't be fetched — details must
/// degrade to registry-only, never error, when the agent is mid-start or misbehaving.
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
        "chat_url": crate::config::chat_url(&name, &record, state.server_port),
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
    if !state.config.read().await.agents.contains_key(&name) {
        return (StatusCode::NOT_FOUND, "unknown agent\n").into_response();
    }
    match state.supervisor.stop(&name).await {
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
