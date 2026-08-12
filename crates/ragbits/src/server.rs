//! The launcher server: admin surface + reverse proxy, supervising registered agents.

use std::sync::Arc;

use anyhow::{Context, Result};
use axum::middleware;
use axum::routing::{any, get, post};
use axum::Router;
use tokio::sync::RwLock;
use tracing::{info, warn};

use crate::config::Config;
use crate::proxy::{self, HttpClient};
use crate::supervisor::Supervisor;
use crate::{admin, analytics, brand};

#[derive(Clone)]
pub struct AppState {
    /// The live registry: submissions through the admin API mutate it (and persist it), so it is
    /// no longer a boot-time snapshot. Handlers take a short read lock and clone what they need.
    pub config: Arc<RwLock<Config>>,
    /// The port this server bound at boot — fixed for the process lifetime, so it lives outside
    /// the lock.
    pub server_port: u16,
    pub supervisor: Arc<Supervisor>,
    pub client: HttpClient,
    /// When `up` started; the home page reports it as uptime.
    pub started: std::time::Instant,
    pub admin_auth: Option<crate::config::AdminAuthConfig>,
    pub admin_token: Arc<str>,
}

/// `ragbits up`: start autostart agents, serve admin + proxy, tear every child down on ctrl-c or
/// SIGTERM. The foreground of `ragbits up` and the child of `ragbits up --daemon` are the same code
/// path — the daemon variant only detaches the process (see `daemon`), it does not change what
/// runs.
pub async fn up(mut config: Config) -> Result<()> {
    crate::config::validate_revisions(&config)?;
    // Every revision replica gets a persisted port before anything spawns or routes — the same
    // "written into the registry, no silent reallocation" rule as the agent's own port.
    if crate::config::ensure_revision_ports(&mut config)? {
        crate::config::save(&config)?;
    }
    if !config.server.bind.is_loopback() {
        if config.server.admin_auth.is_none() {
            anyhow::bail!("a non-loopback server.bind requires server.admin_auth");
        }
        if config.server.public_url.is_none() {
            anyhow::bail!("a non-loopback server.bind requires server.public_url");
        }
    }
    if let Some(auth) = &config.server.admin_auth {
        auth.validate()?;
    }
    let client = proxy::http_client();
    let server_port = config.server.port;
    let bind = config.server.bind;
    let admin_auth = config.server.admin_auth.clone();
    let admin_token: Arc<str> =
        (0..32).map(|_| format!("{:02x}", rand::random::<u8>())).collect::<String>().into();
    let supervisor = Supervisor::new(
        client.clone(),
        server_port,
        admin_token.clone(),
        config.server.public_url.clone(),
    );
    let autostart: Vec<(String, crate::config::AgentRecord)> = config
        .agents
        .iter()
        .filter(|(_, record)| record.autostart)
        .map(|(name, record)| (name.clone(), record.clone()))
        .collect();
    let state = AppState {
        config: Arc::new(RwLock::new(config)),
        server_port,
        supervisor: supervisor.clone(),
        client,
        started: std::time::Instant::now(),
        admin_auth,
        admin_token,
    };

    for (name, record) in &autostart {
        match supervisor.start(name, record).await {
            Ok(()) => {
                if let Err(err) = supervisor.await_healthy(name, record).await {
                    warn!(agent = %name, "not healthy: {err:#}");
                } else {
                    // The launcher route, not the upstream — a unix-socket agent has no port of
                    // its own to browse to.
                    info!(agent = %name, "chat at {}", crate::config::chat_url_at(
                        name, record, server_port, state.config.read().await.server.public_url.as_deref()
                    ));
                }
            }
            Err(err) => warn!(agent = %name, "failed to start: {err:#}"),
        }
    }

    let admin_router = Router::new()
        // The launcher's own home page lives at the root; agents are one path segment deep, so
        // the routes never collide. `/admin` stays as an alias for muscle memory.
        .route("/", get(crate::admin_ui::home))
        .route("/admin", get(|| async { axum::response::Redirect::permanent("/") }))
        .route("/ragbits/api/agents", get(admin::list_agents).post(admin::submit_agent))
        .route("/ragbits/api/overview", get(admin::overview))
        .route("/ragbits/api/agents/{name}", get(admin::agent_details))
        .route("/ragbits/api/agents/{name}/start", post(admin::start_agent))
        .route("/ragbits/api/agents/{name}/stop", post(admin::stop_agent))
        .route("/ragbits/api/agents/{name}/logs", get(admin::agent_logs))
        .route("/ragbits/api/agents/{name}/users", get(admin::agent_users))
        .route(
            "/ragbits/api/agents/{name}/users/{user_id}",
            axum::routing::patch(admin::update_agent_user),
        )
        .route("/ragbits/api/me", get(admin::me))
        .merge(crate::admin_ui::routes())
        // The analytics dashboard is cross-tenant and belongs under the same admin gate.
        .merge(analytics::routes())
        .route_layer(middleware::from_fn_with_state(
            state.clone(),
            crate::admin_auth::require_admin,
        ));

    let router = Router::new()
        .route("/health", get(|| async { "ok\n" }))
        .merge(admin_router)
        // Everything else is an agent route: /{agent} and /{agent}/{*rest}.
        .route("/{agent}", any(proxy::proxy_to_agent))
        .route("/{agent}/", any(proxy::proxy_to_agent))
        .route("/{agent}/{*rest}", any(proxy::proxy_to_agent))
        .with_state(state.clone());

    let port = server_port;
    let listener = tokio::net::TcpListener::bind((bind, port))
        .await
        .with_context(|| format!("binding {bind}:{port} (is another {} running?)", brand::BRAND))?;
    info!("{} serving on http://{bind}:{port}", brand::BRAND_DISPLAY);

    axum::serve(listener, router.into_make_service_with_connect_info::<std::net::SocketAddr>())
        .with_graceful_shutdown(async {
            // SIGTERM alongside ctrl-c: `ragbits down` (and any service manager) stops the daemon
            // with SIGTERM, and that path must run the same agent teardown — a launcher exit that
            // leaks agent process groups violates the cancellation rule.
            let mut term =
                tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
                    .expect("installing a SIGTERM handler");
            tokio::select! {
                _ = tokio::signal::ctrl_c() => {}
                _ = term.recv() => {}
            }
            info!("shutting down — stopping agents");
        })
        .await?;
    // After the listener winds down, tear every agent's process group down (cancellation rule:
    // launcher exit never leaks agent processes).
    supervisor.stop_all().await;
    Ok(())
}
