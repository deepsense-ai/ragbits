//! The launcher server: admin surface + reverse proxy, supervising registered agents.

use std::sync::Arc;

use anyhow::{Context, Result};
use axum::middleware;
use axum::routing::{any, get, post};
use axum::Router;
use tokio::sync::RwLock;
use tracing::{info, warn};

use crate::config::Config;
use crate::provider::local::LocalProvider;
use crate::provider::{InstanceView, Provider, REFRESH_INTERVAL};
use crate::proxy::{self, HttpClient};
use crate::registry::Registry;
use crate::{admin, brand};

#[derive(Clone)]
pub struct AppState {
    /// Server settings, plus the live project map hydrated from [`AppState::registry`] at boot.
    /// Submissions through the admin API mutate it, so it is not a boot-time snapshot; handlers take
    /// a short read lock and clone what they need.
    pub config: Arc<RwLock<Config>>,
    /// Durable home of the project map. Every mutation writes here as well, so a registration made
    /// at runtime survives a restart — which `config.toml` cannot promise (@nb/adr/0031).
    pub registry: Arc<Registry>,
    /// The port this server bound at boot — fixed for the process lifetime, so it lives outside
    /// the lock.
    pub server_port: u16,
    /// The active execution provider — how projects are brought into existence and addressed.
    pub provider: Arc<Provider>,
    /// Where each project's instances answer, refreshed off the request path
    /// (`crate::provider::InstanceView`).
    pub instances: InstanceView,
    pub client: HttpClient,
    /// When `up` started; the home page reports it as uptime.
    pub started: std::time::Instant,
    pub admin_auth: Option<crate::config::AdminAuthConfig>,
    /// Signs the launcher's calls into a project's launcher-only routes (`crate::identity`).
    pub identity: Arc<crate::identity::LauncherIdentity>,
    /// Where an uploaded build context goes (`[provider.context_store]`); `None` refuses uploads.
    pub context_store: Option<Arc<crate::context_store::ContextStore>>,
    /// The aggregate's record when `[aggregate] enabled`: what the launcher's own analytics reads
    /// (`crate::analytics`) instead of relaying to an instance.
    pub aggregate: Option<Arc<dyn crate::aggregate::AggregateStore>>,
    /// Saved analytics dashboard layouts, per operator and shared.
    pub analytics_layouts: Arc<crate::analytics_layout::Store>,
}

/// `ragbits up`: start autostart agents, serve admin + proxy, tear every child down on ctrl-c or
/// SIGTERM. The foreground of `ragbits up` and the child of `ragbits up --daemon` are the same code
/// path — the daemon variant only detaches the process (see `daemon`), it does not change what
/// runs.
pub async fn up(mut config: Config) -> Result<()> {
    // Validate the declarations first, so a bad hand-edit or a bad `values.yaml` fails with a
    // message about the file it came from.
    crate::config::validate_revisions(&config)?;
    crate::config::validate_env(&config)?;

    // Claim the port before anything else happens.
    //
    // The autostart loop below starts one workload per project, and until `axum::serve` is running
    // there is nothing to stop them: `provider.stop_all()` runs only on this function's exit paths.
    // Binding after that loop turned an ordinary port clash — a second launcher, a container
    // publishing the same port — into a leak of every autostart project, and since the operator's
    // natural response is to retry, each attempt leaked another set.
    //
    // First, not merely before the loop: the port is the one precondition `up` cannot recover from,
    // so a launcher that cannot have it should also not have written to the registry or allocated a
    // revision port on its way to finding out. Connections arriving between this bind and `serve`
    // queue in the accept backlog rather than being refused, which the daemon's health poll already
    // tolerates — it retries on a timeout exactly as it retries on a refusal.
    let bind = config.server.bind;
    let server_port = config.server.port;
    let listener = tokio::net::TcpListener::bind((bind, server_port)).await.with_context(|| {
        format!("binding {bind}:{server_port} (is another {} running?)", brand::BRAND)
    })?;

    // `config.toml` declares what should exist; the registry records what does. Declared projects
    // the registry does not know yet are registered here — which is both the chart's declarative
    // path and the migration for a deployment whose projects have only ever lived in the file.
    let registry = Arc::new(Registry::open()?);
    let import = registry.import_declared(&config.projects)?;
    if !import.registered.is_empty() {
        info!(projects = ?import.registered, "registered from the declaration in config.toml");
    }
    for (name, reason) in &import.refused {
        warn!(project = %name, "declaration not applied: {reason}");
    }

    // A declaration that has done its job is withdrawn from the file, so what stays there is what
    // still wants attention. A chart that reseeds `config.toml` puts them back on the next pod
    // start, where they settle silently against the registrations they already produced.
    let consumed: std::collections::BTreeSet<&String> = import.consumed().collect();
    if !consumed.is_empty() {
        let mut file = config.clone();
        file.projects.retain(|name, _| !consumed.contains(name));
        crate::config::save(&file)?;
    }

    config.projects = registry.list()?;
    // Re-validated against the registry, not just the declaration: a record written by an earlier
    // launcher has not been through the checks above, and `validate_ports` is newer than the first
    // registries this code will meet.
    crate::config::validate_revisions(&config)?;
    crate::config::validate_env(&config)?;
    crate::config::validate_ports(&config)?;

    // Every revision replica gets a persisted port before anything spawns or routes — the same
    // "no silent reallocation" rule as the project's own port, now persisted where the registry
    // lives rather than in the declaration.
    if crate::config::ensure_revision_ports(&mut config)? {
        for (name, record) in &config.projects {
            registry.put(name, record)?;
        }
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
    let admin_auth = config.server.admin_auth.clone();
    let identity = Arc::new(crate::identity::LauncherIdentity::load_or_create(&registry)?);
    // The aggregate opens before any instance starts: an instance handed RAGBITS_AGGREGATE_URL
    // expects the route to answer, and a database that cannot open fails boot like a config that
    // cannot work.
    let mut aggregate_store: Option<Arc<dyn crate::aggregate::AggregateStore>> = None;
    let aggregate = if config.aggregate.enabled {
        let path = config.aggregate.path()?;
        let store: Arc<dyn crate::aggregate::AggregateStore> =
            Arc::new(crate::aggregate::sqlite::SqliteStore::open(&path)?);
        aggregate_store = Some(store.clone());
        let blobs_path = config.aggregate.blobs_path()?;
        let blobs = crate::aggregate::blobs::DiskBlobStore::open(&blobs_path)?;
        info!(path = %path.display(), blobs = %blobs_path.display(), "aggregate on (sqlite, disk blobs)");
        Some(crate::aggregate::AggregateService::new(
            store,
            Arc::new(blobs),
            identity.clone(),
            config.aggregate.max_blob_bytes(),
        ))
    } else {
        None
    };
    let handoff = aggregate.as_ref().map(|_| {
        crate::aggregate::AggregateHandoff::new(config.aggregate.url(server_port), identity.clone())
    });
    let provider = Arc::new(match &config.provider {
        crate::config::ProviderConfig::Local => Provider::local(LocalProvider::new(
            client.clone(),
            server_port,
            identity.clone(),
            handoff.clone(),
            config.server.public_url.clone(),
        )),
        // Reached before the listener binds: a provider that is down or speaks another contract
        // version fails boot, the way a config that cannot work does.
        crate::config::ProviderConfig::Remote(remote) => Provider::remote(
            crate::provider::remote::RemoteProvider::connect(
                remote,
                client.clone(),
                server_port,
                identity.clone(),
                handoff.clone(),
                config.server.public_url.clone(),
            )
            .await?,
        ),
    });
    // The context store is the remote provider's companion: only a provider that builds has a
    // use for an uploaded context, and the store's registry must be the one its builder pushes to.
    let context_store = match &config.provider {
        crate::config::ProviderConfig::Remote(remote) => match &remote.context_store {
            Some(store_config) if !provider.capabilities().build => {
                anyhow::bail!(
                    "provider.context_store is set ({}) but the {} provider does not build images; \
                     remove the section or point the launcher at a provider that builds",
                    store_config.registry,
                    provider.name()
                );
            }
            Some(store_config) => {
                let store = crate::context_store::ContextStore::new(store_config.clone())?;
                info!(registry = %store_config.registry, "build contexts are stored beside their images");
                Some(Arc::new(store))
            }
            None => None,
        },
        crate::config::ProviderConfig::Local => None,
    };
    // Every registered project has to be one the active provider can actually run — checked here
    // rather than as a surprise from the environment when an instance is created. Boot is the only
    // gate it needs: registration writes no revisions, so it cannot produce a record that fails.
    for (name, record) in &config.projects {
        provider.check_supported(name, record)?;
    }
    let instances = InstanceView::default();
    let autostart: Vec<(String, crate::config::ProjectRecord)> = config
        .projects
        .iter()
        .filter(|(_, record)| record.autostart)
        .map(|(name, record)| (name.clone(), record.clone()))
        .collect();
    let state = AppState {
        config: Arc::new(RwLock::new(config)),
        registry,
        server_port,
        provider: provider.clone(),
        instances: instances.clone(),
        client,
        started: std::time::Instant::now(),
        admin_auth,
        identity,
        context_store,
        aggregate: aggregate_store,
        analytics_layouts: Arc::new(crate::analytics_layout::Store::new(
            crate::config::analytics_layouts_path()?,
        )),
    };

    for (name, record) in &autostart {
        match provider.start(name, record).await {
            Ok(()) => {
                if let Err(err) = provider.await_healthy(name, record).await {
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

    // Seed the routing view before the listener opens, so the very first request routes from a
    // populated view rather than paying for a miss.
    state.instances.refresh_all(&state.provider, &*state.config.read().await).await;
    tokio::spawn(refresh_instances(state.clone()));
    if state.context_store.is_some() {
        tokio::spawn(attach_contexts(state.clone()));
    }

    let admin_router = Router::new()
        // The launcher's own home page lives at the root; agents are one path segment deep, so
        // the routes never collide. `/admin` stays as an alias for muscle memory.
        .route("/", get(crate::admin_ui::home))
        .route("/admin", get(|| async { axum::response::Redirect::permanent("/") }))
        .route(
            "/ragbits/api/agents",
            get(admin::list_agents)
                .post(admin::submit_agent)
                .layer(axum::extract::DefaultBodyLimit::max(context_upload_limit(&state))),
        )
        .route("/ragbits/api/overview", get(admin::overview))
        .route("/ragbits/api/provider", get(admin::provider))
        .route("/ragbits/api/registry", get(admin::registry))
        .route("/ragbits/api/plugins", get(admin::plugins))
        .route("/ragbits/api/agents/{name}", get(admin::agent_details).delete(admin::remove_agent))
        .route("/ragbits/api/agents/{name}/start", post(admin::start_agent))
        .route("/ragbits/api/agents/{name}/stop", post(admin::stop_agent))
        .route("/ragbits/api/agents/{name}/logs", get(admin::agent_logs))
        .route("/ragbits/api/agents/{name}/users", get(admin::agent_users))
        // The console reads a project's analytics through here, not through the public proxy path:
        // see `admin::agent_analytics_facts`.
        .route("/ragbits/api/agents/{name}/analytics/facts", get(admin::agent_analytics_facts))
        .route("/ragbits/api/agents/{name}/analytics/pulse", get(admin::agent_analytics_pulse))
        .route(
            "/ragbits/api/agents/{name}/users/{user_id}",
            axum::routing::patch(admin::update_agent_user),
        )
        .route("/ragbits/api/me", get(admin::me))
        .route("/ragbits/api/analytics/layouts/{project}", get(admin::analytics_layouts))
        .route(
            "/ragbits/api/analytics/layouts/{project}/{scope}",
            axum::routing::put(admin::save_analytics_layout).delete(admin::delete_analytics_layout),
        )
        .route(
            "/ragbits/api/revocations",
            get(admin::revocations).post(admin::revoke).delete(admin::restore),
        )
        .merge(crate::admin_ui::routes())
        .route_layer(middleware::from_fn_with_state(
            state.clone(),
            crate::admin_auth::require_admin,
        ));

    let router = Router::new()
        .route("/health", get(|| async { "ok\n" }))
        // Open on purpose: the device-code parameters a CLI needs *before* it can authenticate
        // (@nb/adr/0034). Nothing secret — a public client id and an issuer — and the edge has
        // to exempt this path from browser login for `ragbits login` to work at all.
        .route(crate::remote::CLI_AUTH_PATH, get(admin::cli_auth))
        .merge(admin_router)
        // The aggregate API instances replicate into (@nb/adr/0036): its own bearer check, never
        // the operator console's, and mounted ahead of the proxy so `/ragbits/aggregate/*` is
        // never mistaken for a project named `ragbits`.
        .merge(aggregate.map(crate::aggregate::AggregateService::router).unwrap_or_default())
        // Everything else is an agent route: /{agent} and /{agent}/{*rest}.
        .route("/{agent}", any(proxy::proxy_to_agent))
        .route("/{agent}/", any(proxy::proxy_to_agent))
        .route("/{agent}/{*rest}", any(proxy::proxy_to_agent))
        .with_state(state.clone());

    info!(
        "{} serving on http://{bind}:{server_port} (execution provider: {})",
        brand::BRAND_DISPLAY,
        state.provider.name()
    );

    let served =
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
            .await;
    // After the listener winds down, tear every agent's process group down (cancellation rule:
    // launcher exit never leaks agent processes) — on *every* exit path, not just the clean one.
    // `serve` returning an error is still a launcher exit, and propagating it with `?` before this
    // line would leak exactly what the graceful-shutdown path above exists to prevent.
    provider.stop_all().await;
    served?;
    Ok(())
}

/// Keep the routing view current without any request paying for it.
///
/// Registry changes refresh the affected project directly (`crate::admin`); this loop covers the
/// rest — an instance a provider changed on its own, or a mutation path that forgets to refresh.
/// Room for the largest context the store accepts plus the spec beside it; without a store, the
/// JSON body of a registration.
fn context_upload_limit(state: &AppState) -> usize {
    match &state.context_store {
        Some(store) => {
            usize::try_from(store.max_bytes()).unwrap_or(usize::MAX).saturating_add(1024 * 1024)
        }
        None => 2 * 1024 * 1024,
    }
}

/// Attach every stored build context to the image it was built into, once the provider reports
/// one (`get_project_status.revisions[].image`). The registry's referrers list is the record of
/// what is done; a context whose image is not built yet is simply tried again next tick. Runs for
/// the process lifetime, like `refresh_instances`, because a build ends long after the submit
/// request that stored its context has returned.
async fn attach_contexts(state: AppState) {
    const INTERVAL: std::time::Duration = std::time::Duration::from_secs(30);
    let Some(store) = state.context_store.clone() else { return };
    loop {
        tokio::time::sleep(INTERVAL).await;
        let projects: Vec<(String, Vec<(String, String)>)> = {
            let config = state.config.read().await;
            config
                .projects
                .iter()
                .map(|(name, record)| (name.clone(), crate::context_store::stored_contexts(record)))
                .filter(|(_, contexts)| contexts.iter().any(|(_, reference)| store.owns(reference)))
                .collect()
        };
        for (name, contexts) in projects {
            let status = match state.provider.status(&name).await {
                Ok(Some(status)) => status,
                Ok(None) => return,
                Err(err) => {
                    tracing::debug!(project = %name, "status for context attachment: {err:#}");
                    continue;
                }
            };
            for (revision, context) in
                contexts.into_iter().filter(|(_, reference)| store.owns(reference))
            {
                let Some(image) = status
                    .revisions
                    .iter()
                    .find(|r| r.revision_id == revision)
                    .and_then(|r| r.image.clone())
                else {
                    continue;
                };
                match store.is_attached(&context, &image).await {
                    Ok(true) => continue,
                    Ok(false) => {}
                    Err(err) => {
                        tracing::debug!(project = %name, "referrers of {image}: {err:#}");
                        continue;
                    }
                }
                match store.attach(&context, &image).await {
                    Ok(true) => {
                        info!(project = %name, revision, %image, "build context attached to its image")
                    }
                    Ok(false) => warn!(
                        project = %name,
                        %image,
                        "the registry stored the context's referrer manifest but did not acknowledge its \
                         subject (no OCI-Subject); it will not list the context as a referrer and will not \
                         delete it with the image — a registry without OCI 1.1 referrers support"
                    ),
                    Err(err) => {
                        warn!(project = %name, %image, "attaching the build context: {err:#}")
                    }
                }
            }
        }
    }
}

async fn refresh_instances(state: AppState) {
    loop {
        tokio::time::sleep(REFRESH_INTERVAL).await;
        let config = state.config.read().await.clone();
        state.instances.refresh_all(&state.provider, &config).await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A port clash must leave nothing behind.
    ///
    /// A regression guard for an ordering bug rather than a behaviour: `up` used to start every
    /// autostart project and *then* bind, so a second launcher — or a container publishing the same
    /// port — exited having started workloads nothing would ever stop, and every retry leaked
    /// another set. The assertion is about the side effect, not the error: the error was always
    /// right, it was what had already happened by the time it surfaced that was wrong.
    ///
    /// The registry file is the observable: `Registry::open` creates it, and it sits behind the
    /// bind now, so a clash must leave the home directory empty. Asserting only that the error says
    /// "binding" would pass against the broken ordering too — that error was never the problem.
    ///
    /// `RAGBITS_HOME` is process-global, so this would race any other test reading it. None does.
    #[tokio::test]
    async fn a_port_clash_exits_before_touching_anything() {
        let occupied = tokio::net::TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let port = occupied.local_addr().unwrap().port();
        let home =
            std::env::temp_dir().join(format!("ragbits-bind-test-{}-{port}", std::process::id()));
        std::fs::create_dir_all(&home).unwrap();
        std::env::set_var(crate::brand::ENV_HOME, &home);

        let mut config = Config::default();
        config.server.bind = std::net::IpAddr::V4(std::net::Ipv4Addr::LOCALHOST);
        config.server.port = port;

        let err = up(config).await.expect_err("binding an occupied port must fail");
        let registry = crate::registry::path().unwrap();
        let created = registry.exists();
        std::env::remove_var(crate::brand::ENV_HOME);
        std::fs::remove_dir_all(&home).ok();

        assert!(format!("{err:#}").contains("binding"), "unexpected error: {err:#}");
        assert!(
            !created,
            "the registry was opened before the port was claimed: {}",
            registry.display()
        );
    }
}
