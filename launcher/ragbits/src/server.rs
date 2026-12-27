//! The launcher server: operator console + reverse proxy for one configured project.

use std::path::PathBuf;
use std::sync::Arc;

use anyhow::{Context, Result};
use axum::middleware;
use axum::routing::{get, post};
use axum::Router;
use tokio::sync::RwLock;
use tracing::{info, warn};

use crate::config::{Config, ProjectRecord, ProviderConfig};
use crate::provider::local::{LocalProvider, StartReport};
use crate::provider::{InstanceView, Provider, REFRESH_INTERVAL};

use crate::proxy::{self, HttpClient};
use crate::registry::Registry;
use crate::{admin, brand};

#[derive(Clone)]
pub struct AppState {
    /// Server settings and the configured project. Operational handlers share this snapshot.
    pub config: Arc<RwLock<Config>>,
    /// Durable operator accounts, sessions, signing keys and runtime metadata.
    pub registry: Arc<Registry>,
    /// The port this server bound at boot — fixed for the process lifetime, so it lives outside
    /// the lock.
    pub server_port: u16,
    /// The browser-visible origin, fixed at boot like the port: the cross-site check compares
    /// `Origin` against this, never against the transport `Host` an edge rewrites.
    pub public_url: Option<String>,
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
    /// Saved analytics dashboard layouts, per operator and shared.
    pub analytics_layouts: Arc<crate::analytics_layout::Store>,
    /// Failed console-login windows (`crate::admin_accounts`): in-memory on purpose — the
    /// launcher is one process, so unlike the project side there is nothing to fragment across.
    pub console_throttles: Arc<crate::admin_accounts::Throttles>,
    /// Runtime scheduling and lifecycle coordination (`crate::scheduler`): the only caller of the
    /// execution provider's scoped-runtime calls, and what a project's host asks for a placement.
    pub scheduler: Arc<crate::scheduler::Scheduler>,
    /// The redirect sign-in providers the console offers (`crate::console_oidc`), in
    /// declared order — which is the order the sign-in screen offers them.
    pub console_providers: Arc<crate::console_oidc::ConsoleProviders>,
}

impl AppState {
    /// What `permissions` leaves a principal on this deployment. One deployment-wide rule applies
    /// on top of every role, override, edge assertion and break-glass grant: where `[project]`
    /// withholds conversation content, nobody may read it. Every place a principal's
    /// permissions are checked or reported goes through here.
    pub async fn withhold(&self, permissions: &mut crate::admin_roles::Permissions) {
        if self.config.read().await.withholds_conversations() {
            for permission in crate::admin_permissions::WITHHELD_WITH_CONVERSATIONS {
                permissions.deny_everywhere(permission);
            }
        }
    }
}

/// `ragbits up`: start autostart agents, serve admin + proxy, tear every child down on ctrl-c or
/// SIGTERM. The foreground of `ragbits up` and the child of `ragbits up --daemon` are the same code
/// path — the daemon variant only detaches the process (see `daemon`), it does not change what
/// runs. `foreground` only adds what a terminal is for: the project's log echoed into it, and the
/// addresses to open once the project answers.
pub async fn up(mut config: Config, foreground: bool) -> Result<()> {
    // Validate the declarations first, so a bad hand-edit or a bad `values.yaml` fails with a
    // message about the file it came from.
    crate::config::validate_revisions(&config)?;
    crate::config::validate_env(&config)?;

    // Claim the port before anything else happens.
    //
    // The autostart below starts the project's workload, and until `axum::serve` is running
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

    // Only operator/session state is durable here. Project settings always come from the file.
    if config.project_name().is_none() {
        let file = crate::config::config_path()?;
        let file = if file.exists() {
            file
        } else {
            crate::config::project_dir()?.join(crate::config::PROJECT_CONFIG_FILE)
        };
        anyhow::bail!(
            "no project here: run `{} up` in a directory with a server.py, or give [project] a \
             command in {}",
            brand::BRAND,
            file.display()
        );
    }
    let deployment_id = crate::deployment::id()?;
    let mut owner = crate::daemon::Owner::claim(&config, foreground).await?;
    let mut shutdown = Box::pin(owner.shutdown()?);
    let registry = Arc::new(Registry::open(&config.storage)?);
    tracing::info!(backend = config.storage.backend().as_str(), "launcher store opened");
    crate::config::validate_ports(&config)?;
    crate::config::validate_storage_execution(&config, None)?;
    crate::config::ensure_revision_ports(&mut config)?;
    if !config.server.bind.is_loopback() {
        if config.server.admin_auth.is_none() {
            anyhow::bail!("a non-loopback server.bind requires server.admin_auth");
        }
        if config.server.public_url.is_none() {
            anyhow::bail!("a non-loopback server.bind requires server.public_url");
        }
    }
    // Fresh ownership is established with a one-time setup capability.
    // The roles the accounts point at, seeded unconditionally and before any account is: an
    // account whose role row is missing grants nothing (`admin_roles::resolve`), so seeding only
    // alongside the bootstrap account would leave an edge-authenticated launcher — which skips the
    // account seed entirely — with no roles to assign anyone. Seeding is empty-table-only, so a
    // launcher whose operator has since deleted or rewritten the three does not get them back.
    crate::admin_roles::seed_roles_if_empty(&registry)?;
    // An in-place upgrade adds permissions to the catalogue that the seeded rows predate; the
    // rows nobody has edited are kept current so the new console pages need no manual grant.
    let extended = crate::admin_roles::extend_untouched_built_in_roles(&registry)?;
    if !extended.is_empty() {
        info!(
            "extended the seeded roles {} with the permissions this launcher added",
            extended.join(", ")
        );
    }
    // Shown in the summary, below everything a start logs. A detached launcher has no terminal of its
    // own: `up --daemon` asks it for the link, and the log keeps it for whoever comes later.
    let owner_token = crate::admin_accounts::owner_setup_token(&registry)?;
    let owner_link = owner_token
        .as_ref()
        .map(|token| format!("{}/ragbits/setup?token={token}", config.browser_url()));
    if let (false, Some(link)) = (foreground, &owner_link) {
        warn!("Create the application owner (expires in 30 minutes): {link}");
    }
    if !config.server.bind.is_loopback() && crate::admin_accounts::seeded_default_stands(&registry)?
    {
        anyhow::bail!(
            "the seeded default console password (admin / admin) is still in place; run with a \
             loopback bind, sign in, change it, and only then bind remotely"
        );
    }
    if let Some(auth) = &config.server.admin_auth {
        auth.validate()?;
    }
    // Built before the listener binds: two providers claiming one name, or a name that is not one
    // path-safe word, is a boot error rather than a login that silently reaches the wrong issuer.
    let mut provider_configs =
        config.server.console_auth.as_ref().map(|auth| auth.providers.clone()).unwrap_or_default();
    if let Some(crate::config::Project { record: project, .. }) = &config.project {
        let mut environment = std::collections::HashMap::new();
        if let Some(file) = &project.env_file {
            let path = std::path::Path::new(&project.path).join(file);
            environment.extend(crate::provider::local::read_env_file(&path)?);
        }
        environment.extend(project.env.clone());
        for provider in &mut provider_configs {
            for value in [&mut provider.issuer, &mut provider.client_id]
                .into_iter()
                .chain(provider.client_secret.iter_mut())
            {
                if let Some(name) =
                    value.strip_prefix("${").and_then(|value| value.strip_suffix('}'))
                {
                    if let Some(resolved) =
                        std::env::var(name).ok().or_else(|| environment.get(name).cloned())
                    {
                        *value = resolved;
                    }
                }
            }
        }
    }
    let console_providers =
        Arc::new(crate::console_oidc::ConsoleProviders::build(&provider_configs)?);
    {
        let mut providers: Vec<_> = console_providers.describe().into_iter().map(|provider|
            serde_json::json!({"name": provider["name"], "display_name": provider["display_name"], "kind": provider["kind"]})).collect();
        providers.push(serde_json::json!({"name": "password", "display_name": "Email address and password", "kind": "credentials"}));
        if let Some(project) = &mut config.project {
            project
                .record
                .env
                .insert("RAGBITS_AUTH_PROVIDERS".into(), serde_json::to_string(&providers)?);
        }
    }
    let client = proxy::http_client();
    let admin_auth = config.server.admin_auth.clone();
    let identity = Arc::new(crate::identity::LauncherIdentity::load_or_create(&registry)?);
    // An instance reads its own project's configuration from the launcher (`crate::project_config`).
    let project_handoff =
        crate::project_config::ProjectHandoff::new(config.instance_facing_url(), identity.clone());
    let provider = Arc::new(match &config.provider {
        crate::config::ProviderConfig::Local => Provider::local(LocalProvider::new(
            client.clone(),
            server_port,
            identity.clone(),
            project_handoff.clone(),
            config.server.public_url.clone(),
            config.storage.clone(),
        )),
        // Reached before the listener binds: a provider that is down or speaks another contract
        // version fails boot, the way a config that cannot work does.
        crate::config::ProviderConfig::Remote(remote) => Provider::remote(
            crate::provider::remote::RemoteProvider::connect(
                remote,
                client.clone(),
                server_port,
                identity.clone(),
                project_handoff.clone(),
                config.server.public_url.clone(),
            )
            .await?,
        ),
    });
    // Refuse unsupported configuration before starting the project.
    if let Some(crate::config::Project { name, record }) = &config.project {
        provider.check_supported(name, record)?;
    }
    // Before anything copies the record: from here on it says where the project really listens.
    if let (Provider::Local(local), Some(project)) = (provider.as_ref(), &mut config.project) {
        let chosen = project.record.revisions.is_empty()
            && std::env::var(brand::ENV_PROJECT_PORT).is_ok_and(|port| !port.is_empty());
        local.claim_ports(&project.name, &mut project.record, chosen).await?;
        owner.set_project(&config)?;
    }
    let instances = InstanceView::default();
    // Mode discovery, and the boot check left for the scheduler: a project configured for an
    // execution mode this provider does not run must fail here, not when a user's first turn is
    // silently served by a pool it was promised isolation from.
    let modes = crate::scheduler::advertised_modes(&provider).await;
    crate::config::validate_storage_execution(&config, Some(&modes))?;
    let scheduler = Arc::new(crate::scheduler::Scheduler::new(
        provider.clone(),
        Arc::new(crate::scheduler::ViewFleet::new(instances.clone())),
        Arc::new(crate::scheduler::state::RegistryOwnership::new(registry.clone())),
        identity.clone(),
        deployment_id.clone(),
        modes,
    ));
    let autostart: Option<(String, crate::config::ProjectRecord)> = config
        .project
        .clone()
        .filter(|project| project.record.autostart)
        .map(|project| (project.name, project.record));
    let public_url = config.server.public_url.clone();
    let state = AppState {
        config: Arc::new(RwLock::new(config)),
        registry: registry.clone(),
        server_port,
        public_url,
        provider: provider.clone(),
        instances: instances.clone(),
        client,
        started: std::time::Instant::now(),
        admin_auth,
        identity,
        analytics_layouts: Arc::new(crate::analytics_layout::Store::new(registry.clone())),
        console_throttles: Arc::new(crate::admin_accounts::Throttles::default()),
        scheduler,
        console_providers,
    };

    // Before anything starts: a project registered before this launcher could seed has never been
    // offered its own `annotations.json`, and an instance reads the document at boot. Every
    // project, not just the autostart ones — a stopped project is configurable too, which is half
    // the point of the launcher owning the record.
    {
        let project = state.config.read().await.project.clone();
        if let Some(crate::config::Project { name, record }) = &project {
            crate::admin::seed_annotations(&state, name, record).await;
        }
    }

    if foreground && matches!(state.config.read().await.provider, ProviderConfig::Local) {
        if let Some((name, record)) = &autostart {
            mirror_project_log(name, record)?;
        }
    }
    // Teardown runs for cancellation during warmup as well as late startup errors.
    let startup = async {
        if let Some((name, record)) = &autostart {
            match provider.start(name, record).await {
                Ok(()) => {
                    if let Err(err) = provider.await_healthy(name, record).await {
                        warn!(agent = %name, "not healthy: {err:#}");
                    } else {
                        // The launcher route, not the upstream — a unix-socket agent has no port of
                        // its own to browse to.
                        info!(agent = %name, "chat at {}", crate::config::chat_url_at(
                            server_port, state.config.read().await.server.public_url.as_deref()
                        ));
                    }
                }
                Err(err) => warn!(agent = %name, "failed to start: {err:#}"),
            }
        }

        if foreground {
            let report = match provider.as_ref() {
                Provider::Local(local) => local.report(),
                Provider::Remote(_) => Default::default(),
            };
            print_addresses(&*state.config.read().await, &report, owner_link.as_deref())?;
        }

        // Seed the routing view before the listener opens, so the very first request routes from a
        // populated view rather than paying for a miss.
        state.instances.refresh_all(&state.provider, &*state.config.read().await).await;
        owner.serving()?;
        Ok::<(), anyhow::Error>(())
    };
    let ready = tokio::select! {
        biased;
        _ = &mut shutdown => Ok(false),
        result = startup => result.map(|()| true),
    };
    if !matches!(ready, Ok(true)) {
        if let Err(err) = provider.stop_all().await {
            owner.shutdown_failed()?;
            return Err(err);
        }
        ready?;
        return Ok(());
    }
    tokio::spawn(refresh_instances(state.clone()));
    tokio::spawn(sweep_console_sessions(state.clone()));
    tokio::spawn(sweep_runtimes(state.clone()));

    let admin_router = admin_routes(&state);
    let admin_router = if crate::metrics::metrics_are_open() {
        admin_router
    } else {
        admin_router.merge(crate::metrics::routes().layer(middleware::from_fn_with_state(
            crate::admin_permissions::PROJECTS_READ,
            crate::admin_auth::require_permission,
        )))
    };

    // The console shell — HTML, JS, CSS — is served unauthenticated, and must be: it *is* the
    // sign-in screen. Behind the gate, a browser with no session gets a 401 body instead of the
    // page that would let it get one. The assets carry no data; every byte the console displays
    // comes from `/api/*`, which is gated.
    let console_router = crate::admin_ui::routes();

    let reported_id = deployment_id.clone();
    let generation = owner.generation();
    let status_state = state.clone();
    let owner_setup = Arc::new(owner_token.zip(owner_link));
    // Readiness and liveness, open like `/health` and beside it. `/health` stays what it
    // always was — "something is listening" — and `/ragbits/readyz` is the one that says whether to
    // send this launcher work and, when not, which of the store, the provider or a budget is the
    // reason. The metrics themselves are mounted below, behind the console permission unless the
    // deployment scrapes this port itself.
    let open_metrics = crate::metrics::metrics_are_open();
    let shared_routes = {
        Router::new()
            .route("/api/auth/user", get(crate::shared_auth::user))
            .route("/api/auth/authorize/{provider}", get(crate::shared_auth::authorize))
            .route("/api/auth/identities", get(crate::identity_links::mine))
            .merge(
                Router::new()
                    .route("/api/auth/login", post(admin::login))
                    .route("/api/auth/logout", post(admin::logout))
                    .route("/api/auth/link/{provider}", post(crate::identity_links::start))
                    .route_layer(middleware::from_fn_with_state(
                        state.clone(),
                        crate::admin_auth::refuse_cross_site,
                    )),
            )
    };
    let router = Router::new()
        .merge(shared_routes)
        .route("/health", get(|| async { "ok\n" }))
        .merge(crate::metrics::probes())
        .merge(if open_metrics { crate::metrics::routes() } else { Router::new() })
        .route(
            "/ragbits/deployment",
            get(move |headers: axum::http::HeaderMap| {
                let id = reported_id.clone();
                // Only readers of this launcher's private state may request a live
                // provider check. Nothing else from the admin listing is exposed.
                let local = headers
                    .get(crate::daemon::STATUS_HEADER)
                    .is_some_and(|value| value.as_bytes() == generation.as_bytes());
                let state = status_state.clone();
                let owner_setup = owner_setup.clone();
                async move {
                    let mut answer = serde_json::json!({"id": id, "pid": std::process::id()});
                    if local {
                        // Until it is used or expires. The generation proves the caller can read the
                        // private directory whose log already holds this link.
                        if let Some((token, link)) = owner_setup.as_ref() {
                            if crate::admin_accounts::owner_setup_valid(&state.registry, token)
                                .unwrap_or(false)
                            {
                                answer["owner_setup"] = serde_json::json!(link);
                            }
                        }
                        let project = state.config.read().await.project.clone();
                        if let Some(crate::config::Project { name, record }) = project {
                            answer["state"] = match state.provider.as_ref() {
                                Provider::Local(local) => {
                                    let report = local.report();
                                    let ready = local.readiness(&name, &record).await;
                                    if ready != "healthy" {
                                        answer["problem"] = serde_json::json!(report.problem);
                                    }
                                    answer["warnings"] = serde_json::json!(report.warnings);
                                    serde_json::json!(ready)
                                }
                                Provider::Remote(remote) => {
                                    serde_json::json!(remote.state(&name, &record).await)
                                }
                            };
                        }
                    }
                    axum::Json(answer)
                }
            }),
        )
        // Open on purpose: the device-code parameters a CLI needs *before* it can authenticate.
        // Nothing secret — a public client id and an issuer — and the edge has
        // to exempt this path from browser login for `ragbits login` to work at all.
        .route(crate::remote::CLI_AUTH_PATH, get(admin::cli_auth))
        // The console-account routes a caller needs *before* it is authenticated:
        // becoming signed in, ceasing to be, and what the sign-in gate should render.
        .merge(
            Router::new()
                .route("/api/login", post(admin::login))
                .route("/api/setup", post(admin::setup_password))
                .route("/api/logout", post(admin::logout))
                // Unauthenticated, but not unguarded: a browser on another site may not drive
                // either one (`refuse_cross_site`). `GET /api/session` needs no such layer
                // — it changes nothing, and a cross-site read of it learns only what the sign-in
                // screen already shows.
                .route_layer(middleware::from_fn_with_state(
                    state.clone(),
                    crate::admin_auth::refuse_cross_site,
                )),
        )
        .route("/api/session", get(admin::session))
        .route("/ragbits/setup", get(admin::setup_link))
        // Redirect sign-in: the browser is sent to the issuer and comes back here.
        // Outside the gate for the same reason the password login is — they are how a caller
        // becomes authenticated. Claimed only while a redirect provider is configured: with none,
        // a project served at the root keeps its own sign-in, and its OAuth callback
        // at this very path must reach it rather than be answered here.
        .merge(if state.console_providers.is_empty() {
            Router::new()
        } else {
            Router::new()
                .route("/api/auth/login/{provider}", get(admin::console_login))
                .route("/api/auth/callback/{provider}", get(admin::console_callback))
        })
        .merge(crate::developer_sign_in::routes(&state))
        .merge(console_router)
        .merge(admin_router)
        // What an instance reads back about its own project (`crate::project_config`): a
        // project-scoped bearer check of its own, never the operator console's.
        .merge(crate::project_config::router(state.clone()))
        // The placement handoff a project's host calls (`crate::scheduler::api`):
        // the same project credential as the two above.
        .merge(crate::scheduler::api::router(state.clone()))
        // Everything else, `/` included, is the project's: the launcher serves its one project at
        // its own root.
        .fallback(proxy::proxy_to_agent)
        .layer(middleware::from_fn_with_state(deployment_id, crate::deployment::guard))
        .layer(middleware::from_fn_with_state(state.clone(), admin::to_loopback_origin))
        .with_state(state.clone());

    info!(
        "{} serving on http://{bind}:{server_port} (execution provider: {})",
        brand::BRAND_DISPLAY,
        state.provider.name()
    );

    // Start the drain clock only after a shutdown request. A streaming
    // response or incomplete request body can otherwise prevent teardown forever.
    let (closing, draining) = tokio::sync::oneshot::channel();
    let serving = async move {
        axum::serve(listener, router.into_make_service_with_connect_info::<std::net::SocketAddr>())
            .with_graceful_shutdown(async move {
                shutdown.await;
                let _ = closing.send(());
            })
            .await
    };
    tokio::pin!(serving);
    let served = tokio::select! {
        result = &mut serving => result,
        Ok(()) = draining => {
            match tokio::time::timeout(std::time::Duration::from_secs(5), serving).await {
                Ok(result) => result,
                Err(_) => {
                    warn!("HTTP drain timed out, stopping remaining project processes");
                    Ok(())
                }
            }
        }
    };
    // After the listener winds down, tear every agent's process group down (cancellation rule:
    // launcher exit never leaks agent processes) — on *every* exit path, not just the clean one.
    // `serve` returning an error is still a launcher exit, and propagating it with `?` before this
    // line would leak exactly what the graceful-shutdown path above exists to prevent.
    if let Err(err) = provider.stop_all().await {
        owner.shutdown_failed()?;
        return Err(err);
    }
    served?;
    Ok(())
}

/// Echo a project's log into this terminal from where it ends now, one follower per instance.
///
/// The local provider writes a project's output to `state/agents/<instance>.log` and nowhere else,
/// which a daemon needs and a developer at a foreground `up` does not: without this, the app's
/// tracebacks are in a file they have to know to tail.
fn mirror_project_log(name: &str, record: &ProjectRecord) -> Result<()> {
    let instances = crate::routing::instances(name, record);
    let prefixed = instances.len() > 1;
    for instance in instances {
        let path = crate::config::agent_log_path(&instance.id)?;
        let end = std::fs::metadata(&path).map_or(0, |meta| meta.len());
        let prefix = if prefixed { format!("[{}] ", instance.id) } else { String::new() };
        tokio::spawn(follow_log(path, end, prefix));
    }
    Ok(())
}

/// Print every complete line appended to `path` after `position`. Polled, like `ragbits logs -f`,
/// and reopened each time, so a log created or truncated by a restart is followed too.
async fn follow_log(path: PathBuf, mut position: u64, prefix: String) {
    use std::io::Write;
    use tokio::io::{AsyncReadExt, AsyncSeekExt};

    let mut pending = Vec::new();
    loop {
        tokio::time::sleep(std::time::Duration::from_millis(200)).await;
        let Ok(mut file) = tokio::fs::File::open(&path).await else { continue };
        let Ok(len) = file.metadata().await.map(|meta| meta.len()) else { continue };
        if len < position {
            position = 0;
        }
        if len == position || file.seek(std::io::SeekFrom::Start(position)).await.is_err() {
            continue;
        }
        if file.take(len - position).read_to_end(&mut pending).await.is_err() {
            continue;
        }
        position = len;
        let Some(last) = pending.iter().rposition(|byte| *byte == b'\n') else { continue };
        let lines: Vec<u8> = pending.drain(..=last).collect();
        let mut out = std::io::stdout().lock();
        for line in String::from_utf8_lossy(&lines).lines() {
            let _ = writeln!(out, "{prefix}{line}");
        }
        let _ = out.flush();
    }
}

/// How a summary offers the one-time link that creates the application owner.
pub enum OwnerLink<'a> {
    Shown(&'a str),
    /// Only where to find it: whoever holds the link can claim the deployment.
    InLog(&'a std::path::Path),
}

/// The addresses a start ends with, in the foreground and under `up --daemon` alike. `chat` is the
/// project's URL at the launcher's root, trailing slash included.
pub fn addresses(
    chat: &str,
    log: Option<&std::path::Path>,
    owner: Option<OwnerLink<'_>>,
) -> String {
    let console = format!("{}{}", chat.trim_end_matches('/'), brand::CONSOLE_PATH);
    let mut lines = vec![format!("  chat      {chat}"), format!("  console   {console}")];
    if let Some(log) = log {
        lines.push(format!("  log       {}", log.display()));
    }
    match owner {
        Some(OwnerLink::Shown(link)) => {
            lines.push(format!("  owner     {link}"));
            lines.push(
                "            Create the application owner with this link. It works once, for 30 minutes."
                    .into(),
            );
        }
        Some(OwnerLink::InLog(log)) => lines.push(format!(
            "  owner     Create the application owner with the one-time link in {}",
            log.display()
        )),
        None => {}
    }
    lines.join("\n")
}

/// What a developer opens next: the chat, the console, and the log the terminal is echoing. Then
/// whatever the start has to tell them, which the log lines above have scrolled past.
fn print_addresses(config: &Config, report: &StartReport, owner_link: Option<&str>) -> Result<()> {
    println!();
    if let Some(name) = config.project_name() {
        let chat =
            crate::config::chat_url_at(config.server.port, config.server.public_url.as_deref());
        let log = match config.provider {
            ProviderConfig::Local => Some(crate::config::agent_log_path(name)?),
            ProviderConfig::Remote(_) => None,
        };
        let owner = owner_link.map(OwnerLink::Shown);
        println!("{}", addresses(&chat, log.as_deref(), owner));
        for warning in &report.warnings {
            println!("\n  warning: {}", warning.replace('\n', "\n  "));
        }
        if let Some(problem) = &report.problem {
            println!("\n  {name} is not running: {}", problem.replace('\n', "\n  "));
        }
    }
    println!();
    Ok(())
}

/// Keep the routing view current without any request paying for it.
///
/// Registry changes refresh the affected project directly (`crate::admin`); this loop covers the
/// rest — an instance a provider changed on its own, or a mutation path that forgets to refresh.
async fn refresh_instances(state: AppState) {
    loop {
        tokio::time::sleep(REFRESH_INTERVAL).await;
        let config = state.config.read().await.clone();
        state.instances.refresh_all(&state.provider, &config).await;
    }
}

/// Drain runtimes that should no longer run: dedicated scopes idle past their timeout, and scopes
/// of a revision that has left the registry. Never a scope with an admitted turn in it.
///
/// The first pass reconciles instead of sweeping: a launcher that has just restarted has to learn
/// which scopes the provider is running, and at which generation, before it decides that any of
/// them is idle — its own active-turn accounting is empty at that moment, which would otherwise
/// read as "everything is idle".
async fn sweep_runtimes(state: AppState) {
    let project = state.config.read().await.project_name().map(str::to_owned);
    if let Some(project) = project {
        let report = state.scheduler.reconcile(&project).await;
        if !report.is_quiet() {
            info!(project = %project, ?report, "reconciled runtimes");
        }
    }
    loop {
        tokio::time::sleep(crate::scheduler::SWEEP_INTERVAL).await;
        let policies = crate::scheduler::policies(&state).await;
        let report = state.scheduler.sweep(&policies).await;
        if !report.is_quiet() {
            info!(?report, "swept runtimes");
        }
    }
}

/// Sweep expired console sessions on the project side's cadence: hourly, first pass at boot.
async fn sweep_console_sessions(state: AppState) {
    loop {
        let registry = state.registry.clone();
        let swept = tokio::task::spawn_blocking(move || {
            crate::admin_accounts::sweep_expired_sessions(&registry)
        })
        .await
        .unwrap_or_else(|err| Err(anyhow::anyhow!("sweep task failed: {err}")));
        match swept {
            Ok(0) => {}
            Ok(swept) => info!(swept, "expired console sessions removed"),
            Err(err) => warn!("cannot sweep console sessions: {err:#}"),
        }
        tokio::time::sleep(std::time::Duration::from_secs(3600)).await;
    }
}

/// The production admin routes, shared with authorization integration tests.
pub(crate) fn admin_routes(state: &AppState) -> Router<AppState> {
    // The permission each route needs is declared where the route is registered. Every
    // route carries one: under the retired role tiers an unlayered route meant "any authenticated
    // principal", which with configurable roles would mean "reachable by a role that ticks
    // nothing". On a path whose methods need different permissions, the layer rides the handler,
    // not the route.
    //
    // A permission that can be narrowed to projects is checked against the project in the path
    // where the route has one, and asked as "anywhere" where it does not — see
    // `admin_auth::require_permission`.
    use crate::admin_permissions as perm;
    let need = |permission: &'static str| {
        middleware::from_fn_with_state(permission, crate::admin_auth::require_permission)
    };
    let any = |permissions: &'static [&'static str]| {
        middleware::from_fn_with_state(permissions, crate::admin_auth::require_any_permission)
    };
    use crate::admin_access as access;
    use axum::handler::Handler;
    Router::new()
        // One person across the launcher and the project: each answer shows, and each
        // write touches, only the planes its caller holds.
        .route(
            "/api/agents/{name}/access/accounts",
            get(access::list_accounts.layer(any(access::ACCESS_READ)))
                .patch(access::edit_account.layer(any(access::ACCESS_MANAGE)))
                .delete(access::remove_account.layer(any(access::ACCESS_MANAGE))),
        )
        .route(
            "/api/agents/{name}/access/bulk",
            post(access::bulk_accounts).layer(any(access::ACCESS_MANAGE)),
        )
        .route(
            "/api/agents/{name}/access/effective",
            get(access::effective).layer(any(access::ACCESS_READ)),
        )
        // Read-only project status; project configuration is changed in the file.
        .route("/api/agents", get(admin::list_agents.layer(need(perm::PROJECTS_READ))))
        .route("/api/overview", get(admin::overview).layer(need(perm::PROJECTS_READ)))
        // The provider's own capabilities and registration schema — no project named, and what the
        // console needs before it can offer registration at all.
        .route("/api/provider", get(admin::provider).layer(need(perm::PROJECTS_READ)))
        .route("/api/registry", get(admin::registry).layer(need(perm::PROJECTS_READ)))
        .route("/api/plugins", get(admin::plugins).layer(need(perm::PROJECTS_READ)))
        .route("/api/agents/{name}", get(admin::agent_details.layer(need(perm::PROJECTS_READ))))
        .route(
            "/api/agents/{name}/start",
            post(admin::start_agent).layer(need(perm::PROJECTS_OPERATE)),
        )
        .route(
            "/api/agents/{name}/stop",
            post(admin::stop_agent).layer(need(perm::PROJECTS_OPERATE)),
        )
        .route("/api/agents/{name}/logs", get(admin::agent_logs).layer(need(perm::LOGS_READ)))
        .route(
            "/api/agents/{name}/users",
            get(admin::agent_users.layer(need(perm::PROJECT_USERS_READ)))
                .post(admin::create_agent_user.layer(need(perm::PROJECT_USERS_MANAGE))),
        )
        .route(
            "/api/agents/{name}/workflows",
            axum::routing::get(admin::workflow_list.layer(need(perm::WORKFLOWS_READ))),
        )
        .route(
            "/api/agents/{name}/workflows/timeseries",
            axum::routing::get(admin::workflow_timeseries.layer(need(perm::WORKFLOWS_READ))),
        )
        .route(
            "/api/agents/{name}/workflows/{id}/config",
            axum::routing::get(admin::workflow_config.layer(need(perm::WORKFLOWS_READ)))
                .put(admin::workflow_save.layer(need(perm::WORKFLOWS_MANAGE))),
        )
        .route(
            "/api/agents/{name}/workflows/{id}/enabled",
            axum::routing::put(admin::workflow_enable.layer(need(perm::WORKFLOWS_MANAGE))),
        )
        .route(
            "/api/agents/{name}/workflows/{id}/run",
            axum::routing::post(admin::workflow_run.layer(need(perm::WORKFLOWS_RUN))),
        )
        .route(
            "/api/agents/{name}/workflows/{id}/runs",
            axum::routing::get(admin::workflow_runs.layer(need(perm::WORKFLOWS_READ))),
        )
        .route(
            "/api/agents/{name}/workflows/{id}/runs/{run}",
            axum::routing::get(admin::workflow_run_status.layer(need(perm::WORKFLOWS_READ))),
        )
        .route(
            "/api/agents/{name}/workflows/{id}/runs/{run}/cancel",
            axum::routing::post(admin::workflow_run_cancel.layer(need(perm::WORKFLOWS_RUN))),
        )
        .route(
            "/api/agents/{name}/vector-store",
            get(admin::vector_describe.layer(need(perm::VECTOR_STORE_READ))),
        )
        .route(
            "/api/agents/{name}/vector-store/indexes",
            get(admin::vector_indexes.layer(need(perm::VECTOR_STORE_READ)))
                .post(admin::vector_create.layer(need(perm::VECTOR_STORE_MANAGE))),
        )
        .route(
            "/api/agents/{name}/vector-store/indexes/{id}",
            axum::routing::delete(admin::vector_delete.layer(need(perm::VECTOR_STORE_MANAGE))),
        )
        .route(
            "/api/agents/{name}/vector-store/indexes/{id}/records",
            get(admin::vector_browse.layer(need(perm::VECTOR_STORE_READ)))
                .put(admin::vector_upsert.layer(need(perm::VECTOR_STORE_MANAGE))),
        )
        .route(
            "/api/agents/{name}/vector-store/indexes/{id}/records/{record}",
            axum::routing::delete(
                admin::vector_delete_record.layer(need(perm::VECTOR_STORE_MANAGE)),
            ),
        )
        .route(
            "/api/agents/{name}/vector-store/indexes/{id}/search",
            post(admin::vector_search.layer(need(perm::VECTOR_STORE_READ))),
        )
        // Production content requires the conversation gate, including deployments withholding it.
        .route(
            "/api/agents/{name}/evaluations",
            get(admin::evaluations_describe.layer(need(perm::EVALUATIONS_READ)))
                .layer::<_, std::convert::Infallible>(need(perm::CONVERSATIONS_READ))
                .layer(axum::extract::DefaultBodyLimit::max(64 * 1024)),
        )
        .route(
            "/api/agents/{name}/evaluations/definitions",
            get(admin::evaluation_definitions.layer(need(perm::EVALUATIONS_READ)))
                .post(admin::evaluation_create.layer(need(perm::EVALUATIONS_MANAGE)))
                .layer::<_, std::convert::Infallible>(need(perm::CONVERSATIONS_READ))
                .layer(axum::extract::DefaultBodyLimit::max(64 * 1024)),
        )
        .route(
            "/api/agents/{name}/evaluations/definitions/{id}",
            axum::routing::put(admin::evaluation_update.layer(need(perm::EVALUATIONS_MANAGE)))
                .layer::<_, std::convert::Infallible>(need(perm::CONVERSATIONS_READ))
                .layer(axum::extract::DefaultBodyLimit::max(64 * 1024)),
        )
        .route(
            "/api/agents/{name}/evaluations/runs",
            get(admin::evaluation_runs.layer(need(perm::EVALUATIONS_READ)))
                .post(admin::evaluation_start.layer(need(perm::EVALUATIONS_RUN)))
                .layer::<_, std::convert::Infallible>(need(perm::CONVERSATIONS_READ))
                .layer(axum::extract::DefaultBodyLimit::max(64 * 1024)),
        )
        .route(
            "/api/agents/{name}/evaluations/runs/{id}",
            get(admin::evaluation_status.layer(need(perm::EVALUATIONS_READ)))
                .layer::<_, std::convert::Infallible>(need(perm::CONVERSATIONS_READ))
                .layer(axum::extract::DefaultBodyLimit::max(64 * 1024)),
        )
        .route(
            "/api/agents/{name}/evaluations/runs/{id}/cancel",
            post(admin::evaluation_cancel.layer(need(perm::EVALUATIONS_RUN)))
                .layer::<_, std::convert::Infallible>(need(perm::CONVERSATIONS_READ))
                .layer(axum::extract::DefaultBodyLimit::max(64 * 1024)),
        )
        // A project's A/B experiments (`ragbits.experiments.v1`): reads under `experiments.read`, every
        // mutation under `experiments.manage`. No conversation content crosses these routes.
        .route(
            "/api/agents/{name}/experiments",
            get(admin::experiments_list.layer(need(perm::EXPERIMENTS_READ)))
                .post(admin::experiment_create.layer(need(perm::EXPERIMENTS_MANAGE)))
                .layer(axum::extract::DefaultBodyLimit::max(64 * 1024)),
        )
        .route(
            "/api/agents/{name}/experiments/{id}",
            axum::routing::put(admin::experiment_update.layer(need(perm::EXPERIMENTS_MANAGE)))
                .delete(admin::experiment_delete.layer(need(perm::EXPERIMENTS_MANAGE)))
                .layer(axum::extract::DefaultBodyLimit::max(64 * 1024)),
        )
        .route(
            "/api/agents/{name}/experiments/{id}/summary",
            get(admin::experiment_summary.layer(need(perm::EXPERIMENTS_READ))),
        )
        // A project's simulations (`ragbits.simulations.v1`): five fixed relays, reads under
        // `simulations.read` and every mutation — starting and cancelling — under `simulations.run`.
        .route(
            "/api/agents/{name}/simulations",
            get(admin::simulations_describe.layer(need(perm::SIMULATIONS_READ))),
        )
        .route(
            "/api/agents/{name}/simulations/runs",
            get(admin::simulation_runs.layer(need(perm::SIMULATIONS_READ)))
                .post(admin::simulation_start.layer(need(perm::SIMULATIONS_RUN)))
                .layer(axum::extract::DefaultBodyLimit::max(admin::SIMULATION_BODY_LIMIT)),
        )
        .route(
            "/api/agents/{name}/simulations/runs/{run}",
            get(admin::simulation_run_status.layer(need(perm::SIMULATIONS_READ))),
        )
        .route(
            "/api/agents/{name}/simulations/runs/{run}/cancel",
            post(admin::simulation_run_cancel.layer(need(perm::SIMULATIONS_RUN))),
        )
        // A project's runtime feature flags: read under `features.read`, switched under
        // `features.manage`.
        .route(
            "/api/agents/{name}/features",
            get(admin::project_features.layer(need(perm::FEATURES_READ))),
        )
        .route(
            "/api/agents/{name}/features/{id}",
            axum::routing::put(admin::project_feature_switch.layer(need(perm::FEATURES_MANAGE))),
        )
        // A project's app config: read under `config.read`, an editable value set or
        // reset under `config.manage`.
        .route(
            "/api/agents/{name}/config",
            get(admin::project_config.layer(need(perm::CONFIG_READ))),
        )
        .route(
            "/api/agents/{name}/config/{field}",
            axum::routing::put(admin::project_config_set.layer(need(perm::CONFIG_MANAGE)))
                .delete(admin::project_config_reset.layer(need(perm::CONFIG_MANAGE)))
                .layer(axum::extract::DefaultBodyLimit::max(admin::CONFIG_BODY_LIMIT)),
        )
        // A project's declared tools: listed under `tools.read`, called under
        // `tools.run` with the operator stamped as the caller.
        .route("/api/agents/{name}/pets", get(admin::project_pets.layer(need(perm::PETS_READ))))
        .route(
            "/api/agents/{name}/pets/users/{user}",
            get(admin::project_pet_collection.layer(need(perm::PETS_READ))),
        )
        .route(
            "/api/agents/{name}/pets/access",
            post(admin::project_pet_access.layer(need(perm::PETS_MANAGE)))
                .layer(axum::extract::DefaultBodyLimit::max(4096)),
        )
        .route("/api/agents/{name}/tools", get(admin::project_tools.layer(need(perm::TOOLS_READ))))
        .route(
            "/api/agents/{name}/tools/{tool}/call",
            post(admin::project_tool_call.layer(need(perm::TOOLS_RUN)))
                .layer(axum::extract::DefaultBodyLimit::max(admin::TOOL_CALL_BODY_LIMIT)),
        )
        // A project's registered sub-agents, relayed as its tools are: listed under
        // `subagents.read`, run under `subagents.run` with the operator stamped as the caller.
        .route(
            "/api/agents/{name}/subagents",
            get(admin::project_subagents.layer(need(perm::SUBAGENTS_READ))),
        )
        .route(
            "/api/agents/{name}/subagents/{subagent}/run",
            post(admin::project_subagent_run.layer(need(perm::SUBAGENTS_RUN)))
                .layer(axum::extract::DefaultBodyLimit::max(admin::SUBAGENT_RUN_BODY_LIMIT)),
        )
        // The same run, streamed as it happens.
        .route(
            "/api/agents/{name}/subagents/{subagent}/stream",
            post(admin::project_subagent_stream.layer(need(perm::SUBAGENTS_RUN)))
                .layer(axum::extract::DefaultBodyLimit::max(admin::SUBAGENT_RUN_BODY_LIMIT)),
        )
        // The channels a project added, as each describes itself.
        .route(
            "/api/agents/{name}/channels",
            get(admin::project_channels.layer(need(perm::CHANNELS_READ))),
        )
        // An operator's change to which shared locations a channel answers in.
        .route(
            "/api/agents/{name}/channels/{channel}/actions",
            post(admin::project_channel_action.layer(need(perm::CHANNELS_MANAGE)))
                .layer(axum::extract::DefaultBodyLimit::max(admin::TOOL_CALL_BODY_LIMIT)),
        )
        // A shared location's conversation index and memory: each its own gate, and each also
        // needs `channels.read` (checked in the handler); a transcript stays behind the viewer's.
        .route(
            "/api/agents/{name}/channels/{channel}/locations/{location}/conversations",
            get(admin::project_location_conversations.layer(need(perm::CONVERSATIONS_READ))),
        )
        .route(
            "/api/agents/{name}/channels/{channel}/locations/{location}/memory",
            get(admin::project_location_memory.layer(need(perm::CHANNELS_MEMORY_READ))),
        )
        .route(
            "/api/agents/{name}/channels/{channel}/locations/{location}/memory/forget",
            post(admin::project_forget_location_memory.layer(need(perm::CHANNELS_MEMORY_MANAGE)))
                .layer(axum::extract::DefaultBodyLimit::max(admin::TOOL_CALL_BODY_LIMIT)),
        )
        // A project's scopes, relayed to `rb2-permissions`: the catalog is read-only
        // here, the mappings and assignments are edited under the manage permission.
        .route(
            "/api/agents/{name}/permissions/tenants",
            axum::routing::get(
                admin::project_permission_tenants.layer(need(perm::PROJECT_SCOPES_READ)),
            ),
        )
        .route(
            "/api/agents/{name}/permissions/scopes",
            axum::routing::get(admin::project_scopes.layer(need(perm::PROJECT_SCOPES_READ))),
        )
        .route(
            "/api/agents/{name}/permissions/roles",
            axum::routing::get(admin::project_role_mappings.layer(need(perm::PROJECT_SCOPES_READ)))
                .put(admin::project_set_role_mapping.layer(need(perm::PROJECT_SCOPES_MANAGE)))
                .delete(admin::project_clear_role_mapping.layer(need(perm::PROJECT_SCOPES_MANAGE))),
        )
        .route(
            "/api/agents/{name}/permissions/users",
            axum::routing::get(
                admin::project_user_assignments.layer(need(perm::PROJECT_SCOPES_READ)),
            )
            .put(admin::project_set_user_assignment.layer(need(perm::PROJECT_SCOPES_MANAGE))),
        )
        // The console reads a project's analytics through here, not through the public proxy path:
        // see `admin::agent_analytics_facts`. The fact rows are conversation-grained but carry ids,
        // measures and labels and never what was said, so they are analytics.
        .route(
            "/api/agents/{name}/analytics/facts",
            get(admin::agent_analytics_facts).layer(need(perm::ANALYTICS_READ)),
        )
        // Application datasets (`ragbits_analytics.dataset_router`): discovery reads schemas and a
        // dataset's rows are the application's own measures, so both are analytics reads.
        .route(
            "/api/agents/{name}/analytics/datasets",
            get(admin::agent_analytics_datasets).layer(need(perm::ANALYTICS_READ)),
        )
        .route(
            "/api/agents/{name}/analytics/datasets/{dataset}/query",
            post(admin::agent_analytics_dataset_query).layer(need(perm::ANALYTICS_READ)),
        )
        // The raw history tables — `messages`, `agui_events`, `memory_journal` — are content.
        .route(
            "/api/agents/{name}/analytics/tables/{table}",
            get(admin::agent_analytics_table).layer(need(perm::CONVERSATIONS_READ)),
        )
        .route(
            "/api/agents/{name}/analytics/query",
            post(admin::agent_analytics_query).layer(need(perm::ANALYTICS_QUERY)),
        )
        .route(
            "/api/agents/{name}/analytics/pulse",
            get(admin::agent_analytics_pulse).layer(need(perm::ANALYTICS_READ)),
        )
        // Read and write differ by permission on one path, so each method carries its own layer.
        .route(
            "/api/agents/{name}/annotations",
            get(admin::agent_annotations.layer(need(perm::ANNOTATIONS_READ)))
                .put(admin::save_agent_annotations.layer(need(perm::ANNOTATIONS_MANAGE))),
        )
        // Both relay into the project. `preview` is `manage` rather than `read` because it spends
        // the project's model budget; `status` only reports what is already running.
        .route(
            "/api/agents/{name}/annotations/preview",
            post(admin::preview_agent_annotation).layer(need(perm::ANNOTATIONS_MANAGE)),
        )
        .route(
            "/api/agents/{name}/annotations/status",
            get(admin::agent_annotations_status).layer(need(perm::ANNOTATIONS_READ)),
        )
        .route(
            "/api/agents/{name}/users/{user_id}",
            axum::routing::delete(admin::delete_agent_user).layer(need(perm::PROJECT_USERS_MANAGE)),
        )
        .route(
            "/api/agents/{name}/users/{user_id}/identity-links",
            get(crate::identity_links::project_list).layer(need(perm::PROJECT_USERS_READ)),
        )
        .route(
            "/api/agents/{name}/users/{user_id}/identity-links/{operation}",
            post(crate::identity_links::project_write).layer(need(perm::PROJECT_USERS_MANAGE)),
        )
        .route(
            "/api/agents/{name}/users/{user_id}/password",
            axum::routing::put(admin::set_agent_user_password)
                .layer(need(perm::PROJECT_USERS_MANAGE)),
        )
        // The transcript behind an id the analytics page shows, read from the launcher's own copy
        // so it opens while the project is stopped: see `admin::agent_conversation`.
        .route(
            "/api/agents/{name}/conversation",
            get(admin::agent_conversation).layer(need(perm::CONVERSATIONS_READ)),
        )
        // The index behind the console's conversation list, and whether the operator may read the
        // project's conversations — a console answer, so not a `/api/agents` route.
        .route(
            "/api/agents/{name}/conversations",
            get(admin::agent_conversations).layer(need(perm::CONVERSATIONS_READ)),
        )
        .route(
            "/api/console/projects",
            get(admin::console_projects).layer(need(perm::CONVERSATIONS_READ)),
        )
        // Reports are filtered by the project's host and paged here, beside the triage record:
        // see `admin::console_reports`. What a user filed for the team
        // is its own permission, apart from their conversations.
        .route("/api/console/reports", get(admin::console_reports).layer(need(perm::REPORTS_READ)))
        // Where a report stands with the team — the launcher's own record beside the project's copy.
        // The report is named in the body rather than the path, for
        // the reason `admin::set_report_triage` gives, so the gate here asks only whether the
        // principal may triage anywhere and the handler asks about the project they named.
        .route(
            "/ragbits/api/console/reports/triage",
            axum::routing::put(admin::set_report_triage).layer(need(perm::REPORTS_TRIAGE)),
        )
        // The asset base a conversation payload hands the timeline: `<base>/blobs/{digest}`.
        .route(
            "/api/agents/{name}/assets/{tenant}/{conversation}/blobs/{reference}",
            get(admin::agent_conversation_blob).layer(need(perm::CONVERSATIONS_READ)),
        )
        // `/me` carries no permission: it is how a principal learns what it holds, and gating it
        // on anything would leave a role that ticks nothing unable even to render the console's
        // "you may not do that" state.
        .route("/api/me", get(admin::me))
        // Changing your own password needs no permission either, and is exempt from the
        // must-change hold — it is the route that satisfies it.
        .route("/api/password", post(admin::change_own_password))
        .route("/api/auth/password", post(admin::change_own_password))
        // The catalogue this binary enforces, and the roles built out of it. Both readable by any
        // authenticated principal, deliberately: they are the console's *vocabulary*, not anyone's
        // access — no permission here names a person, and `in_use` is a count. Gating them on
        // `console.users.read` looked tidier and was wrong twice over: a role holding only
        // `console.roles.manage` could open the Roles page and then fail to load either list, and
        // the Users page needs the role rows to show anybody the name of the role they hold.
        .route("/api/permissions", get(admin::list_permissions))
        .route(
            "/api/roles",
            get(admin::list_roles).post(admin::create_role.layer(need(perm::CONSOLE_ROLES_MANAGE))),
        )
        .route(
            "/api/roles/{id}",
            axum::routing::patch(admin::update_role)
                .delete(admin::delete_role)
                .layer(need(perm::CONSOLE_ROLES_MANAGE)),
        )
        // Console users. Reading who holds what is its own permission, so a role can be built
        // that audits the console without being able to change it.
        .route(
            "/api/users",
            get(admin::list_admins.layer(need(perm::CONSOLE_USERS_READ)))
                .post(admin::create_admin.layer(need(perm::CONSOLE_USERS_MANAGE)))
                .patch(admin::update_admin.layer(need(perm::CONSOLE_USERS_MANAGE)))
                .delete(admin::delete_admin.layer(need(perm::CONSOLE_USERS_MANAGE))),
        )
        .route(
            "/api/users/{subject}/identities",
            get(crate::identity_links::list).layer(need(perm::CONSOLE_USERS_READ)).merge(
                post(crate::identity_links::link)
                    .delete(crate::identity_links::unlink)
                    .layer(need(perm::CONSOLE_USERS_MANAGE)),
            ),
        )
        .route(
            "/api/users/password",
            axum::routing::put(admin::set_admin_password).layer(need(perm::CONSOLE_USERS_MANAGE)),
        )
        // The per-person exceptions: replaced wholesale, never patched entry by entry.
        .route(
            "/api/users/overrides",
            axum::routing::put(admin::set_admin_overrides).layer(need(perm::CONSOLE_USERS_MANAGE)),
        )
        .route(
            "/api/analytics/layouts",
            get(admin::analytics_layouts).layer(need(perm::ANALYTICS_READ)),
        )
        .route(
            "/api/analytics/layouts/{scope}",
            axum::routing::put(admin::save_analytics_layout)
                .delete(admin::delete_analytics_layout)
                .layer(need(perm::ANALYTICS_LAYOUTS_WRITE)),
        )
        // No role layer: reachable by any authenticated principal, but every handler gates on
        // `LoopbackPeer` — break-glass needs host access, not a role.
        .route(
            "/api/revocations",
            get(admin::revocations).post(admin::revoke).delete(admin::restore),
        )
        // Inside `require_admin` and outside every route's own gate: a deployment that withholds
        // conversation content denies reading it to whoever `require_admin` admitted.
        .route_layer(middleware::from_fn_with_state(
            state.clone(),
            crate::admin_auth::withhold_from_principal,
        ))
        .route_layer(middleware::from_fn_with_state(
            state.clone(),
            crate::admin_auth::require_admin,
        ))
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

        let err = up(config, false).await.expect_err("binding an occupied port must fail");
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
