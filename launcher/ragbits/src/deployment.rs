//! Local discovery must identify the deployment before sending credentials or mutations.
use anyhow::{bail, Context, Result};
use axum::{
    extract::Request,
    middleware::Next,
    response::{IntoResponse, Response},
};
use sha2::{Digest, Sha256};

pub const HEADER: &str = "x-ragbits-deployment";

pub fn id() -> Result<String> {
    let home = crate::config::home_dir()?;
    Ok(format!("{:x}", Sha256::digest(home.as_os_str().as_encoded_bytes())))
}

pub async fn guard(
    axum::extract::State(deployment_id): axum::extract::State<String>,
    request: Request,
    next: Next,
) -> Response {
    if let Some(expected) = request.headers().get(HEADER) {
        if Some(deployment_id.as_str()) != expected.to_str().ok() {
            return (axum::http::StatusCode::CONFLICT, "different ragbits deployment\n")
                .into_response();
        }
    }
    next.run(request).await
}

/// None means no listener; an occupied port belonging to anything else is an error.
pub async fn probe(port: u16) -> Result<Option<u32>> {
    Ok(discover(port, None).await?.map(|(pid, _)| pid))
}

/// What a launcher tells a reader of its private state about its project.
#[derive(serde::Deserialize)]
pub struct ProjectAnswer {
    pub state: String,
    /// Why the project is not healthy, when its last start says.
    #[serde(default)]
    pub problem: Option<String>,
    #[serde(default)]
    pub warnings: Vec<String>,
    /// The link that creates the application owner, while it can still be used. A credential: `up
    /// --daemon` shows it on a terminal, and `status` leaves it out.
    #[serde(default)]
    pub owner_setup: Option<String>,
}

pub async fn project_answer(port: u16, pid: u32, generation: &str) -> Result<ProjectAnswer> {
    anyhow::ensure!(probe(port).await? == Some(pid), "launcher identity changed");
    let (found, response) =
        discover(port, Some(generation)).await?.context("launcher is not listening")?;
    anyhow::ensure!(found == pid, "a different launcher is running");
    serde_json::from_value(response).context("missing local project state")
}

async fn discover(port: u16, generation: Option<&str>) -> Result<Option<(u32, serde_json::Value)>> {
    let client = reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(std::time::Duration::from_secs(if generation.is_some() { 10 } else { 2 }))
        .build()?;
    let mut request = client.get(format!("http://127.0.0.1:{port}/ragbits/deployment"));
    if let Some(generation) = generation {
        request = request.header(crate::daemon::STATUS_HEADER, generation);
    }
    let response = match request.send().await {
        Ok(response) => response,
        Err(err) if err.is_connect() => return Ok(None),
        Err(err) => return Err(err).context("checking the local deployment"),
    };
    if !response.status().is_success() {
        bail!("port {port} does not identify this deployment; set a separate server.port");
    }
    let value: serde_json::Value =
        response.json().await.context("port is not a ragbits deployment")?;
    if value["id"].as_str() != Some(id()?.as_str()) {
        bail!(
            "port {port} belongs to another deployment; set a separate server.port in {}",
            crate::config::config_path()?.display()
        );
    }
    let pid = value["pid"]
        .as_u64()
        .and_then(|pid| u32::try_from(pid).ok())
        .context("deployment did not identify its process")?;
    Ok(Some((pid, value)))
}

pub async fn require(port: u16) -> Result<()> {
    if probe(port).await?.is_none() {
        bail!("this deployment is not running; run `ragbits up` first");
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::{body::Body, routing::post, Router};
    use std::sync::{
        atomic::{AtomicUsize, Ordering},
        Arc,
    };
    use tower::ServiceExt;

    #[tokio::test]
    async fn wrong_deployment_is_rejected_before_mutation() {
        let writes = Arc::new(AtomicUsize::new(0));
        let count = writes.clone();
        let app = Router::new()
            .route(
                "/write",
                post(move || async move {
                    count.fetch_add(1, Ordering::SeqCst);
                    "ok"
                }),
            )
            .layer(axum::middleware::from_fn_with_state("this-project".to_string(), guard));
        let request = Request::builder()
            .method("POST")
            .uri("/write")
            .header(HEADER, "another-project")
            .body(Body::empty())
            .unwrap();
        assert_eq!(app.clone().oneshot(request).await.unwrap().status(), 409);
        assert_eq!(writes.load(Ordering::SeqCst), 0);
        let request = Request::builder()
            .method("POST")
            .uri("/write")
            .header(HEADER, "this-project")
            .body(Body::empty())
            .unwrap();
        assert_eq!(app.oneshot(request).await.unwrap().status(), 200);
        assert_eq!(writes.load(Ordering::SeqCst), 1);
    }

    #[tokio::test]
    async fn local_discovery_refuses_another_project_on_the_configured_port() {
        let app = Router::new().route(
            "/ragbits/deployment",
            axum::routing::get(|| async {
                axum::Json(serde_json::json!({"id": "foreign", "pid": 123}))
            }),
        );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let task = tokio::spawn(async move {
            axum::serve(listener, app).await.unwrap();
        });
        assert!(probe(port).await.unwrap_err().to_string().contains("another deployment"));
        task.abort();
    }
}
