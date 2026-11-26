//! The launcher's own surface: authenticated `/api/*` JSON for the CLI and React console.
//! Every route here is guarded by `admin_auth`, from anywhere — a connection is never a credential
//! (ADR 0067), so a loopback peer is refused like any other unauthenticated caller. The one
//! exception is break-glass revocation, which admits a bare loopback caller and grants nothing
//! else (ADR 0036).

use axum::extract::{Extension, Path, Query, RawQuery, State};
use axum::http::{Method, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::Json;
use serde::Deserialize;

use crate::admin_accounts::{self, WriteOutcome};
use crate::admin_auth::AdminPrincipal;
use crate::admin_permissions;
use crate::admin_roles::{self, RoleOutcome};
use crate::brand;
use crate::config::agent_log_path;
use crate::identity::Scope;
use crate::server::AppState;

pub async fn me(
    Extension(principal): Extension<crate::admin_auth::AdminPrincipal>,
) -> Json<serde_json::Value> {
    Json(serde_json::json!(principal))
}

// --- admin revocation (`crate::revocation`) ---------------------------------------------------

/// Refuse anyone but a caller on the launcher's own host.
///
/// These three routes are the break-glass control for a stolen `credentials.toml`, so they are
/// deliberately narrower than the admin gate in front of them: a remote administrator is exactly
/// who might be holding the stolen credential, and letting them reach this would let them
/// un-revoke themselves the moment they were cut off — or lock out every real operator instead.
///
/// Gated on [`LoopbackPeer`], which `require_admin` stamps from the peer address. **Not** on the
/// subject being `local-admin`: that is a display name taken from `user_header`, and every host
/// inside `trusted_proxies` can assert it, so a control enforced by comparing it would be
/// enforced against text the attacker chose.
fn local_only(loopback: Option<&crate::admin_auth::LoopbackPeer>) -> Option<Response> {
    loopback.is_none().then(|| {
        (
            StatusCode::FORBIDDEN,
            "revocation is available only on the launcher's own host — open a shell there \
             (`kubectl exec` for a cluster) and run it from the CLI\n",
        )
            .into_response()
    })
}

#[derive(Deserialize)]
pub struct SubjectBody {
    subject: String,
}

/// `GET /api/revocations` — who is locked out.
pub async fn revocations(
    State(state): State<AppState>,
    loopback: Option<Extension<crate::admin_auth::LoopbackPeer>>,
) -> Response {
    if let Some(refused) = local_only(loopback.as_deref()) {
        return refused;
    }
    match crate::revocation::denied(&state.registry) {
        Ok(subjects) => Json(serde_json::json!({"revoked": subjects})).into_response(),
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response(),
    }
}

/// `POST /api/revocations` — lock a subject out now.
pub async fn revoke(
    State(state): State<AppState>,
    loopback: Option<Extension<crate::admin_auth::LoopbackPeer>>,
    Json(body): Json<SubjectBody>,
) -> Response {
    if let Some(refused) = local_only(loopback.as_deref()) {
        return refused;
    }
    // Validation and storage answer differently on purpose: "your subject was empty" is the
    // caller's problem, "this launcher's list is corrupt and the write did not happen" is not,
    // and an operator mid-incident needs to know which they are looking at.
    if let Err(err) = crate::revocation::valid_subject(&body.subject) {
        return (StatusCode::BAD_REQUEST, format!("{err:#}\n")).into_response();
    }
    match crate::revocation::revoke(&state.registry, &body.subject) {
        Ok(changed) => {
            Json(serde_json::json!({"subject": body.subject.trim(), "changed": changed}))
                .into_response()
        }
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response(),
    }
}

/// `DELETE /api/revocations` — let them back in. The subject rides the body, not the path:
/// an OIDC `sub` is opaque and often URL-shaped (`https://sts.example/tenant/`), and a slash in a
/// path segment would miss this route entirely and land in the agent proxy.
pub async fn restore(
    State(state): State<AppState>,
    loopback: Option<Extension<crate::admin_auth::LoopbackPeer>>,
    Json(body): Json<SubjectBody>,
) -> Response {
    if let Some(refused) = local_only(loopback.as_deref()) {
        return refused;
    }
    match crate::revocation::restore(&state.registry, &body.subject) {
        Ok(changed) => {
            Json(serde_json::json!({"subject": body.subject.trim(), "changed": changed}))
                .into_response()
        }
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response(),
    }
}

/// `GET /ragbits/cli-auth`: the `server.admin_auth.cli` block, for `ragbits login`. 404 when the
/// deployment has not configured one, so the CLI can say what is missing instead of guessing.
pub async fn cli_auth(State(state): State<AppState>) -> Response {
    match state.admin_auth.as_ref().and_then(|auth| auth.cli.as_ref()) {
        Some(cli) => Json(cli).into_response(),
        None => {
            (StatusCode::NOT_FOUND, "this launcher has no CLI login configured\n").into_response()
        }
    }
}

/// `GET /api/registry`: the project map exactly as the launcher holds it.
///
/// The CLI's read path. While a launcher runs it is the *only* read path, because the registry admits
/// one process at a time (ADR 0014) — so `ragbits status` and the home menu ask here instead of
/// opening the file. Deliberately raw records, unlike `list_agents`, which enriches them with health
/// and activity for the console — with one exception: `env` is stripped, because it legitimately
/// holds credentials and this route answers every console role, a viewer included. (The reason it
/// was first written was that loopback admitted anyone without a token; ADR 0067 withdrew that,
/// and the strip outlived it.) No caller of this route reads env values; `known()` deserializes
/// records with `#[serde(default)]` on the field.
/// The project, when `principal` holds `projects.read`.
fn readable_project(
    principal: &crate::admin_auth::AdminPrincipal,
    project: Option<crate::config::Project>,
) -> Option<crate::config::Project> {
    project.filter(|_| principal.permissions.allows(crate::admin_permissions::PROJECTS_READ))
}

pub async fn registry(
    State(state): State<AppState>,
    Extension(principal): Extension<crate::admin_auth::AdminPrincipal>,
) -> Json<serde_json::Value> {
    let project = readable_project(&principal, state.config.read().await.project.clone());
    Json(registry_view(project.as_ref()))
}

/// The registry as the API serves it: `{name: record}`, the record verbatim minus `env`. Cleared
/// rather than mapped to a second shape so the CLI keeps deserializing plain [`ProjectRecord`]s; an
/// empty map is skipped by serde, so the key disappears from the JSON entirely.
fn registry_view(project: Option<&crate::config::Project>) -> serde_json::Value {
    let mut view = serde_json::Map::new();
    if let Some(project) = project {
        let mut record = project.record.clone();
        record.env.clear();
        view.insert(project.name.clone(), serde_json::json!(record));
    }
    serde_json::Value::Object(view)
}

/// What the active execution provider is and what it accepts: `get_info`, `get_capabilities` and
/// `get_registration_schema` of `contract/execution-provider/v1.md`, in one response because a
/// registration form needs all three to render itself for this deployment. `registry` is the
/// provider's own, relayed verbatim from `get_info` when it reports one: where a project's image
/// is pushed for the provider to pull (ADR 0028).
pub async fn provider(State(state): State<AppState>) -> Json<serde_json::Value> {
    let info = state.provider.info();
    let mut view = serde_json::json!({
        "info": info,
        "capabilities": state.provider.capabilities(),
        "registration_schema": state.provider.registration_schema(),
    });
    if let Some(registry) = info.registry {
        view["registry"] = serde_json::Value::String(registry);
    }
    Json(view)
}

/// Everything the home page shows besides the agent list: overall stats and the (read-only)
/// launcher settings. Settings are edited in config.toml / via the CLI, so the page only points
/// at them.
pub async fn overview(
    State(state): State<AppState>,
    Extension(principal): Extension<crate::admin_auth::AdminPrincipal>,
) -> Json<serde_json::Value> {
    // Clone the registry out of the lock before the health probes — each probe can take up to
    // its 2s timeout, and a submission must not wait behind that.
    let project = readable_project(&principal, state.config.read().await.project.clone());
    let mut running = 0usize;
    if let Some(project) = &project {
        if state.provider.state(&project.name, &project.record).await
            == crate::provider::ProjectState::Healthy
        {
            running += 1;
        }
    }
    let home = crate::config::home_dir().map(|p| p.display().to_string()).unwrap_or_default();
    let config_path =
        crate::config::config_path().map(|p| p.display().to_string()).unwrap_or_default();
    Json(serde_json::json!({
        "stats": {
            "agents": usize::from(project.is_some()),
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
        // The project this launcher fronts at `/` — its one configured project (ADR 0130), which
        // the console presents itself as the console of (ADR 0108).
        "root_project": state.config.read().await.project_name(),
    }))
}

/// Who owns a project, for the console: the Unix owner of its project root. The launcher is a
/// local supervisor, so filesystem ownership is the one ownership fact that actually exists —
/// there is no owner column to invent. `None` when the path is gone or the uid has no name.
pub fn project_owner(path: &std::path::Path) -> Option<String> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        let uid = std::fs::metadata(path).ok()?.uid();
        let mut buf = vec![0u8; 512];
        let mut pwd: libc::passwd = unsafe { std::mem::zeroed() };
        let mut found: *mut libc::passwd = std::ptr::null_mut();
        loop {
            let rc = unsafe {
                libc::getpwuid_r(uid, &mut pwd, buf.as_mut_ptr().cast(), buf.len(), &mut found)
            };
            if rc == libc::ERANGE {
                buf.resize(buf.len() * 2, 0);
                continue;
            }
            if rc != 0 || found.is_null() {
                return None;
            }
            let name = unsafe { std::ffi::CStr::from_ptr(pwd.pw_name) };
            return name.to_str().ok().map(str::to_owned);
        }
    }
    #[cfg(not(unix))]
    {
        let _ = path;
        None
    }
}

pub async fn list_agents(
    State(state): State<AppState>,
    Extension(principal): Extension<crate::admin_auth::AdminPrincipal>,
) -> Json<serde_json::Value> {
    let config = state.config.read().await;
    let project = readable_project(&principal, config.project.clone());
    let public_url = config.server.public_url.clone();
    drop(config);
    let mut agents = Vec::new();
    if let Some(crate::config::Project { name, record }) = &project {
        let agent_state = state.provider.state(name, record).await;
        agents.push(serde_json::json!({
            "name": name,
            "ragbits_version": project_ragbits_version(&state, name, record, agent_state).await,
            // Which provider runs it, so the console can tell a project with a local process
            // (path, port, framework) from one whose addresses belong to a provider elsewhere.
            "provider": state.provider.name(),
            "framework": record.framework,
            "port": record.port,
            "socket": record.socket,
            "path": record.path,
            "autostart": record.autostart,
            "state": agent_state,
            "owner": project_owner(&record.path),
            "chat_url": crate::config::chat_url_at(state.server_port, public_url.as_deref()),
            "chat_label": "/",
            "activity": agent_activity(name),
        }));
    }
    Json(serde_json::json!({ "agents": agents }))
}

/// The installed `ragbits` version of the project's first healthy instance, read off its `/health`
/// (`contract/agent-image/v1.md`), so the console can flag a project built on a base older than
/// this launcher's `CARGO_PKG_VERSION` — the one thing the launcher can still do about a stale
/// base now that it never builds (ADR 0028). `None` when the project is not
/// running or its image predates the field; both read as "unknown" in the console.
async fn project_ragbits_version(
    state: &AppState,
    name: &str,
    record: &crate::config::ProjectRecord,
    agent_state: crate::provider::ProjectState,
) -> Option<String> {
    if agent_state != crate::provider::ProjectState::Healthy {
        return None;
    }
    let instance = state.provider.healthy_upstream(name, record).await?;
    crate::upstream::fetch_ragbits_version(
        &state.client,
        &instance.upstream,
        state.provider.timeouts().health,
    )
    .await
}

/// The console deliberately reports only launcher-owned activity. A project may expose richer
/// usage telemetry through its own analytics extension, but the launcher must not invent it.
fn agent_activity(name: &str) -> serde_json::Value {
    let Ok(path) = agent_log_path(name) else { return serde_json::Value::Null };
    let Ok(metadata) = std::fs::metadata(&path) else { return serde_json::Value::Null };
    let updated_at = metadata.modified().ok().and_then(|time| {
        time.duration_since(std::time::UNIX_EPOCH).ok().map(|duration| duration.as_secs())
    });
    let last_line = std::fs::read_to_string(path).ok().and_then(|content| {
        content.lines().rev().find(|line| !line.trim().is_empty()).map(str::to_owned)
    });
    serde_json::json!({ "updated_at": updated_at, "last_line": last_line })
}

/// Return the installed extension announcements from all reachable projects. The launcher has no
/// package index, so "available" means available in a running project's server contract; this is
/// honest for local and air-gapped deployments and leaves Marketplace discovery to a future API.
pub async fn plugins(
    State(state): State<AppState>,
    Extension(principal): Extension<crate::admin_auth::AdminPrincipal>,
) -> Json<serde_json::Value> {
    let project = readable_project(&principal, state.config.read().await.project.clone());
    let live = match &project {
        Some(crate::config::Project { name, record })
            if state.provider.state(name, record).await
                == crate::provider::ProjectState::Healthy =>
        {
            match state.provider.healthy_upstream(name, record).await {
                Some(instance) => fetch_agent_live(&state, &instance).await.map(|c| (name, c)),
                None => None,
            }
        }
        _ => None,
    };
    Json(plugins_listing(live.as_ref().map(|(name, config)| (name.as_str(), config))))
}

/// The `/api/plugins` body from the project's live config, or from none when it did not answer.
///
/// `live` says whether the list is the project's answer at all: an empty list from a project that
/// answered is "nothing installed", one from a stopped project is "unknown", and the console hides
/// an extension's pages only on the first. `enabled` is the availability rule of ADR 0104 — present
/// in `features` and not `{"enabled": false}`, which is also how a feature flag that switched it
/// off reads (ADR 0166).
fn plugins_listing(live: Option<(&str, &serde_json::Value)>) -> serde_json::Value {
    // id -> (projects, ui_enabled, enabled)
    let mut by_id: std::collections::BTreeMap<String, (Vec<String>, bool, bool)> =
        std::collections::BTreeMap::new();
    if let Some((name, config)) = live {
        let features = config.get("features").and_then(serde_json::Value::as_object);
        let ui_plugins =
            config.get("ui").and_then(|ui| ui.get("plugins")).and_then(serde_json::Value::as_array);
        if let Some(features) = features {
            for (id, payload) in features {
                let enabled = payload.is_object()
                    && payload.get("enabled").and_then(serde_json::Value::as_bool) != Some(false);
                let entry = by_id.entry(id.clone()).or_insert_with(|| (Vec::new(), false, false));
                entry.0.push(name.to_owned());
                entry.2 = enabled;
            }
        }
        if let Some(ui_plugins) = ui_plugins {
            for id in ui_plugins.iter().filter_map(serde_json::Value::as_str) {
                let entry =
                    by_id.entry(id.to_owned()).or_insert_with(|| (Vec::new(), false, false));
                entry.1 = true;
                if !entry.0.iter().any(|project| project == name) {
                    entry.0.push(name.to_owned());
                }
            }
        }
    }
    let plugins = by_id
        .into_iter()
        .map(|(id, (projects, ui_enabled, enabled))| {
            serde_json::json!({ "id": id, "projects": projects, "ui_enabled": ui_enabled, "enabled": enabled })
        })
        .collect::<Vec<_>>();
    // The look the console wears for this project (ADR 0272): the project's own answer, passed on
    // as data. The console applies only its tokens, each value checked again there.
    let theme = live
        .and_then(|(_, config)| config.get(CONSOLE_THEME_KEY))
        .filter(|theme| theme.is_object())
        .cloned()
        .unwrap_or(serde_json::Value::Null);
    // Every theme the project added, for the console's theme menu (ADR 0274): the same data, one
    // per theme, picked by the operator in place of the project's own pick.
    let themes = live
        .and_then(|(_, config)| config.get(CONSOLE_THEMES_KEY))
        .and_then(serde_json::Value::as_array)
        .map(|themes| themes.iter().filter(|theme| theme.is_object()).cloned().collect::<Vec<_>>())
        .unwrap_or_default();
    serde_json::json!({
        "plugins": plugins,
        "live": live.is_some(),
        "source": "live-project-config",
        "theme": theme,
        "themes": themes,
    })
}

/// Where `live` keeps the project's console theme — the feature config's `theme`, renamed so it
/// cannot be mistaken for the web channel's `ui.themes`.
const CONSOLE_THEME_KEY: &str = "console_theme";

/// Where `live` keeps every theme the project offers the console's menu — the feature config's
/// `themes`, renamed for the same reason.
const CONSOLE_THEMES_KEY: &str = "console_themes";

/// One agent in full: the registry record, live state, and — when the agent answers — what it
/// announces about itself under `live` ([`fetch_agent_live`]): the installed serve extensions'
/// `features`, whatever channels it serves, plus the web channel's `/api/config` verbatim where it
/// serves one. A stopped or unreachable agent yields `live: null`.
pub async fn agent_details(State(state): State<AppState>, Path(name): Path<String>) -> Response {
    let Some(record) = state.config.read().await.record(&name).cloned() else {
        return (StatusCode::NOT_FOUND, "unknown agent\n").into_response();
    };
    let record = &record;
    let agent_state = state.provider.state(&name, record).await;
    let live = match agent_state {
        crate::provider::ProjectState::Healthy => {
            match state.provider.healthy_upstream(&name, record).await {
                Some(instance) => fetch_agent_live(&state, &instance).await,
                None => None,
            }
        }
        _ => None,
    };
    // One row per instance, probed now: a revisioned project is several processes, each with its
    // own user directory (ADR 0025), and the console's instance picker chooses among them.
    // The version is per instance too: a rollout in flight has replicas on two bases at once.
    let mut instances = Vec::new();
    for instance in state.provider.list_instances(&name, record).await {
        let healthy = state.provider.instance_healthy(&instance).await;
        let ragbits_version = if healthy {
            crate::upstream::fetch_ragbits_version(
                &state.client,
                &instance.upstream,
                state.provider.timeouts().health,
            )
            .await
        } else {
            None
        };
        instances.push(serde_json::json!({
            "id": instance.id,
            "revision": instance.revision,
            "replica": instance.replica,
            "healthy": healthy,
            "ragbits_version": ragbits_version,
        }));
    }
    Json(serde_json::json!({
        "name": name,
        "state": agent_state,
        "ragbits_version": project_ragbits_version(&state, &name, record, agent_state).await,
        "instances": instances,
        "owner": project_owner(&record.path),
        "chat_url": crate::config::chat_url_at(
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
            "revisions": record.revisions,
        },
        "live": live,
    }))
    .into_response()
}

/// Who can use this project, and what they have used — the Access tab's one request.
///
/// The launcher is the only place this join can happen: identity is the project's own record, behind
/// its launcher-only directory route, while usage is the host's fold over the project's own record
/// (ADR 0127). Neither side grows a copy of the other's fields; they meet here, on `user_id`.
///
/// Two asymmetries are reported rather than smoothed over. A directory row with no usage has
/// `usage: null` — the user signed in and has done nothing yet, or the project's record could not
/// be read; either way it is not zero. And a *usage* row with no directory row is still listed, flagged
/// `in_directory: false`: someone driving turns without an auth row — an embed token, or the
/// no-auth development principal — is exactly who an operator needs to see, and dropping them would
/// make this tab's spend disagree with the project's own.
pub async fn agent_users(
    State(state): State<AppState>,
    Path(name): Path<String>,
    Query(target): Query<InstanceQuery>,
) -> Response {
    let directory = relay_raw(
        &state,
        RelayTarget { project: &name, instance: target.instance.as_deref() },
        Method::GET,
        "/api/auth/admin/users",
        None,
        Scope::Admin,
        DIRECTORY_TIMEOUT,
    )
    .await;

    let (rows, directory_available, truncated, instance, roles, providers) = match directory {
        Ok(relayed) if relayed.status.is_success() => {
            let parsed: Vec<serde_json::Value> =
                serde_json::from_slice(&relayed.bytes).unwrap_or_default();
            (
                parsed,
                true,
                header_flag(&relayed.headers, DIRECTORY_TRUNCATED_HEADER),
                Some(relayed.instance),
                header_list(&relayed.headers, DIRECTORY_ROLES_HEADER),
                header_list(&relayed.headers, DIRECTORY_PROVIDERS_HEADER),
            )
        }
        // 404 means this project serves no directory route at all — `rb2-auth` is not installed.
        // Nothing is wrong and nothing is missing; there is simply no identity record here, and a
        // usage-only listing is still worth showing.
        Ok(relayed) if relayed.status == StatusCode::NOT_FOUND => {
            (Vec::new(), false, false, Some(relayed.instance), Vec::new(), Vec::new())
        }
        Ok(relayed) => return (relayed.status, relayed.bytes).into_response(),
        Err(response) => return *response,
    };

    let usage = user_usage(&state, &name).await;
    let users = join_directory_to_usage(rows, usage.payload.as_ref());
    Json(serde_json::json!({
        "users": users,
        "directory": {
            // False only when the project serves no directory route at all.
            "available": directory_available,
            "truncated": truncated,
            "instance": instance,
            // What the console may offer when adding or editing a user. Empty means this project
            // is on a `ragbits` that predates declared roles — the console falls back to `admin`,
            // the one role that has always existed.
            "roles": roles,
            // Empty means no sign-in provider is configured, which is also when creation is
            // refused: a pre-created grant is claimed at sign-in, so with no way to sign in there
            // is nothing to claim it.
            "providers": providers,
        },
        // What the usage column covers, so the tab states its scope instead of implying one.
        "usage": {
            "available": usage.payload.is_some(),
            // Why the column is blank when it is blank: an operator reading blanks would
            // otherwise take them for "nobody has spent anything" (T13).
            "reason": usage.reason,
            "source": usage.payload.as_ref().and_then(|u| u.get("source")).cloned(),
            "exact": usage.payload.as_ref().and_then(|u| u.get("exact")).cloned(),
            "window": usage.payload.as_ref().and_then(|u| u.get("window")).cloned(),
            "unattributed": usage.payload.as_ref().and_then(|u| u.get("unattributed")).cloned(),
        },
    }))
    .into_response()
}

/// Per-user usage from the project's host, or an explained absence.
///
/// Absence is a normal answer and must degrade the usage column rather than fail the listing: the
/// directory is what makes the tab actionable.
pub(crate) async fn user_usage(state: &AppState, name: &str) -> crate::console_source::Usage {
    crate::console_source::analytics_users(state, name).await
}

/// Join per-user usage onto the directory rows, keeping both asymmetries visible.
pub(crate) fn join_directory_to_usage(
    directory: Vec<serde_json::Value>,
    usage: Option<&serde_json::Value>,
) -> Vec<serde_json::Value> {
    let rows = usage.and_then(|payload| payload.get("users")).and_then(serde_json::Value::as_array);
    let mut by_id: std::collections::HashMap<&str, &serde_json::Value> =
        std::collections::HashMap::new();
    // Insertion order kept alongside the lookup: the unmatched rows are emitted from it, and
    // iterating the map instead would order them differently on every request.
    let mut order: Vec<&str> = Vec::new();
    for row in rows.map(Vec::as_slice).unwrap_or_default() {
        if let Some(user_id) = row.get("user_id").and_then(serde_json::Value::as_str) {
            if by_id.insert(user_id, row).is_none() {
                order.push(user_id);
            }
        }
    }

    let mut out = Vec::with_capacity(directory.len());
    let mut joined: std::collections::HashSet<String> = std::collections::HashSet::new();
    for mut row in directory {
        let Some(map) = row.as_object_mut() else { continue };
        let user_id =
            map.get("user_id").and_then(serde_json::Value::as_str).unwrap_or_default().to_owned();
        let matched = by_id.get(user_id.as_str()).map(|found| (*found).clone());
        if matched.is_some() {
            joined.insert(user_id);
        }
        map.insert("in_directory".into(), serde_json::Value::Bool(true));
        map.insert("usage".into(), matched.unwrap_or(serde_json::Value::Null));
        out.push(row);
    }
    for user_id in order {
        if joined.contains(user_id) {
            continue;
        }
        let Some(row) = by_id.get(user_id).copied() else { continue };
        out.push(serde_json::json!({
            "user_id": user_id,
            // Accurate rather than invented: no directory row means no roles were granted and no
            // access was revoked. `in_directory` is what tells the console it cannot manage them.
            "roles": [],
            "disabled": false,
            "in_directory": false,
            "usage": row.clone(),
        }));
    }
    out
}

/// The project's analytics read model, folded by the project's host over its own record (ADR 0127).
///
/// The console reads it here rather than through `/{project}/api/analytics/...`, which is a public
/// proxy path: the proxy serves it to anyone who can reach the launcher, while everything under
/// `/api/` sits behind `admin_auth::require_admin`. So an operator's identity is checked here,
/// on the browser's own request, and a relayed project separately requires a launcher token for the
/// same routes — the two questions being *who is asking* and *did this really come from the launcher*.
///
/// The query string passes through verbatim, so the launcher knows the resource without having to
/// know its parameters.
pub async fn agent_analytics_facts(
    State(state): State<AppState>,
    Path(name): Path<String>,
    RawQuery(query): RawQuery,
) -> Response {
    let limit = match crate::console_source::parse_limit(query.as_deref()) {
        Ok(limit) => limit,
        Err(err) => return (StatusCode::UNPROCESSABLE_ENTITY, format!("{err}\n")).into_response(),
    };
    crate::console_source::analytics_facts(&state, &name, limit).await
}

/// The rollup behind the console's project cards — same read model, same source rules as
/// [`agent_analytics_facts`], folded to a payload small enough to poll.
pub async fn agent_analytics_pulse(
    State(state): State<AppState>,
    Path(name): Path<String>,
) -> Response {
    crate::console_source::analytics_pulse(&state, &name).await
}

/// The application datasets a project declared (`ragbits_analytics.dataset_router`): descriptors only
/// — ids, column types, default panels — never rows.
///
/// Discovery is an operator surface like the rest of `/api/`: the project announces only that
/// the route exists in its public config, and answers the schemas to a call the launcher signs with
/// the same analytics scope as the facts. Never read from the record: datasets are the
/// application's own providers, so only a running instance can describe or answer them.
pub async fn agent_analytics_datasets(
    State(state): State<AppState>,
    Path(name): Path<String>,
) -> Response {
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        "/api/analytics/datasets",
        None,
        Scope::Analytics,
        SCAN_TIMEOUT,
    )
    .await
}

/// A dataset id as the library defines one (`ragbits_analytics.datasets.DATASET_ID`): two or three
/// dot-joined lowercase segments. Checked here as well as in the project because the id becomes a
/// path segment of the relayed call — the launcher relays a fixed operation, never an arbitrary path.
pub(crate) fn is_dataset_id(id: &str) -> bool {
    let segments: Vec<&str> = id.split('.').collect();
    (2..=3).contains(&segments.len())
        && segments.iter().all(|segment| {
            let mut chars = segment.chars();
            matches!(chars.next(), Some(first) if first.is_ascii_lowercase())
                && segment.len() <= 32
                && chars.all(|ch| ch.is_ascii_lowercase() || ch.is_ascii_digit() || ch == '_')
        })
}

/// The largest dataset query body relayed. A query is a limit and at most sixteen small filters;
/// anything bigger is not a query this contract can express.
const DATASET_QUERY_MAX_BYTES: usize = 16 * 1024;

/// A dataset provider may run up to its declared deadline (at most 30s) plus a short grace
/// (`ragbits_analytics.datasets.DEADLINE_CEILING`, `dataset_router.GRACE_SECONDS`). The relay
/// outwaits both, so a provider that answered is never turned into a gateway error.
const DATASET_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(35);

/// The relayed path for one dataset read, carrying the operator the launcher authenticated so the
/// application can apply a *stricter* rule of its own. Only a launcher-signed call reaches it, so
/// the project can trust the parameter the way it trusts the token.
fn dataset_query_path(dataset: &str, operator: &str) -> String {
    format!("/api/analytics/datasets/{dataset}/query?operator={}", path_segment(operator))
}

/// The relayed path for an application's layout import, carrying the authenticated operator whose
/// saved panels it reads — the same encoding and trust as [`dataset_query_path`].
fn dataset_imports_path(operator: &str) -> String {
    format!("/api/analytics/datasets/imports?operator={}", path_segment(operator))
}

/// Panels an application's earlier dashboard saved for this operator, mapped by the application
/// onto its datasets (`ragbits_analytics.dataset_router`, `layout_import`). Read-only on both sides:
/// the console adds them to the layout on screen and the operator decides whether to save, so the
/// application's store stays as it was — the backup a rollback reads.
pub async fn agent_analytics_dataset_imports(
    State(state): State<AppState>,
    Path(name): Path<String>,
    Extension(principal): Extension<AdminPrincipal>,
) -> Response {
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        &dataset_imports_path(&principal.subject),
        None,
        Scope::Analytics,
        SCAN_TIMEOUT,
    )
    .await
}

/// Read one application dataset. The body is validated as a bounded JSON object and passed on; the
/// project checks it against the dataset's declaration and answers rows with explicit truncation and
/// completeness, or a distinct error — relayed with its status, so a provider failure never reaches
/// the console as an empty table.
///
/// Dropping this handler drops its upstream request. The instance observes upstream disconnection
/// and signals cooperative provider cancellation. Socket regressions cover both hops.
pub async fn agent_analytics_dataset_query(
    State(state): State<AppState>,
    Path((name, dataset)): Path<(String, String)>,
    Extension(principal): Extension<AdminPrincipal>,
    Json(body): Json<serde_json::Value>,
) -> Response {
    if !is_dataset_id(&dataset) {
        return (StatusCode::UNPROCESSABLE_ENTITY, "invalid dataset id\n").into_response();
    }
    if !body.is_object() {
        return (StatusCode::UNPROCESSABLE_ENTITY, "a dataset query is a JSON object\n")
            .into_response();
    }
    if body.to_string().len() > DATASET_QUERY_MAX_BYTES {
        return (StatusCode::PAYLOAD_TOO_LARGE, "dataset query too large\n").into_response();
    }
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::POST,
        &dataset_query_path(&dataset, &principal.subject),
        Some(body),
        Scope::Analytics,
        DATASET_TIMEOUT,
    )
    .await
}

/// `?tenant_id=&conversation_id=` — which conversation of a project to read.
///
/// Both ride in the query string rather than the path. A host's reads are cross-tenant, so a
/// conversation id names nothing without its tenant; and an id is whatever the client sent as its
/// thread id (#236), which a path segment cannot carry once it contains a slash.
#[derive(Debug, serde::Deserialize)]
pub struct ConversationQuery {
    pub tenant_id: String,
    pub conversation_id: String,
}

/// One conversation's transcript, read from the project's host — the console's reader.
///
/// **No second reader.** A transcript the host cannot answer for is a status and a sentence, never
/// a relay to the project's own routes: that would need a launcher scope for conversation reads
/// that does not exist, and inventing one here would decide, in a route, the access question the
/// record has not settled (#173).
pub async fn agent_conversation(
    State(state): State<AppState>,
    Extension(principal): Extension<AdminPrincipal>,
    Path(name): Path<String>,
    Query(target): Query<ConversationQuery>,
) -> Response {
    crate::console_source::conversation(
        &state,
        &name,
        &target.tenant_id,
        &target.conversation_id,
        may_name_owners(&principal),
    )
    .await
}

/// Whether this caller may have the directory's names put beside the ids on a page.
///
/// The route is gated on `conversations.read`; the names come from the project's own directory,
/// which is `project_users.read`'s to give (ADR 0145). Checked in the handler rather than by a
/// second `need(...)` layer because holding only the first permission must still answer the page —
/// with ids — rather than 403: the transcripts are theirs to read, and who the people are is not.
pub(crate) fn may_name_owners(principal: &AdminPrincipal) -> bool {
    principal.permissions.allows(crate::admin_permissions::PROJECT_USERS_READ)
}

/// The project of this launcher, when the operator may read its conversations.
///
/// A host holds its own project's record behind its own process, so the readable set *is* the
/// registry: an unregistered project is not merely unlisted, it is unreachable. That is narrower
/// than the launcher-side replica this replaced, which kept a deleted registration's conversations
/// nameable; a retention route over the host is the answer if a deployment needs them back.
pub async fn console_projects(
    State(state): State<AppState>,
    Extension(principal): Extension<AdminPrincipal>,
) -> Response {
    let registered: Vec<String> = state
        .config
        .read()
        .await
        .project_name()
        .filter(|_| principal.permissions.allows(crate::admin_permissions::CONVERSATIONS_READ))
        .map(str::to_owned)
        .into_iter()
        .collect();
    crate::console_source::projects(registered)
}

/// `?search=&from=&to=&from_hour=&to_hour=&tz=&offset=&limit=` — which conversations, which page.
///
/// The filters ride to the launcher rather than being applied in the browser so that they cover
/// the whole record: a page filtered after the fact can only narrow what was already sent, which
/// makes "nothing in April" indistinguishable from "April was older than this page".
#[derive(Debug, Default, serde::Deserialize)]
pub struct ConversationsQuery {
    #[serde(default)]
    pub search: String,
    #[serde(default)]
    pub from: String,
    #[serde(default)]
    pub to: String,
    #[serde(default)]
    pub from_hour: String,
    #[serde(default)]
    pub to_hour: String,
    /// Minutes to add to UTC for the caller's local calendar; the browser knows its own.
    #[serde(default)]
    pub tz: i64,
    #[serde(default)]
    pub offset: usize,
    #[serde(default)]
    pub limit: usize,
}

/// One project's conversations, newest activity first — the index behind the console's list.
pub async fn agent_conversations(
    State(state): State<AppState>,
    Extension(principal): Extension<AdminPrincipal>,
    Path(name): Path<String>,
    Query(query): Query<ConversationsQuery>,
) -> Response {
    let listing = crate::conversation::ListQuery {
        search: query.search,
        from: query.from,
        to: query.to,
        from_hour: query.from_hour,
        to_hour: query.to_hour,
        tz_offset_minutes: query.tz,
        offset: query.offset,
        limit: if query.limit == 0 { crate::conversation::PAGE_DEFAULT } else { query.limit },
        owners: may_name_owners(&principal),
    };
    crate::console_source::conversations(&state, &name, &listing).await
}

/// What the console's Reports tab asks for: which kinds, which window, which page.
#[derive(serde::Deserialize, Default)]
pub struct ReportsQuery {
    /// A comma-separated list of kinds. Absent is no kind filter; present and empty is a filter
    /// that matches nothing, which is what an operator who switched every chip off asked for.
    pub kinds: Option<String>,
    #[serde(default)]
    pub from: String,
    #[serde(default)]
    pub to: String,
    #[serde(default)]
    pub from_hour: String,
    #[serde(default)]
    pub to_hour: String,
    /// Minutes to add to UTC for the caller's local calendar; the browser knows its own.
    #[serde(default)]
    pub tz: i64,
    #[serde(default)]
    pub offset: usize,
    #[serde(default)]
    pub limit: usize,
}

/// What users reported in this launcher's project — newest first, filtered and paged here.
///
/// Read through the host rather than the project's own routes for the same reason the transcript
/// is: `rb2-bugreports` has no read route at all, and a report about a project that has since
/// been stopped is exactly the one somebody needs to look at. The host answers for its own record;
/// the launcher joins its triage record and pages the result.
pub async fn console_reports(
    State(state): State<AppState>,
    Extension(principal): Extension<AdminPrincipal>,
    Query(query): Query<ReportsQuery>,
) -> Response {
    let request = crate::reports::ReportQuery {
        kinds: query.kinds.map(|list| {
            list.split(',').filter(|kind| !kind.is_empty()).map(str::to_string).collect()
        }),
        from: query.from,
        to: query.to,
        from_hour: query.from_hour,
        to_hour: query.to_hour,
        tz_offset_minutes: query.tz,
        offset: query.offset,
        limit: query.limit,
    };
    // The project, when the operator may read its reports.
    let projects: Vec<String> = state
        .config
        .read()
        .await
        .project_name()
        .filter(|_| principal.permissions.allows(crate::admin_permissions::REPORTS_READ))
        .map(str::to_owned)
        .into_iter()
        .collect();
    crate::console_source::reports(&state, &projects, &request).await
}

#[derive(serde::Deserialize)]
pub struct TriageBody {
    /// The three parts that name one report, in the body rather than the path: a tenant id is
    /// whatever an agent chose and a path segment cannot carry every one of them — the same reason
    /// a transcript is addressed by query rather than by path.
    pub project: String,
    pub tenant_id: String,
    pub report_id: String,
    /// One of `admin_report_triage::STATUSES`.
    pub status: String,
    #[serde(default)]
    pub note: String,
}

/// Move one filed report through the triage lifecycle.
///
/// The launcher's own record, never the project's (ADR 0146): what is written here decorates the
/// copy the console is reading and touches nothing a project stores. So a stopped project's reports
/// are still triageable — which is the point, since a report about a project somebody turned off is
/// exactly the one that needs answering.
///
/// The permission is checked against the named project here rather than by the route's gate: the
/// project is in the body, and the gate can only scope what it can read out of the path. The gate
/// still runs, and answers "does this principal hold `reports.triage` anywhere at all".
///
/// **No existence check.** The launcher keeps no copy of a project's reports to check against — a
/// report is the host's (ADR 0127) — and asking the host per click would put a scan behind a button
/// an operator presses while reading the row it is about. A row naming a report nothing has is
/// simply never joined onto anything: it decorates the listing or it decorates nothing.
pub async fn set_report_triage(
    State(state): State<AppState>,
    Extension(principal): Extension<AdminPrincipal>,
    Json(body): Json<TriageBody>,
) -> Response {
    if !principal.permissions.allows(crate::admin_permissions::REPORTS_TRIAGE) {
        return (
            StatusCode::FORBIDDEN,
            format!(
                "this needs the \"reports.triage\" permission for {:?}, and {} does not hold it \
                 there\n",
                body.project, principal.subject
            ),
        )
            .into_response();
    }
    // Keyed on the id the *listing* carries — the host renders a report's own integer key as a
    // string — so a caller sending `"01"` cannot store a row under a key nothing ever joins back,
    // which would be a write that reported success and stayed invisible.
    let Ok(report_id) = body.report_id.parse::<i64>() else {
        return (StatusCode::NOT_FOUND, "no such report\n").into_response();
    };
    let registry = state.registry.clone();
    let subject = principal.subject.clone();
    let now = crate::admin_accounts::now_rfc3339();
    let written = write_off_runtime(move || {
        crate::admin_report_triage::set(
            &registry,
            crate::admin_report_triage::ReportRef {
                project: &body.project,
                tenant: &body.tenant_id,
                id: &report_id.to_string(),
            },
            &body.status,
            &body.note,
            &subject,
            &now,
        )
    })
    .await;
    match written {
        Ok(crate::admin_report_triage::SetOutcome::Saved(triage)) => Json(triage).into_response(),
        Ok(crate::admin_report_triage::SetOutcome::Invalid(detail)) => {
            (StatusCode::UNPROCESSABLE_ENTITY, Json(serde_json::json!({ "detail": detail })))
                .into_response()
        }
        Err(err) => {
            tracing::error!("writing a report's triage failed: {err:#}");
            (StatusCode::INTERNAL_SERVER_ERROR, "could not save the triage status\n")
                .into_response()
        }
    }
}

/// One blob of one conversation, read through the project's host — an attachment or an artifact in
/// a transcript an operator is reading.
///
/// The scope is a path, not a query, because the timeline resolves a stored `/blobs/<sha>` by
/// concatenating it onto the asset base the payload handed it; see `conversation::asset_base` for
/// why its two segments are encoded.
///
/// **The link rule holds here**, and it is the host that holds it: a blob is served only where the
/// conversation's record carries a server-written *link* to it, never on a mere mention — the same
/// rule the agent applies, and the reason a digest quoted in someone's prompt does not become a way
/// to read their file.
pub async fn agent_conversation_blob(
    State(state): State<AppState>,
    Path((name, tenant, conversation, reference)): Path<(String, String, String, String)>,
) -> Response {
    let (Some(scope_tenant), Some(scope_conversation)) = (
        crate::conversation::decode_scope(&tenant),
        crate::conversation::decode_scope(&conversation),
    ) else {
        return (StatusCode::BAD_REQUEST, "malformed asset scope\n").into_response();
    };
    let Some(scope_digest) = crate::conversation::digest_of(&reference) else {
        return (StatusCode::BAD_REQUEST, "expected a 64-hex sha256 digest\n").into_response();
    };
    crate::console_source::conversation_blob(
        &state,
        &name,
        &scope_tenant,
        &scope_conversation,
        &scope_digest,
    )
    .await
}

/// Pre-provision a user on the project's directory, before they have ever signed in.
///
/// Deliberately not fanned out across the project's instances. A revisioned project keeps a
/// separate directory per instance (ADR 0025), and this reaches exactly one of them — the named
/// instance, or the first healthy one — same as [`update_agent_user`]. Creating on each in turn
/// would be a multi-write with no transaction across it, half-applied the moment one instance is
/// unreachable; the console says which instance answered instead.
pub async fn create_agent_user(
    State(state): State<AppState>,
    Path(name): Path<String>,
    Query(target): Query<InstanceQuery>,
    Json(body): Json<serde_json::Value>,
) -> Response {
    if !body.is_object() {
        return (StatusCode::UNPROCESSABLE_ENTITY, "expected a JSON object\n").into_response();
    }
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: target.instance.as_deref() },
        Method::POST,
        "/api/auth/admin/users",
        Some(body),
        Scope::Admin,
        DIRECTORY_TIMEOUT,
    )
    .await
}

pub async fn update_agent_user(
    State(state): State<AppState>,
    Path((name, user_id)): Path<(String, String)>,
    Query(target): Query<InstanceQuery>,
    Extension(principal): Extension<crate::admin_auth::AdminPrincipal>,
    Json(body): Json<serde_json::Value>,
) -> Response {
    if !is_relayable_user_id(&user_id) {
        return (StatusCode::UNPROCESSABLE_ENTITY, "invalid user id\n").into_response();
    }
    // The route an older client still calls, written where every other edit is (ADR 0222): a
    // directory row an account's record outranks would be an edit that silently did nothing.
    let edit = match serde_json::from_value::<crate::admin_access::Edit>(serde_json::json!({
        "project_roles": body.get("roles"),
        "disabled": body.get("disabled"),
    })) {
        Ok(edit) => edit,
        Err(_) => return (StatusCode::UNPROCESSABLE_ENTITY, "invalid access\n").into_response(),
    };
    crate::admin_access::write_project(
        &state,
        RelayTarget { project: &name, instance: target.instance.as_deref() },
        None,
        &user_id,
        &edit,
        &principal.subject,
        false,
    )
    .await
}

/// Remove a user from a project's directory.
///
/// The launcher is a courier, as it is for every other directory write: the project owns its own
/// record and decides what removing an account means (`ragbits_auth.router`'s `delete_admin_user` —
/// the account, its addresses, its identities, its password and its live sessions). What the
/// project deliberately does *not* touch is the conversations and turns that name the account:
/// those are the record's, they outlive the account id (ADR 0071), and erasing them is a separate
/// operation with its own contract (ADR 0063).
///
/// Like every relayed admin call this lands on **one** instance (`?instance=`, else whichever
/// answers), for the reason `update_agent_user` records: a revisioned project runs several and they
/// do not share a database (ADR 0025).
pub async fn delete_agent_user(
    State(state): State<AppState>,
    Path((name, user_id)): Path<(String, String)>,
    Query(target): Query<InstanceQuery>,
) -> Response {
    if !is_relayable_user_id(&user_id) {
        return (StatusCode::UNPROCESSABLE_ENTITY, "invalid user id\n").into_response();
    }
    let path = format!("/api/auth/admin/users/{user_id}");
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: target.instance.as_deref() },
        Method::DELETE,
        &path,
        None,
        Scope::Admin,
        DIRECTORY_TIMEOUT,
    )
    .await
}

/// Set a local user's password on a project that installs the `password` auth provider.
///
/// The launcher is a courier here and nothing more: it does not parse the body, does not decide what
/// a valid password is, and never logs either. The project owns those rules (`ragbits_auth.router`'s
/// `set_admin_user_password`) because it owns the hash — hashing on this side would put a plaintext
/// password in the launcher's memory for no gain and leave the project unable to enforce its own
/// policy when reached any other way.
///
/// Like every relayed admin call this lands on **one** instance (`?instance=`, else whichever
/// answers). A revisioned project runs several and they do not share a database (ADR 0025), so a
/// password set here is a password set there — the same fragmentation the `roles`/`disabled` write
/// above already has, and the same one the Access tab reports around.
pub async fn set_agent_user_password(
    State(state): State<AppState>,
    Path((name, user_id)): Path<(String, String)>,
    Query(target): Query<InstanceQuery>,
    Json(body): Json<serde_json::Value>,
) -> Response {
    if !is_relayable_user_id(&user_id) {
        return (StatusCode::UNPROCESSABLE_ENTITY, "invalid user id\n").into_response();
    }
    let path = format!("/api/auth/admin/users/{user_id}/password");
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: target.instance.as_deref() },
        Method::PUT,
        &path,
        Some(body),
        Scope::Admin,
        DIRECTORY_TIMEOUT,
    )
    .await
}

/// Whether `user_id` is safe to splice into a relayed path.
///
/// This is a path-injection guard, not an identity rule: the project decides which ids exist. What
/// it has to stop is a segment that steers the request somewhere else — one carrying `/`, `?` or
/// `#`, or a dots-only segment (`.`, `..`) that a normalizing hop between here and the project
/// would resolve away. Either would aim a launcher-signed, admin-scoped call at a route the caller
/// chose rather than the one written above.
///
/// `.`, `@` and `+` stay legal *inside* an id: a project's account key is an email address under
/// retired record 0069; current contract: ADR 0233 (plus-addressing included), and none of them can steer a request. The charset here and
/// the project's `EMAIL_PATTERN` are the same set on purpose — anything the project can create,
/// the console can address. Only a segment that is nothing but dots is refused.
pub(crate) fn is_relayable_user_id(user_id: &str) -> bool {
    !user_id.is_empty()
        && !user_id.chars().all(|ch| ch == '.')
        && user_id
            .chars()
            .all(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '_' | '-' | '.' | '@' | '+'))
}

/// A user-directory lookup is an indexed read of a handful of rows.
pub(crate) const DIRECTORY_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(5);

/// What `rb2-auth` states about a directory listing in headers rather than in the body, because
/// the body array is the wire contract every compliant image serves (`ragbits_auth.router`).
pub(crate) const DIRECTORY_TRUNCATED_HEADER: &str = "x-ragbits-directory-truncated";
pub(crate) const DIRECTORY_ROLES_HEADER: &str = "x-ragbits-directory-roles";
pub(crate) const DIRECTORY_PROVIDERS_HEADER: &str = "x-ragbits-directory-providers";

/// A comma-separated header as a list, empty when absent, unparseable or blank. An older project
/// simply does not send these, and that is a supported answer rather than an error.
pub(crate) fn header_list(headers: &hyper::HeaderMap, name: &str) -> Vec<String> {
    headers
        .get(name)
        .and_then(|value| value.to_str().ok())
        .map(|value| {
            value
                .split(',')
                .map(str::trim)
                .filter(|item| !item.is_empty())
                .map(str::to_owned)
                .collect()
        })
        .unwrap_or_default()
}

pub(crate) fn header_flag(headers: &hyper::HeaderMap, name: &str) -> bool {
    headers.get(name).and_then(|value| value.to_str().ok()).is_some_and(|value| value == "true")
}

/// An analytics request scans the project's whole database, under a deadline the project itself
/// enforces (`ragbits_analytics.router.DEADLINE_SECONDS`, 10s). The launcher has to outwait that, or
/// it would turn a scan that finished into a gateway error.
const SCAN_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(15);

/// `?instance=<id>` on a relayed admin call: which of a project's instances to reach.
#[derive(Debug, Default, serde::Deserialize)]
pub struct InstanceQuery {
    pub instance: Option<String>,
}

/// Where a relayed admin call goes: a project, and optionally one named instance of it.
#[derive(Clone, Copy)]
pub(crate) struct RelayTarget<'a> {
    pub(crate) project: &'a str,
    pub(crate) instance: Option<&'a str>,
}

/// Call one of a project's launcher-only routes, signed for the instance that answers.
///
/// With `instance`, exactly that instance is reached — `404` if the project has no such instance,
/// `503` if it is not answering — because its user directory is its own and a silent fallback to
/// a sibling would edit the wrong one. Without it, the first healthy instance answers, and the
/// response names it in [`crate::brand::INSTANCE_HEADER`] either way.
/// One relayed answer, before it becomes a `Response` — so a caller that needs to *read* the
/// project's reply (to join it to something else) does not have to re-dial the instance.
pub(crate) struct Relayed {
    pub(crate) status: StatusCode,
    pub(crate) bytes: axum::body::Bytes,
    pub(crate) instance: String,
    /// The project's own response headers. `rb2-auth` states things about a listing here rather
    /// than wrapping the body — whether the directory was capped, and which roles it declares —
    /// because the body array *is* the wire contract `ragbits-conform` probes.
    pub(crate) headers: hyper::HeaderMap,
}

/// A relay failure, boxed. A `Response` is wide enough that `Result<Relayed, Response>` makes
/// every success carry the error's size too (`clippy::result_large_err`); the failure side is one
/// status and one line of text, so it costs nothing to put behind a pointer.
fn relay_error(status: StatusCode, message: &'static str) -> Box<Response> {
    Box::new((status, message).into_response())
}

async fn relay_to_project(
    state: &AppState,
    target: RelayTarget<'_>,
    method: Method,
    path: &str,
    body: Option<serde_json::Value>,
    scope: Scope,
    timeout: std::time::Duration,
) -> Response {
    let mut response = match relay_raw(state, target, method, path, body, scope, timeout).await {
        Ok(relayed) => (
            relayed.status,
            [
                ("content-type", "application/json"),
                (crate::brand::INSTANCE_HEADER, relayed.instance.as_str()),
            ],
            relayed.bytes,
        )
            .into_response(),
        Err(response) => *response,
    };
    if matches!(
        scope,
        Scope::SimulationsRead
            | Scope::SimulationsRun
            | Scope::VectorStoreRead
            | Scope::VectorStoreManage
            | Scope::ToolsRead
            | Scope::ToolsRun
            | Scope::SubagentsRead
            | Scope::SubagentsRun
            | Scope::ChannelsRead
            | Scope::ChannelsManage
            | Scope::ChannelsConversations
            | Scope::ChannelsMemoryRead
            | Scope::ChannelsMemoryManage
            | Scope::ExperimentsRead
            | Scope::ExperimentsManage
            | Scope::ConfigRead
            | Scope::ConfigManage
    ) {
        response.headers_mut().insert(
            hyper::header::CACHE_CONTROL,
            hyper::header::HeaderValue::from_static("no-store"),
        );
    }
    response
}

pub(crate) async fn relay_raw(
    state: &AppState,
    target: RelayTarget<'_>,
    method: Method,
    path: &str,
    body: Option<serde_json::Value>,
    scope: Scope,
    timeout: std::time::Duration,
) -> Result<Relayed, Box<Response>> {
    use http_body_util::BodyExt;
    let (request, instance) = relay_request(state, target, method, path, body, scope).await?;
    let response = match tokio::time::timeout(timeout, state.client.request(request)).await {
        Ok(Ok(response)) => response,
        _ => {
            return Err(relay_error(
                StatusCode::BAD_GATEWAY,
                "the project's endpoint did not answer\n",
            ))
        }
    };
    let status = response.status();
    let headers = response.headers().clone();
    let bytes = match response.into_body().collect().await {
        Ok(body) => body.to_bytes(),
        Err(_) => return Err(relay_error(StatusCode::BAD_GATEWAY, "invalid project response\n")),
    };
    Ok(Relayed { status, bytes, instance, headers })
}

/// The signed request for one relayed call, and the id of the instance it is addressed to.
async fn relay_request(
    state: &AppState,
    target: RelayTarget<'_>,
    method: Method,
    path: &str,
    body: Option<serde_json::Value>,
    scope: Scope,
) -> Result<(hyper::Request<axum::body::Body>, String), Box<Response>> {
    let RelayTarget { project: name, instance } = target;
    let Some(record) = state.config.read().await.record(name).cloned() else {
        return Err(relay_error(StatusCode::NOT_FOUND, "unknown project\n"));
    };
    // A reachable instance's upstream, not the record's: a revisioned project has several. Its user
    // directory and its analytics live in that instance's own database — the fragmentation caveat is
    // the revisions ADR's, not this handler's.
    let instance = match instance {
        Some(id) => {
            let candidates = state.provider.list_instances(name, &record).await;
            let Some(chosen) = candidates.into_iter().find(|candidate| candidate.id == id) else {
                return Err(relay_error(StatusCode::NOT_FOUND, "unknown instance\n"));
            };
            if !state.provider.instance_healthy(&chosen).await {
                return Err(relay_error(
                    StatusCode::SERVICE_UNAVAILABLE,
                    "instance is not running\n",
                ));
            }
            chosen
        }
        None => match state.provider.healthy_upstream(name, &record).await {
            Some(first_healthy) => first_healthy,
            None => {
                return Err(relay_error(
                    StatusCode::SERVICE_UNAVAILABLE,
                    "project is not running\n",
                ))
            }
        },
    };
    let Ok(uri) = instance.upstream.uri(path) else {
        return Err(relay_error(StatusCode::INTERNAL_SERVER_ERROR, "invalid project URI\n"));
    };
    let payload = body.map(|value| value.to_string()).unwrap_or_default();
    let request = hyper::Request::builder()
        .method(method)
        .uri(uri)
        // Minted for this instance and this scope only, and valid for seconds: a project handed
        // one cannot present it to a sibling, and cannot keep it (`crate::identity`).
        .header(crate::brand::LAUNCHER_TOKEN_HEADER, state.identity.mint(&instance.id, scope))
        .header("content-type", "application/json")
        .body(axum::body::Body::from(payload));
    let Ok(request) = request else {
        return Err(relay_error(
            StatusCode::INTERNAL_SERVER_ERROR,
            "cannot build project request\n",
        ));
    };
    Ok((request, instance.id))
}

/// A relayed call whose answer is an SSE stream (ADR 0252): passed through frame by frame as the
/// project writes it, never collected.
///
/// `answer` bounds the wait for the project's response head. A refusal — any answer that is not a
/// `2xx` `text/event-stream` — is collected and relayed with its status, as [`relay_raw`] would.
/// A stream is relayed for at most `limit`; one the launcher ends there, or that breaks off, gets a
/// last `{"interrupted": {...}}` frame of the launcher's own, so the console can say why the run's
/// result never came. Dropping the response — the operator went away — drops the upstream request,
/// and the project cancels the run (ADR 0013's disconnect, one hop further). The body is pulled
/// only as fast as the console reads it, so a slow reader holds the project's writes back rather
/// than filling the launcher's memory.
pub(crate) async fn relay_stream(
    state: &AppState,
    target: RelayTarget<'_>,
    path: &str,
    body: serde_json::Value,
    scope: Scope,
    answer: std::time::Duration,
    limit: std::time::Duration,
) -> Response {
    use http_body_util::BodyExt;
    let (request, instance) =
        match relay_request(state, target, Method::POST, path, Some(body), scope).await {
            Ok(prepared) => prepared,
            Err(response) => return no_store(*response),
        };
    let response = match tokio::time::timeout(answer, state.client.request(request)).await {
        Ok(Ok(response)) => response,
        _ => {
            return no_store(
                (StatusCode::BAD_GATEWAY, "the project's endpoint did not answer\n")
                    .into_response(),
            )
        }
    };
    let status = response.status();
    let streams = status.is_success()
        && response
            .headers()
            .get(hyper::header::CONTENT_TYPE)
            .and_then(|value| value.to_str().ok())
            .is_some_and(|value| value.starts_with("text/event-stream"));
    if !streams {
        let bytes = match tokio::time::timeout(answer, response.into_body().collect()).await {
            Ok(Ok(body)) => body.to_bytes(),
            _ => {
                return no_store(
                    (StatusCode::BAD_GATEWAY, "invalid project response\n").into_response(),
                )
            }
        };
        return no_store(
            (
                status,
                [
                    ("content-type", "application/json"),
                    (crate::brand::INSTANCE_HEADER, instance.as_str()),
                ],
                bytes,
            )
                .into_response(),
        );
    }
    let relayed = RelayedStream {
        upstream: response.into_body(),
        deadline: Box::pin(tokio::time::sleep(limit)),
        limit,
        ended: false,
    };
    no_store(
        (
            StatusCode::OK,
            [
                ("content-type", "text/event-stream"),
                // No proxy in front of the launcher may hold frames back to batch them.
                ("x-accel-buffering", "no"),
                (crate::brand::INSTANCE_HEADER, instance.as_str()),
            ],
            axum::body::Body::new(relayed),
        )
            .into_response(),
    )
}

fn no_store(mut response: Response) -> Response {
    response
        .headers_mut()
        .insert(hyper::header::CACHE_CONTROL, hyper::header::HeaderValue::from_static("no-store"));
    response
}

/// The project's SSE body, passed through until it ends, breaks off or outlives its limit.
struct RelayedStream {
    upstream: hyper::body::Incoming,
    deadline: std::pin::Pin<Box<tokio::time::Sleep>>,
    limit: std::time::Duration,
    ended: bool,
}

impl RelayedStream {
    /// The launcher's own last frame: why the stream stopped before the project ended it. It opens
    /// with a blank line, so it is a frame of its own even after a frame the project left half-written.
    fn interrupted(reason: &str, detail: String) -> hyper::body::Frame<axum::body::Bytes> {
        let frame = serde_json::json!({"interrupted": {"reason": reason, "detail": detail}});
        hyper::body::Frame::data(axum::body::Bytes::from(format!("\n\ndata: {frame}\n\n")))
    }
}

impl hyper::body::Body for RelayedStream {
    type Data = axum::body::Bytes;
    type Error = std::convert::Infallible;

    fn poll_frame(
        self: std::pin::Pin<&mut Self>,
        cx: &mut std::task::Context<'_>,
    ) -> std::task::Poll<Option<Result<hyper::body::Frame<Self::Data>, Self::Error>>> {
        use std::task::Poll;
        let this = self.get_mut();
        if this.ended {
            return Poll::Ready(None);
        }
        // The deadline first: an upstream that never pauses must not outrun it.
        if std::future::Future::poll(this.deadline.as_mut(), cx).is_ready() {
            this.ended = true;
            return Poll::Ready(Some(Ok(Self::interrupted(
                "deadline",
                format!(
                    "The launcher relays a run for at most {} s; it stopped relaying this one, and \
                     the project cancelled it.",
                    this.limit.as_secs()
                ),
            ))));
        }
        loop {
            match std::pin::Pin::new(&mut this.upstream).poll_frame(cx) {
                Poll::Ready(Some(Ok(frame))) => match frame.into_data() {
                    Ok(data) => return Poll::Ready(Some(Ok(hyper::body::Frame::data(data)))),
                    Err(_) => continue, // trailers carry nothing the console reads
                },
                Poll::Ready(Some(Err(_))) => {
                    this.ended = true;
                    return Poll::Ready(Some(Ok(Self::interrupted(
                        "broken",
                        "The project's stream broke off before the run's result.".into(),
                    ))));
                }
                Poll::Ready(None) => {
                    this.ended = true;
                    return Poll::Ready(None);
                }
                Poll::Pending => break,
            }
        }
        Poll::Pending
    }
}

/// The project's launcher-only feature config (ADR 0173): core's, served whatever channels the
/// application added.
const FEATURE_CONFIG_PATH: &str = "/api/console/feature-config";

/// What a running agent announces about itself — the console's `live` and the Plugins page's
/// source.
///
/// The features come from [`FEATURE_CONFIG_PATH`], so an agent with no web channel still shows
/// them. The web channel's `/api/config` is read beside it where the agent serves one: it carries
/// `ui.plugins`, and `live` has always been that payload verbatim, so an agent with the web channel
/// reports what it did before. An older ragbits serves no feature-config route; its `/api/config`
/// features stand.
async fn fetch_agent_live(
    state: &AppState,
    instance: &crate::routing::Instance,
) -> Option<serde_json::Value> {
    let timeout = state.provider.timeouts().health;
    let token = state.identity.mint(&instance.id, Scope::FeaturesRead);
    let (feature_config, config) = tokio::join!(
        fetch_agent_json(
            &state.client,
            &instance.upstream,
            FEATURE_CONFIG_PATH,
            Some(&token),
            timeout
        ),
        fetch_agent_json(&state.client, &instance.upstream, "/api/config", None, timeout),
    );
    agent_live(feature_config, config)
}

/// `live` from the two reads: the feature config's `features` over the web channel's payload, or
/// alone when the agent serves no web channel.
fn agent_live(
    feature_config: Option<serde_json::Value>,
    config: Option<serde_json::Value>,
) -> Option<serde_json::Value> {
    let theme = feature_config
        .as_ref()
        .and_then(|body| body.get("theme").filter(|theme| theme.is_object()).cloned());
    let themes = feature_config
        .as_ref()
        .and_then(|body| body.get("themes").filter(|themes| themes.is_array()).cloned());
    let features = feature_config
        .and_then(|body| body.get("features").filter(|features| features.is_object()).cloned());
    let mut live = match (features, config) {
        (Some(features), Some(mut config)) if config.is_object() => {
            config["features"] = features;
            Some(config)
        }
        (Some(features), _) => Some(serde_json::json!({ "features": features })),
        (None, config) => config,
    };
    if let (Some(theme), Some(live)) = (theme, live.as_mut().filter(|live| live.is_object())) {
        live[CONSOLE_THEME_KEY] = theme;
    }
    if let (Some(themes), Some(live)) = (themes, live.as_mut().filter(|live| live.is_object())) {
        live[CONSOLE_THEMES_KEY] = themes;
    }
    live
}

/// `timeout` comes from the active provider: reaching a child process on loopback and reaching a
/// pod across a cluster network are not the same budget (`provider::Timeouts`).
pub(crate) async fn fetch_agent_json(
    client: &crate::proxy::HttpClient,
    upstream: &crate::upstream::Upstream,
    path: &str,
    token: Option<&str>,
    timeout: std::time::Duration,
) -> Option<serde_json::Value> {
    use http_body_util::BodyExt;

    let uri: hyper::Uri = upstream.uri(path).ok()?;
    let mut request = hyper::Request::builder().method(hyper::Method::GET).uri(uri);
    if let Some(token) = token {
        request = request.header(crate::brand::LAUNCHER_TOKEN_HEADER, token);
    }
    let request = request.body(axum::body::Body::empty()).ok()?;
    let response = tokio::time::timeout(timeout, client.request(request)).await.ok()?.ok()?;
    if !response.status().is_success() {
        return None;
    }
    let bytes = response.into_body().collect().await.ok()?.to_bytes();
    serde_json::from_slice(&bytes).ok()
}

#[cfg(all(test, unix))]
mod agent_live_tests {
    use axum::extract::State;
    use axum::http::{HeaderMap, StatusCode};
    use axum::routing::get;
    use axum::{Json, Router};
    use http_body_util::BodyExt;
    use serde_json::json;

    use super::agent_live;

    #[test]
    fn the_feature_config_wins_over_the_web_channels_copy() {
        let live = agent_live(
            Some(json!({"features": {"memory": {"enabled": false}}})),
            Some(json!({"features": {"memory": {"mode": "full"}}, "ui": {"plugins": ["memory"]}})),
        );
        assert_eq!(
            live,
            Some(
                json!({"features": {"memory": {"enabled": false}}, "ui": {"plugins": ["memory"]}})
            )
        );
    }

    #[test]
    fn an_agent_with_no_web_channel_reports_its_features_alone() {
        let live = agent_live(Some(json!({"features": {"analytics": {}}})), None);
        assert_eq!(live, Some(json!({"features": {"analytics": {}}})));
    }

    #[test]
    fn an_older_ragbits_without_the_route_keeps_its_api_config() {
        let config = json!({"features": {"memory": {}}, "ui": {"plugins": []}});
        assert_eq!(agent_live(None, Some(config.clone())), Some(config));
        assert_eq!(agent_live(None, None), None);
    }

    #[test]
    fn the_console_theme_rides_the_feature_config() {
        let theme =
            json!({"id": "ocean", "scheme": "light", "tokens": {"light": {"--accent": "#0e7490"}}});
        let live = agent_live(
            Some(json!({"features": {}, "theme": theme.clone()})),
            Some(json!({"ui": {"themes": {"available": ["ocean"]}}})),
        )
        .unwrap();
        assert_eq!(live["console_theme"], theme);
        let listing = super::plugins_listing(Some(("demo", &live)));
        assert_eq!(listing["theme"], theme);
        assert_eq!(super::plugins_listing(None)["theme"], serde_json::Value::Null);
    }

    #[test]
    fn the_themes_the_project_offers_ride_the_feature_config() {
        let ocean = json!({"id": "ocean", "scheme": "system", "tokens": {"light": {"--accent": "#0e7490"}}});
        let live = agent_live(
            Some(json!({"features": {}, "themes": [ocean.clone(), "not a theme"]})),
            None,
        )
        .unwrap();
        let listing = super::plugins_listing(Some(("demo", &live)));
        assert_eq!(listing["themes"], json!([ocean]));
        assert_eq!(listing["theme"], serde_json::Value::Null);
        assert_eq!(super::plugins_listing(None)["themes"], json!([]));
    }

    /// An agent serving `/health` and the feature-config route only — no web channel, so no
    /// `/api/config` — refusing a call that carries no launcher token.
    async fn agent_with_no_web_channel() -> u16 {
        let app = Router::new().route("/health", get(|| async { "ok" })).route(
            super::FEATURE_CONFIG_PATH,
            get(|headers: HeaderMap| async move {
                if headers.get(crate::brand::LAUNCHER_TOKEN_HEADER).is_none() {
                    return Err(StatusCode::UNAUTHORIZED);
                }
                Ok(Json(json!({"features": {"annotations": {"declared": []}}})))
            }),
        );
        let listener = tokio::net::TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let port = listener.local_addr().unwrap().port();
        tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        port
    }

    #[tokio::test]
    async fn the_detail_of_an_agent_with_no_web_channel_shows_its_features() {
        let port = agent_with_no_web_channel().await;
        let state = crate::admin_auth::test_state();
        let record: crate::config::ProjectRecord = serde_json::from_value(json!({
            "port": port, "path": ".", "framework": "pydantic_ai", "autostart": false
        }))
        .unwrap();
        if let crate::provider::Provider::Local(local) = state.provider.as_ref() {
            for instance in crate::routing::instances("shop", &record) {
                local.attach_test_process(&instance.id).await;
            }
        }
        state.config.write().await.set_project("shop", record.clone());

        let response =
            super::agent_details(State(state.clone()), axum::extract::Path("shop".into())).await;
        let body = response.into_body().collect().await.unwrap().to_bytes();
        let detail: serde_json::Value = serde_json::from_slice(&body).unwrap();
        state.provider.stop("shop", &record).await.unwrap();

        assert_eq!(detail["live"], json!({"features": {"annotations": {"declared": []}}}));
    }
}

pub async fn start_agent(State(state): State<AppState>, Path(name): Path<String>) -> Response {
    let Some(record) = state.config.read().await.record(&name).cloned() else {
        return (StatusCode::NOT_FOUND, "unknown agent\n").into_response();
    };
    match state.provider.start(&name, &record).await {
        Ok(()) => {
            state.instances.refresh(&state.provider, &name, &record).await;
            Json(serde_json::json!({"status": "starting"})).into_response()
        }
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response(),
    }
}

pub async fn stop_agent(State(state): State<AppState>, Path(name): Path<String>) -> Response {
    let Some(record) = state.config.read().await.record(&name).cloned() else {
        return (StatusCode::NOT_FOUND, "unknown agent\n").into_response();
    };
    match state.provider.stop(&name, &record).await {
        Ok(stopped) => {
            state.instances.refresh(&state.provider, &name, &record).await;
            Json(serde_json::json!({"status": if stopped { "stopped" } else { "not-running" }}))
                .into_response()
        }
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response(),
    }
}

/// Which of a project's two layouts a request addresses. A closed set in the path rather than a
/// free-form owner key: an operator may only ever write their own layout or the shared one, so the
/// owner is derived from the authenticated principal and never taken from the caller.
#[derive(Debug, PartialEq)]
enum LayoutScope {
    Personal,
    Main,
}

impl LayoutScope {
    fn parse(raw: &str) -> Option<Self> {
        match raw {
            "personal" => Some(Self::Personal),
            "main" => Some(Self::Main),
            _ => None,
        }
    }

    /// The key this scope is stored under for `principal`, or `None` when the principal has no
    /// personal key of its own — see [`personal_owner`].
    fn owner<'a>(&self, principal: &'a crate::admin_auth::AdminPrincipal) -> Option<&'a str> {
        match self {
            Self::Personal => personal_owner(principal),
            Self::Main => Some(crate::analytics_layout::MAIN_OWNER),
        }
    }
}

/// The key holding `principal`'s own layouts.
///
/// `None` when the subject is the literal [`MAIN_OWNER`](crate::analytics_layout::MAIN_OWNER).
/// ADR 0035 treats `__main__` as a key no real subject can take — but a subject is whatever the
/// authenticating edge puts in its identity header (ADR 0024), so the invariant is enforced
/// here rather than assumed. Without this, an operator the edge names `__main__` would read and
/// overwrite the project's shared layout as their personal one.
fn personal_owner(principal: &crate::admin_auth::AdminPrincipal) -> Option<&str> {
    (principal.subject != crate::analytics_layout::MAIN_OWNER).then_some(&principal.subject)
}

/// The caller has no personal layout key because the edge handed it the reserved subject. Nothing
/// the caller can do about it, so the log carries the detail for whoever configured that edge.
fn reserved_subject() -> Response {
    tracing::warn!(
        subject = crate::analytics_layout::MAIN_OWNER,
        "an authenticated subject collides with the reserved shared-layout owner key; \
         check the identity header the authenticating edge sends"
    );
    (StatusCode::FORBIDDEN, "this identity cannot own a layout\n").into_response()
}

/// The directory listing's header parsing, pinned on every target: an older project sends none of
/// these headers, so "absent" has to mean "this project does not say", never a parse failure.
#[cfg(test)]
mod directory_header_tests {
    use super::{header_flag, header_list};

    fn headers(pairs: &[(&str, &str)]) -> hyper::HeaderMap {
        let mut map = hyper::HeaderMap::new();
        for (name, value) in pairs {
            map.insert(
                hyper::header::HeaderName::from_bytes(name.as_bytes()).unwrap(),
                hyper::header::HeaderValue::from_str(value).unwrap(),
            );
        }
        map
    }

    #[test]
    fn a_missing_header_is_an_empty_list_not_a_failure() {
        assert!(header_list(&headers(&[]), "x-ragbits-directory-roles").is_empty());
    }

    #[test]
    fn a_comma_separated_header_splits_and_trims() {
        let map = headers(&[("x-ragbits-directory-roles", "admin, reviewer ,analyst")]);
        assert_eq!(
            header_list(&map, "x-ragbits-directory-roles"),
            ["admin", "reviewer", "analyst"]
        );
    }

    #[test]
    fn blank_entries_are_dropped_rather_than_offered_as_a_role() {
        let map = headers(&[("x-ragbits-directory-roles", "admin,,  ,reviewer,")]);
        assert_eq!(header_list(&map, "x-ragbits-directory-roles"), ["admin", "reviewer"]);
    }

    #[test]
    fn an_empty_header_declares_nothing() {
        assert!(header_list(
            &headers(&[("x-ragbits-directory-roles", "")]),
            "x-ragbits-directory-roles"
        )
        .is_empty());
    }

    #[test]
    fn only_the_literal_true_sets_the_flag() {
        let name = "x-ragbits-directory-truncated";
        assert!(header_flag(&headers(&[(name, "true")]), name));
        assert!(!header_flag(&headers(&[(name, "false")]), name));
        // Not a general truthiness check: the project sends the literal string or nothing.
        assert!(!header_flag(&headers(&[(name, "1")]), name));
        assert!(!header_flag(&headers(&[]), name));
    }
}

/// Kept beside [`LayoutScope`] rather than in this file's other `mod tests`, which is `cfg(unix)`
/// for `project_owner`'s sake. This mapping is the whole of the access control on a layout, so it
/// is worth pinning on every target.
#[cfg(test)]
mod layout_scope_tests {
    use super::{personal_owner, LayoutScope};
    use crate::admin_auth::AdminPrincipal;
    use crate::analytics_layout::MAIN_OWNER;

    fn principal(subject: &str) -> AdminPrincipal {
        AdminPrincipal {
            subject: subject.to_owned(),
            display_name: subject.to_owned(),
            role: "admin".into(),
            permissions: crate::admin_roles::Permissions::all(),
        }
    }

    #[test]
    fn only_the_two_named_scopes_are_addressable() {
        assert_eq!(LayoutScope::parse("personal"), Some(LayoutScope::Personal));
        assert_eq!(LayoutScope::parse("main"), Some(LayoutScope::Main));
        // Notably the owner key itself: the wire carries a scope, never an owner.
        assert_eq!(LayoutScope::parse(MAIN_OWNER), None);
        assert_eq!(LayoutScope::parse("ada@example.com"), None);
        assert_eq!(LayoutScope::parse(""), None);
    }

    #[test]
    fn a_personal_layout_is_keyed_to_the_caller_and_nobody_else() {
        let ada = principal("ada@example.com");

        assert_eq!(LayoutScope::Personal.owner(&ada), Some("ada@example.com"));
        assert_eq!(LayoutScope::Main.owner(&ada), Some(MAIN_OWNER));
    }

    #[test]
    fn a_subject_naming_the_shared_key_gets_no_personal_layout_at_all() {
        let impostor = principal(MAIN_OWNER);

        // Otherwise this operator's "personal" layout *is* the project's shared one, silently.
        assert_eq!(personal_owner(&impostor), None);
        assert_eq!(LayoutScope::Personal.owner(&impostor), None);
        // Publishing the shared layout stays open to them — it is the key they were handed.
        assert_eq!(LayoutScope::Main.owner(&impostor), Some(MAIN_OWNER));
    }
}

/// Reject a project the launcher does not know, so the layout file cannot be grown by naming
/// arbitrary strings.
async fn known_project(state: &AppState, name: &str) -> bool {
    state.config.read().await.serves(name)
}

/// Adopt a project's `annotations.json`, if it ships one and its document is still empty. Shared by
/// registration and boot, because a project registered before this existed has never been offered
/// its own seed and would otherwise need re-registering to get one.
///
/// Local paths only: `record.path` is empty for a project the remote provider runs, which has no
/// directory on this machine to read.
pub(crate) async fn seed_annotations(
    state: &AppState,
    name: &str,
    record: &crate::config::ProjectRecord,
) {
    if record.path.as_os_str().is_empty() {
        return;
    }
    let registry = state.registry.clone();
    let (agent, dir) = (name.to_string(), record.path.clone());
    // redb parks its thread on a write; the same `spawn_blocking` every other registry write here
    // goes through.
    let seeded = tokio::task::spawn_blocking(move || {
        crate::admin_annotations::seed_from_file_if_empty(&registry, &agent, &dir)
    })
    .await;
    match seeded {
        Ok(Ok(true)) => tracing::info!(
            agent = %name,
            "adopted the annotation dimensions from {}",
            crate::admin_annotations::SEED_FILE
        ),
        Ok(Ok(false)) => {}
        Ok(Err(err)) => tracing::warn!(
            agent = %name,
            "ignoring {}: {err:#}",
            crate::admin_annotations::SEED_FILE
        ),
        Err(join) => tracing::warn!(agent = %name, "seeding annotations panicked: {join}"),
    }
}

// --- annotation dimensions ------------------------------------------------------------------------

/// One project's configured annotation dimensions (ADR 0010): the closed label sets an LLM picks
/// from as each turn persists, and the prompts it picks with.
///
/// Registered projects only, the rule the layout routes keep — a document nobody can route to is a
/// document nobody can see the effect of.
/// A preview classifies one sample with a model, so the budget is a classification's, not a
/// directory lookup's: `DIRECTORY_TIMEOUT` (5 s) is shorter than the instance's own 20 s ceiling on
/// one call, and relaying with it would report a timeout the instance had not reached.
const PREVIEW_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(30);

/// `POST /api/agents/{name}/annotations/preview` — try a draft dimension on one sample.
///
/// Relayed rather than answered here, and that is the whole point: the model credentials, the model
/// default and the classifier are the project's. A preview the launcher ran would prove nothing
/// about the process that actually classifies — least of all the thing an operator most needs to
/// learn, which is whether *that* process can reach a model at all.
///
/// `annotations.manage`, not `read`: this spends the project's model budget on demand.
pub async fn preview_agent_annotation(
    State(state): State<AppState>,
    Path(name): Path<String>,
    Query(target): Query<InstanceQuery>,
    Json(body): Json<serde_json::Value>,
) -> Response {
    if !body.is_object() {
        return (StatusCode::UNPROCESSABLE_ENTITY, "expected a JSON object\n").into_response();
    }
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: target.instance.as_deref() },
        Method::POST,
        "/api/annotations/preview",
        Some(body),
        Scope::Annotations,
        PREVIEW_TIMEOUT,
    )
    .await
}

/// `GET /api/agents/{name}/annotations/status` — what an instance is actually running.
///
/// One healthy instance answers, which is what `relay_to_project` reaches. That makes this a claim
/// about "the configuration loads and this instance can classify", not about every replica being
/// converged; the response carries the instance id in `INSTANCE_HEADER` so the console can say
/// which one spoke. Per-replica rollout is a fan-out over `list_instances` and is not this route.
pub async fn agent_annotations_status(
    State(state): State<AppState>,
    Path(name): Path<String>,
    Query(target): Query<InstanceQuery>,
) -> Response {
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: target.instance.as_deref() },
        Method::GET,
        "/api/annotations/status",
        None,
        Scope::Annotations,
        DIRECTORY_TIMEOUT,
    )
    .await
}

pub async fn agent_annotations(
    State(state): State<AppState>,
    Path(name): Path<String>,
) -> Response {
    if !known_project(&state, &name).await {
        return (StatusCode::NOT_FOUND, "no such project\n").into_response();
    }
    let registry = state.registry.clone();
    // Off the runtime like every other registry access: redb parks the thread it runs on, and this
    // executor is also proxying every agent request the box serves.
    match write_off_runtime(move || crate::admin_annotations::get(&registry, &name)).await {
        Ok(document) => Json(document).into_response(),
        Err(err) => {
            tracing::warn!("reading annotation dimensions failed: {err:#}");
            (StatusCode::SERVICE_UNAVAILABLE, "could not read the annotation dimensions\n")
                .into_response()
        }
    }
}

#[derive(serde::Deserialize)]
pub struct AnnotationsBody {
    /// The revision the client read. A write against any other one is refused rather than merged:
    /// the document is a set, and merging two edits of a set silently resurrects what one deleted.
    pub revision: u64,
    /// Required, not defaulted: whole-document semantics make an *empty* array a deletion of every
    /// dimension, and a body that merely forgot the key — a half-written script, a typo'd field —
    /// must not read as one. The console always sends the array; a 422 here costs it nothing.
    pub dimensions: Vec<crate::admin_annotations::DimensionInput>,
}

/// Replace a project's dimensions. The whole document, because leaving a dimension out is how the
/// console deletes one.
///
/// The launcher does not check a name against what the agent declares in code — it cannot know an
/// agent's source. The console refuses a clash it can see, and the instance itself gives code the
/// name (`ragbits_annotations.serve.DimensionProvider`), so a clash that reaches here is ignored by
/// the reader rather than obeyed.
///
/// These two refusals are the launcher's first JSON error bodies; every other route answers with a
/// line of text. A conflict has to carry the current document — the console's whole recovery is to
/// show what the other writer saved — and no text body can. `detail` is the key the console's error
/// reader already looks for, so a plain-text refusal from anywhere else still reads correctly.
pub async fn save_agent_annotations(
    State(state): State<AppState>,
    Extension(principal): Extension<crate::admin_auth::AdminPrincipal>,
    Path(name): Path<String>,
    Json(body): Json<AnnotationsBody>,
) -> Response {
    if !known_project(&state, &name).await {
        return (StatusCode::NOT_FOUND, "no such project\n").into_response();
    }
    let registry = state.registry.clone();
    let subject = principal.subject.clone();
    let now = crate::admin_accounts::now_rfc3339();
    let written = write_off_runtime(move || {
        crate::admin_annotations::put(
            &registry,
            &name,
            body.revision,
            &body.dimensions,
            &subject,
            &now,
        )
    })
    .await;
    match written {
        Ok(crate::admin_annotations::PutOutcome::Saved(document)) => Json(document).into_response(),
        Ok(crate::admin_annotations::PutOutcome::Conflict(current)) => (
            StatusCode::CONFLICT,
            Json(serde_json::json!({
                "detail": "someone else saved these dimensions first — this is what they now say",
                "current": current,
            })),
        )
            .into_response(),
        Ok(crate::admin_annotations::PutOutcome::Invalid(detail)) => {
            (StatusCode::UNPROCESSABLE_ENTITY, Json(serde_json::json!({ "detail": detail })))
                .into_response()
        }
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response(),
    }
}

/// This operator's layout for one project, plus the shared fallback and, when known, who last
/// saved the shared one and when (`main_updated_by` / `main_updated_at`, null otherwise). The
/// dashboard resolves the precedence itself — see `dashboardState.ts`.
pub async fn analytics_layouts(
    State(state): State<AppState>,
    Extension(principal): Extension<crate::admin_auth::AdminPrincipal>,
    Path(project): Path<String>,
) -> Response {
    if !known_project(&state, &project).await {
        return (StatusCode::NOT_FOUND, "no such project\n").into_response();
    }
    let Some(owner) = personal_owner(&principal) else {
        return reserved_subject();
    };
    match state.analytics_layouts.get(owner).await {
        Ok(layouts) => Json(layouts).into_response(),
        Err(err) => {
            tracing::warn!(project = %project, "reading analytics layouts failed: {err:#}");
            (StatusCode::SERVICE_UNAVAILABLE, "could not read saved layouts\n").into_response()
        }
    }
}

pub async fn save_analytics_layout(
    State(state): State<AppState>,
    Extension(principal): Extension<crate::admin_auth::AdminPrincipal>,
    Path((project, scope)): Path<(String, String)>,
    Json(layout): Json<serde_json::Value>,
) -> Response {
    let Some(scope) = LayoutScope::parse(&scope) else {
        return (StatusCode::NOT_FOUND, "no such layout scope\n").into_response();
    };
    if !known_project(&state, &project).await {
        return (StatusCode::NOT_FOUND, "no such project\n").into_response();
    }
    if !layout.is_object() {
        return (StatusCode::UNPROCESSABLE_ENTITY, "a layout must be an object\n").into_response();
    }
    let Some(owner) = scope.owner(&principal) else {
        return reserved_subject();
    };
    match state.analytics_layouts.put(owner, layout, &principal.subject).await {
        Ok(()) => StatusCode::NO_CONTENT.into_response(),
        Err(err) => {
            tracing::warn!(project = %project, "saving an analytics layout failed: {err:#}");
            (StatusCode::SERVICE_UNAVAILABLE, "could not save the layout\n").into_response()
        }
    }
}

pub async fn delete_analytics_layout(
    State(state): State<AppState>,
    Extension(principal): Extension<crate::admin_auth::AdminPrincipal>,
    Path((project, scope)): Path<(String, String)>,
) -> Response {
    let Some(scope) = LayoutScope::parse(&scope) else {
        return (StatusCode::NOT_FOUND, "no such layout scope\n").into_response();
    };
    if !known_project(&state, &project).await {
        return (StatusCode::NOT_FOUND, "no such project\n").into_response();
    }
    let Some(owner) = scope.owner(&principal) else {
        return reserved_subject();
    };
    match state.analytics_layouts.delete(owner).await {
        // Deleting what is not there is the state the caller asked for, so it is not an error —
        // the console disables these controls when there is nothing to forget anyway.
        Ok(_) => StatusCode::NO_CONTENT.into_response(),
        Err(err) => {
            tracing::warn!(project = %project, "deleting an analytics layout failed: {err:#}");
            (StatusCode::SERVICE_UNAVAILABLE, "could not delete the layout\n").into_response()
        }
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

#[cfg(test)]
mod relay_path_tests {
    use super::is_relayable_user_id;

    #[test]
    fn a_local_username_and_an_oauth2_id_both_relay() {
        assert!(is_relayable_user_id("ada"));
        assert!(is_relayable_user_id("ada.lovelace-1"));
        assert!(is_relayable_user_id("google_1234567890"));
        // The shapes the charset was widened for: an address is a user id on the project plane
        // (retired record 0069; current contract: ADR 0233), and an allocated account id is what the console holds (ADR 0071). Asserted
        // rather than assumed — the guard is only as good as the ids it does not refuse, and a
        // narrowing here would take out every address-shaped relay without failing a hostile test.
        assert!(is_relayable_user_id("ada@example.com"));
        assert!(is_relayable_user_id("ada.b+tag@sub.example.co.uk"));
        assert!(is_relayable_user_id("acct_0f1e2d3c4b5a69788796a5b4c3d2e1f0"));
    }

    #[test]
    fn a_segment_that_could_steer_the_call_elsewhere_is_refused() {
        // Each of these would aim a launcher-signed, admin-scoped request at a route the caller
        // picked rather than the one the handler wrote.
        for hostile in ["", ".", "..", "../../api/revocations", "a/b", "a?x=1", "a#f"] {
            assert!(!is_relayable_user_id(hostile), "should refuse {hostile:?}");
        }
    }
}

#[cfg(all(test, unix))]
mod tests {
    use super::{project_owner, registry_view};

    #[test]
    fn the_registry_route_never_serves_a_projects_env() {
        let mut record = crate::config::ProjectRecord {
            config: serde_json::Value::Null,
            path: "/tmp".into(),
            framework: "pydantic_ai".into(),
            command: crate::config::default_command(),
            port: 8101,
            socket: None,
            autostart: true,
            env_file: None,
            env: std::collections::BTreeMap::new(),
            revisions: Vec::new(),
            withhold_conversations: false,
        };
        record.env.insert("OPENAI_API_KEY".into(), "sk-secret".into());
        let project = crate::config::Project { name: "travel".to_string(), record };

        let served = registry_view(Some(&project));

        let raw = served.to_string();
        assert!(!raw.contains("sk-secret"), "a declared secret leaked into the registry route");
        assert!(served["travel"].get("env").is_none(), "the env key should vanish, not empty out");
        // The rest of the record is still the raw shape the CLI deserializes.
        assert_eq!(served["travel"]["port"], 8101);
    }

    #[test]
    fn the_project_owner_is_the_paths_unix_owner() {
        // A directory this process creates is owned by this process's user.
        let dir = std::env::temp_dir().join(format!("ragbits-owner-test-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let owner = project_owner(&dir);
        std::fs::remove_dir_all(&dir).ok();
        assert!(owner.as_deref().is_some_and(|name| !name.is_empty()), "no owner for {dir:?}");
    }

    #[test]
    fn a_missing_path_has_no_owner() {
        assert_eq!(project_owner(std::path::Path::new("/nonexistent/ragbits-test-path")), None);
    }
}

pub async fn agent_logs(
    State(state): State<AppState>,
    Path(name): Path<String>,
    Query(query): Query<LogsQuery>,
) -> Response {
    if !state.config.read().await.serves(&name) {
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

#[cfg(test)]
mod join_tests {
    use super::join_directory_to_usage;
    use serde_json::json;

    /// A directory row with no usage is *unknown*, not zero — the user signed in and has done
    /// nothing yet, or the project replicates nothing. `$0.00` would claim knowledge the launcher
    /// does not have.
    #[test]
    fn a_directory_row_with_no_usage_is_unknown_not_zero() {
        let joined = join_directory_to_usage(
            vec![json!({"user_id": "quiet", "roles": [], "disabled": false})],
            Some(&json!({"users": []})),
        );
        assert_eq!(joined[0]["usage"], serde_json::Value::Null);
        assert_eq!(joined[0]["in_directory"], json!(true));
    }

    /// Someone spending without an auth row — an embed token, the no-auth dev principal — is exactly
    /// who an operator needs to see. Dropping them would make this tab's spend disagree with the
    /// project's own totals, so they are listed and marked unmanageable instead.
    #[test]
    fn a_user_only_analytics_knows_is_listed_but_not_editable() {
        let joined = join_directory_to_usage(
            vec![json!({"user_id": "ada", "roles": [], "disabled": false})],
            Some(&json!({"users": [
                {"user_id": "ada", "turns": 2},
                {"user_id": "embedded-guest", "turns": 9},
            ]})),
        );
        let guest = joined.iter().find(|row| row["user_id"] == json!("embedded-guest")).unwrap();
        assert_eq!(guest["in_directory"], json!(false));
        assert_eq!(guest["usage"]["turns"], json!(9));
        let ada = joined.iter().find(|row| row["user_id"] == json!("ada")).unwrap();
        assert_eq!(ada["in_directory"], json!(true));
        assert_eq!(ada["usage"]["turns"], json!(2));
    }

    /// Unmanaged rows keep the order usage reported them in. The console tie-breaks its sort on
    /// arrival index, so hash-iteration order would reshuffle equal-usage rows between refreshes.
    #[test]
    fn unmanaged_rows_keep_a_stable_order() {
        let usage = json!({"users": [
            {"user_id": "zoe", "turns": 1},
            {"user_id": "adam", "turns": 1},
            {"user_id": "mid", "turns": 1},
        ]});
        let ids = |rows: Vec<serde_json::Value>| -> Vec<String> {
            rows.iter().map(|r| r["user_id"].as_str().unwrap_or_default().to_owned()).collect()
        };
        let first = ids(join_directory_to_usage(Vec::new(), Some(&usage)));
        assert_eq!(first, ["zoe", "adam", "mid"]);
        for _ in 0..8 {
            assert_eq!(ids(join_directory_to_usage(Vec::new(), Some(&usage))), first);
        }
    }

    /// With the host unreachable the tab still lists who may use the project — every row simply
    /// has unknown usage, which is a different statement from "nobody has used it".
    #[test]
    fn the_directory_still_lists_when_there_is_no_usage_at_all() {
        let joined = join_directory_to_usage(
            vec![json!({"user_id": "ada", "roles": ["admin"], "disabled": false})],
            None,
        );
        assert_eq!(joined.len(), 1);
        assert_eq!(joined[0]["usage"], serde_json::Value::Null);
        assert_eq!(joined[0]["roles"], json!(["admin"]));
    }
}

// --- console accounts (`crate::admin_accounts`, proposed ADR 0067) -----------------------------

/// The one Set-Cookie writer, so every path that issues or clears the session agrees on its
/// attributes. Root-scoped (ADR 0148): the console's API lives at `/api`, but it still reaches
/// `/ragbits/api/console/reports/triage` and the gated `/ragbits/metrics`, and no narrower path covers
/// both. The agent proxy strips it in both directions (`crate::proxy`), so it never crosses into an
/// agent. `Secure` follows the deployment's own statement of how browsers
/// reach it (`server.public_url`).
fn session_cookie(value: &str, max_age_secs: i64, secure: bool) -> String {
    let secure = if secure { "; Secure" } else { "" };
    format!(
        "{}={value}; HttpOnly; SameSite=Lax; Path=/; Max-Age={max_age_secs}{secure}",
        admin_accounts::SESSION_COOKIE
    )
}

/// An expiry `Set-Cookie` for the `Path=/ragbits` session cookie ADR 0070 issued, from when the
/// console and its API lived under `/ragbits` (ADR 0148).
fn legacy_ragbits_cookie_clear(secure: bool) -> String {
    let secure = if secure { "; Secure" } else { "" };
    format!(
        "{}=; HttpOnly; SameSite=Lax; Path=/ragbits; Max-Age=0{secure}",
        admin_accounts::SESSION_COOKIE
    )
}

/// The one-flow cookie that binds an OIDC state to the browser that began it. Defined in
/// `admin_accounts` beside the session cookie, because `crate::proxy` strips both from the same
/// list — a name defined twice is a name one of the two filters eventually misses.
const OIDC_STATE_COOKIE: &str = admin_accounts::OIDC_STATE_COOKIE;

/// The `Path` the state cookie is set with, and therefore the only path an expiry for it matches.
const OIDC_STATE_PATH: &str = "/api/auth/callback";

/// An expiry `Set-Cookie` for the one-flow OIDC state cookie.
///
/// The server-side single use in `PendingLogins::take` is what actually stops a replay, so this is
/// not what makes the flow safe. It bounds a *planted* state instead: a cookie an agent set on the
/// shared origin otherwise stands for its full `Max-Age` waiting for the operator to follow a
/// callback link, and every terminal outcome of a flow is a chance to take it away.
fn oidc_state_clear(secure: bool) -> String {
    let secure = if secure { "; Secure" } else { "" };
    format!(
        "{OIDC_STATE_COOKIE}=; HttpOnly; SameSite=Lax; Path={OIDC_STATE_PATH}; Max-Age=0{secure}"
    )
}

/// Append a `Set-Cookie` to a response without replacing same-named headers — the reason
/// [`set_session_cookie`] appends rather than using axum's header-tuple form.
fn append_cookie(response: &mut Response, cookie: &str) {
    if let Ok(header) = hyper::header::HeaderValue::from_str(cookie) {
        response.headers_mut().append(hyper::header::SET_COOKIE, header);
    }
}

/// Append the session cookie and the legacy `/ragbits` clear to a response — the one writer every path
/// that issues or clears a session uses (login, logout, and the OIDC callback).
///
/// Appended, never set through axum's header-tuple form: that form REPLACES same-named headers, so
/// the legacy clear would overwrite the session cookie — every login a logout. And the legacy clear
/// must ride *every* issuance, or a browser holding a `Path=/ragbits` cookie ends up with two
/// `ragbits_admin_session` cookies on any `/ragbits` request and trips the duplicate-refusal 400
/// (ADR 0070, ADR 0148).
fn set_session_cookie(
    mut response: Response,
    value: &str,
    max_age_secs: i64,
    secure: bool,
) -> Response {
    for cookie in [session_cookie(value, max_age_secs, secure), legacy_ragbits_cookie_clear(secure)]
    {
        if let Ok(header) = hyper::header::HeaderValue::from_str(&cookie) {
            response.headers_mut().append(hyper::header::SET_COOKIE, header);
        }
    }
    response
}

/// The configured session lifetime (`[server.console_auth] session_ttl_hours`), read once per
/// sign-in so the row it mints and the cookies it sets carry the same one.
async fn session_ttl(state: &AppState) -> std::time::Duration {
    state.config.read().await.server.session_ttl()
}

pub(crate) async fn cookies_secure(state: &AppState) -> bool {
    state
        .config
        .read()
        .await
        .server
        .public_url
        .as_deref()
        .is_some_and(|url| url.starts_with("https://"))
}

#[derive(Deserialize)]
pub struct LoginBody {
    #[serde(alias = "username")]
    subject: String,
    password: String,
}

/// `POST /api/login` — outside `require_admin`, like `/ragbits/cli-auth`: it is how a caller
/// *becomes* authenticated.
///
/// The refusal order is a security property, ported from the project side (ADR 0047): the
/// throttle is checked before any hashing, so the limit also bounds the argon2 work an
/// unauthenticated caller can demand; an absent subject is charged the same work a present one is,
/// so the answer does not differ in timing any more than it does in the body; and "disabled" is
/// only ever said to someone who has already proven the password.
pub async fn login(
    State(state): State<AppState>,
    axum::extract::ConnectInfo(peer): axum::extract::ConnectInfo<std::net::SocketAddr>,
    headers: hyper::HeaderMap,
    Json(body): Json<LoginBody>,
) -> Response {
    const REFUSED: (StatusCode, &str) = (StatusCode::UNAUTHORIZED, "bad credentials\n");
    // Outside `require_admin`, so it carries its own cross-site check: a page that can POST a
    // login can sign the operator into an attacker's account (login CSRF) — same gate, same
    // absent-headers-pass rule that keeps the CLI working.
    if crate::admin_auth::cross_site_forgery(&headers, state.public_url.as_deref()) {
        return (StatusCode::FORBIDDEN, "cross-site request refused\n").into_response();
    }
    // An unusable subject gets the credentials refusal, not a validation error: which strings
    // could be accounts is not an unauthenticated caller's business.
    let Ok(subject) = admin_accounts::valid_subject(&body.subject) else {
        return REFUSED.into_response();
    };
    // Behind an edge the TCP peer is the proxy for everyone, so the per-address window keys on
    // the forwarded hop when — and only when — the peer is trusted to assert one.
    let client =
        crate::admin_auth::throttled_address(&headers, peer.ip(), state.admin_auth.as_ref());
    if !state.console_throttles.allowed(&subject, client) {
        return (StatusCode::TOO_MANY_REQUESTS, "too many failed logins — try again later\n")
            .into_response();
    }
    let account = match admin_accounts::get_account(&state.registry, &subject) {
        Ok(account) => account,
        Err(err) => {
            tracing::error!("cannot read console accounts: {err:#}");
            return (StatusCode::SERVICE_UNAVAILABLE, "console accounts unreadable\n")
                .into_response();
        }
    };
    let credential = match admin_accounts::credential_for_login(&state.registry, &subject) {
        Ok(credential) => credential,
        Err(err) => {
            tracing::error!("cannot read console credentials: {err:#}");
            return (StatusCode::SERVICE_UNAVAILABLE, "console accounts unreadable\n")
                .into_response();
        }
    };
    let (Some(account), Some((hash, must_change_password))) = (account, credential) else {
        let password = body.password;
        let _ =
            tokio::task::spawn_blocking(move || admin_accounts::spend_absent_work(&password)).await;
        state.console_throttles.record_failure(&subject, client);
        return REFUSED.into_response();
    };
    let password = body.password;
    let verified = tokio::task::spawn_blocking(move || {
        admin_accounts::verify_password_blocking(&hash, &password)
    })
    .await
    .unwrap_or(false);
    if !verified {
        state.console_throttles.record_failure(&subject, client);
        return REFUSED.into_response();
    }
    state.console_throttles.clear_subject(&subject);
    if account.disabled {
        return (StatusCode::FORBIDDEN, "this console account is disabled\n").into_response();
    }
    let application =
        match crate::shared_auth::prepare(&state, "password", &password_identity(&account.subject))
            .await
        {
            Ok(profile) => profile,
            Err(_) => {
                return (StatusCode::FORBIDDEN, "application refused sign-in").into_response()
            }
        };
    let account = match apply_login_role(
        &state,
        account,
        application.as_ref().and_then(|profile| profile.console_role.clone()),
    )
    .await
    {
        Ok(account) => account,
        Err("unavailable") => return StatusCode::SERVICE_UNAVAILABLE.into_response(),
        Err(_) => {
            return (StatusCode::FORBIDDEN, "application refused console role").into_response()
        }
    };
    let ttl = session_ttl(&state).await;
    let registry = state.registry.clone();
    let minted = {
        let subject = subject.clone();
        write_off_runtime(move || {
            admin_accounts::new_session(
                &registry,
                &subject,
                admin_accounts::SessionOrigin::Password,
                ttl,
            )
        })
        .await
    };
    let session = match minted {
        Ok(session) => session,
        Err(err) => {
            tracing::error!("cannot mint a console session: {err:#}");
            return (StatusCode::SERVICE_UNAVAILABLE, "console accounts unreadable\n")
                .into_response();
        }
    };
    if crate::shared_auth::save(&state, &session, application).await.is_err() {
        return StatusCode::SERVICE_UNAVAILABLE.into_response();
    }
    tracing::info!(subject = %subject, "console sign-in");
    let secure = cookies_secure(&state).await;
    let response = Json(serde_json::json!({
        "subject": account.subject,
        "display_name": account.display_name,
        "role": account.role,
        "must_change_password": must_change_password,
    }))
    .into_response();
    let max_age = admin_accounts::max_age_secs(ttl);
    let mut response = set_session_cookie(response, &session, max_age, secure);
    crate::shared_auth::cookie(&mut response, &session, max_age, secure);
    response
}

/// `POST /api/logout` — deletes whatever session the cookie names and clears it. Outside
/// `require_admin` on purpose: an expired or must-change session must still be able to sign out.
/// Run a registry write off the async runtime.
///
/// redb commits fsync, so a write on a worker thread parks the whole executor — and this launcher's
/// executor is also proxying every agent request the box serves. `submit_agent` has spelled this
/// rule out since ADR 0014; the console-auth writes were quietly breaking it on every sign-in,
/// sign-out and account edit. A join failure is reported as the write failing, because from the
/// caller's side it did: nothing can say whether the transaction committed.
pub(crate) async fn write_off_runtime<T, F>(write: F) -> anyhow::Result<T>
where
    F: FnOnce() -> anyhow::Result<T> + Send + 'static,
    T: Send + 'static,
{
    tokio::task::spawn_blocking(write)
        .await
        .unwrap_or_else(|err| Err(anyhow::anyhow!("registry write task failed: {err}")))
}

pub async fn logout(State(state): State<AppState>, headers: hyper::HeaderMap) -> Response {
    // Delete every session the request carries, not just one: a browser that tripped the
    // duplicate-cookie 400 (a live session plus a legacy root cookie) recovers by signing out, so
    // logout must reach the real session row rather than skipping the `Duplicate` case — otherwise
    // the live session survives to its TTL and the operator is stuck.
    for session in admin_accounts::cookie_values(&headers, admin_accounts::SESSION_COOKIE)
        .into_iter()
        .chain(admin_accounts::cookie_values(&headers, crate::shared_auth::COOKIE))
    {
        let registry = state.registry.clone();
        if let Err(err) =
            write_off_runtime(move || admin_accounts::delete_session(&registry, &session)).await
        {
            tracing::error!("cannot delete a console session: {err:#}");
            return (StatusCode::SERVICE_UNAVAILABLE, "console accounts unreadable\n")
                .into_response();
        }
    }
    let secure = cookies_secure(&state).await;
    let mut response = set_session_cookie(StatusCode::NO_CONTENT.into_response(), "", 0, secure);
    crate::shared_auth::cookie(&mut response, "", 0, secure);
    response
}

/// `GET /api/session` — what the console's sign-in gate renders from, before it has any
/// credential: whether this cookie is a session, whether password login exists here at all, and
/// which redirect providers this launcher runs. Outside `require_admin` by necessity; answers
/// about *this caller*, never about other accounts.
///
/// Takes no peer address on purpose. Nothing here is decided by where the caller connected from —
/// the loopback shortcut lives in `require_admin`, and reporting it here would be a second place
/// for the same rule to drift.
pub async fn session(State(state): State<AppState>, headers: hyper::HeaderMap) -> Response {
    let accounts_exist = match admin_accounts::accounts_exist(&state.registry) {
        Ok(exist) => exist,
        Err(_) => {
            return (StatusCode::SERVICE_UNAVAILABLE, "console accounts unreadable\n")
                .into_response()
        }
    };
    let base = |authenticated: bool| {
        serde_json::json!({
            "authenticated": authenticated,
            // A credentials form is offered whenever this launcher holds accounts at all.
            "password_login": accounts_exist,
            "setup": setup_token(&headers).is_some_and(|token|
                admin_accounts::owner_setup_valid(&state.registry, &token).unwrap_or(false)),
            // Redirect sign-in providers this launcher runs itself, for a button each. The
            // console renders off this list, never off a flag, so what it offers cannot drift
            // from what the launcher serves.
            "providers": state.console_providers.describe(),
            "edge_configured": state.admin_auth.is_some(),
        })
    };
    match admin_accounts::resolve_cookie(&state.registry, &headers) {
        Ok(admin_accounts::SessionOutcome::Resolved(session)) => {
            let admin_accounts::ResolvedSession { account, must_change_password, permissions } =
                *session;
            let mut permissions = permissions;
            state.withhold(&mut permissions).await;
            let mut payload = base(true);
            payload["subject"] = account.subject.into();
            payload["display_name"] = account.display_name.into();
            payload["role"] = serde_json::json!(account.role);
            // The gate answers off these, so the sign-in screen renders off them too: a console
            // that decided what to offer from the role id alone would be wrong for anyone holding
            // an override.
            payload["permissions"] = serde_json::json!(permissions);
            payload["must_change_password"] = must_change_password.into();
            Json(payload).into_response()
        }
        Ok(_) => Json(base(false)).into_response(),
        Err(err) => {
            tracing::error!("cannot read console accounts: {err:#}");
            (StatusCode::SERVICE_UNAVAILABLE, "console accounts unreadable\n").into_response()
        }
    }
}

#[derive(Deserialize)]
pub struct ChangePasswordBody {
    current_password: String,
    new_password: String,
}

/// `POST /api/password` — a signed-in holder changes their own secret. Inside
/// `require_admin` but outside every role layer, and exempt from the must-change hold: it is the
/// route that satisfies it. Re-verifies the current password, because a session proves the browser
/// signed in once, not that whoever is at the keyboard now knows the secret they are about to
/// replace (ADR 0047).
pub async fn change_own_password(
    State(state): State<AppState>,
    Extension(principal): Extension<crate::admin_auth::AdminPrincipal>,
    axum::extract::ConnectInfo(peer): axum::extract::ConnectInfo<std::net::SocketAddr>,
    headers: hyper::HeaderMap,
    Json(body): Json<ChangePasswordBody>,
) -> Response {
    // Throttled like a login: a stolen session cookie would otherwise allow unlimited full-speed
    // guessing of the current password on an authenticated route, each attempt paying for argon2.
    //
    // Keyed on the same hop `POST /api/login` keys on, and for the same reason: behind an
    // edge the TCP peer is the proxy for every operator, so keying the address window on it would
    // make one operator's failed attempts count against everyone else's.
    let client =
        crate::admin_auth::throttled_address(&headers, peer.ip(), state.admin_auth.as_ref());
    if !state.console_throttles.allowed(&principal.subject, client) {
        return (StatusCode::TOO_MANY_REQUESTS, "too many attempts — try again later\n")
            .into_response();
    }
    let hash = match admin_accounts::credential_for_login(&state.registry, &principal.subject) {
        Ok(Some((hash, _))) => hash,
        // A bootstrap or edge principal has no console credential to change.
        Ok(None) => {
            return (StatusCode::NOT_FOUND, "no console credential for this account\n")
                .into_response()
        }
        // A store we cannot read is a 503 here as everywhere else — never "no credential".
        Err(err) => {
            tracing::error!("cannot read console credentials: {err:#}");
            return (StatusCode::SERVICE_UNAVAILABLE, "console accounts unreadable\n")
                .into_response();
        }
    };
    let current = body.current_password;
    let verified = tokio::task::spawn_blocking(move || {
        admin_accounts::verify_password_blocking(&hash, &current)
    })
    .await
    .unwrap_or(false);
    if !verified {
        state.console_throttles.record_failure(&principal.subject, client);
        return (StatusCode::FORBIDDEN, "the current password is wrong\n").into_response();
    }
    state.console_throttles.clear_subject(&principal.subject);
    if let Err(err) = admin_accounts::validate_password(&body.new_password) {
        return (StatusCode::UNPROCESSABLE_ENTITY, format!("{err:#}\n")).into_response();
    }
    let new_password = body.new_password;
    let new_hash = match tokio::task::spawn_blocking(move || {
        admin_accounts::hash_password_blocking(&new_password)
    })
    .await
    {
        Ok(Ok(hash)) => hash,
        _ => {
            return (StatusCode::INTERNAL_SERVER_ERROR, "cannot hash the password\n")
                .into_response()
        }
    };
    let application = match crate::shared_auth::prepare(
        &state,
        "password",
        &password_identity(&principal.subject),
    )
    .await
    {
        Ok(profile) => profile,
        Err(_) => return StatusCode::SERVICE_UNAVAILABLE.into_response(),
    };
    let registry = state.registry.clone();
    let subject = principal.subject.clone();
    match write_off_runtime(move || {
        admin_accounts::set_password(&registry, &subject, &new_hash, false)
    })
    .await
    {
        Ok(true) => {}
        Ok(false) => {
            return (StatusCode::NOT_FOUND, "no console account for this subject\n").into_response()
        }
        Err(err) => {
            return (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response()
        }
    }
    // `set_password` ends every live session for the subject — that is the point of it, and what
    // makes "her session leaked, reset her password" true. On *this* route the caller is the
    // holder, so ending their session and stopping there signed them out of the screen they were
    // standing on: the seeded admin satisfied the must-change hold and landed straight back at
    // the sign-in form with no explanation. They get a fresh session instead, which is also the
    // right posture on its own — a new session id after a credential change is what keeps a
    // pre-change cookie (a fixated one included) from surviving the change that was meant to
    // invalidate it. A caller with no console session — an edge principal — never reaches here:
    // they have no credential to change and left at the 404 above.
    let ttl = session_ttl(&state).await;
    let registry = state.registry.clone();
    let subject = principal.subject.clone();
    // Password again: the caller just proved they hold the current one, and a replacement session
    // that forgot which door it came through would drop the hold for the *next* forced change.
    match write_off_runtime(move || {
        admin_accounts::new_session(
            &registry,
            &subject,
            admin_accounts::SessionOrigin::Password,
            ttl,
        )
    })
    .await
    {
        Ok(session) => {
            let secure = cookies_secure(&state).await;
            if crate::shared_auth::save(&state, &session, application).await.is_err() {
                return StatusCode::RESET_CONTENT.into_response();
            }
            let max_age = admin_accounts::max_age_secs(ttl);
            let mut response = set_session_cookie(
                StatusCode::NO_CONTENT.into_response(),
                &session,
                max_age,
                secure,
            );
            crate::shared_auth::cookie(&mut response, &session, max_age, secure);
            response
        }
        Err(err) => {
            // The password *did* change. Say so with a status the console can act on rather than
            // a 500 that reads as "nothing happened": signing in again with the new secret works.
            tracing::error!(
                "password changed but the replacement session could not be minted: {err:#}"
            );
            (StatusCode::RESET_CONTENT, "password changed — sign in again\n").into_response()
        }
    }
}

/// `GET /api/admins` — every console account, credential never included.
pub async fn list_admins(State(state): State<AppState>) -> Response {
    let (accounts, default_password_stands) = match (
        admin_accounts::list_accounts(&state.registry),
        admin_accounts::seeded_default_stands(&state.registry),
    ) {
        (Ok(accounts), Ok(stands)) => (accounts, stands),
        (Err(err), _) | (_, Err(err)) => {
            return (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response()
        }
    };
    let subjects: Vec<String> = accounts.iter().map(|account| account.subject.clone()).collect();
    let has_password = match admin_accounts::have_passwords(&state.registry, &subjects) {
        Ok(flags) => flags,
        Err(err) => {
            return (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response()
        }
    };
    let admins: Vec<serde_json::Value> = accounts
        .into_iter()
        .zip(has_password)
        .map(|(account, has_password)| {
            let mut row = serde_json::to_value(&account).unwrap_or_default();
            // Beside the account, not on it: whether a credential exists is the credential
            // table's fact, and baking it into `Account` would put it one `**row` from the wire
            // everywhere else the type is serialized.
            row["has_password"] = serde_json::Value::Bool(has_password);
            row
        })
        .collect();
    Json(serde_json::json!({
        "admins": admins,
        "default_password_stands": default_password_stands,
    }))
    .into_response()
}

/// One project grant riding a console-account creation: relayed verbatim to the project's own
/// `POST /api/auth/admin/users` — the launcher is a courier here, exactly as it is for
/// [`create_agent_user`], and the project's rules (provider served, roles declared) stay the
/// project's.
#[derive(Deserialize)]
pub struct ProjectGrant {
    project: String,
    #[serde(default)]
    instance: Option<String>,
    user: serde_json::Value,
}

#[derive(Deserialize)]
pub struct CreateAdminBody {
    subject: String,
    #[serde(default)]
    display_name: Option<String>,
    /// A role id — the key of a row in `admin/roles`. Checked against the store before the account
    /// is written: an account pointing at a role that does not exist grants nothing at all, which
    /// would read to an operator as "created, with the role I picked".
    role: String,
    #[serde(default)]
    password: Option<String>,
    /// A password an administrator chose is one they know (ADR 0047), so the default is on.
    #[serde(default = "default_true")]
    must_change_password: bool,
    #[serde(default)]
    projects: Vec<ProjectGrant>,
}

fn default_true() -> bool {
    true
}

/// `POST /api/admins` — create a console account, and optionally provision the same address
/// into the project in the same request (one form, two identities — proposed ADR 0067; the
/// project half is ADR 0048's pending grant, claimed at first verified sign-in).
///
/// The grant is a relay with **its own outcome**: a project that is down or refuses does not
/// fail the account creation, it is reported beside it — a two-part write with no
/// transaction across it must say what happened where, not pretend it was atomic.
pub async fn create_admin(
    State(state): State<AppState>,
    Json(body): Json<CreateAdminBody>,
) -> Response {
    let subject = match admin_accounts::valid_subject(&body.subject) {
        Ok(subject) => subject,
        Err(err) => {
            return (StatusCode::UNPROCESSABLE_ENTITY, format!("{err:#}\n")).into_response()
        }
    };
    let credential = match &body.password {
        Some(password) => {
            if let Err(err) = admin_accounts::validate_password(password) {
                return (StatusCode::UNPROCESSABLE_ENTITY, format!("{err:#}\n")).into_response();
            }
            let password = password.clone();
            match tokio::task::spawn_blocking(move || {
                admin_accounts::hash_password_blocking(&password)
            })
            .await
            {
                Ok(Ok(hash)) => Some(hash),
                _ => {
                    return (StatusCode::INTERNAL_SERVER_ERROR, "cannot hash the password\n")
                        .into_response()
                }
            }
        }
        None => None,
    };
    // Before the account is written, and before the argon2 work above is spent on a request that
    // cannot succeed: an account naming a role this launcher does not hold grants nothing at all
    // (`admin_roles::resolve`), and would read to the operator as created with the role they
    // picked.
    let role = match admin_roles::get_role(&state.registry, &body.role) {
        Ok(Some(role)) => role.id,
        // A person with no console role: a project's user, and nothing on the console.
        Ok(None) if body.role.is_empty() => String::new(),
        Ok(None) => {
            return (
                StatusCode::UNPROCESSABLE_ENTITY,
                format!("no console role {:?} — create it first\n", body.role),
            )
                .into_response()
        }
        Err(err) => {
            return (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response()
        }
    };
    let now = chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, true);
    let account = admin_accounts::Account {
        subject: subject.clone(),
        display_name: body.display_name.clone().unwrap_or_else(|| subject.clone()),
        role,
        // Filled in as providers actually link (retired record 0069; current contract: ADR 0233): the operator no longer predicts which
        // one the person will use — any issuer that verifies the address proves them.
        role_source: Some(admin_accounts::RoleSource::Operator),
        identities: Vec::new(),
        claimed_at: None,
        // A new console user holds exactly their role. Exceptions are a deliberate second act
        // (`PUT /api/users/overrides`), never something a create form can slip in.
        overrides: Vec::new(),
        disabled: false,
        created_at: now.clone(),
        updated_at: now,
    };
    let created = {
        let registry = state.registry.clone();
        let account = account.clone();
        let credential = credential.clone();
        let must_change = body.must_change_password;
        write_off_runtime(move || {
            admin_accounts::create_account(
                &registry,
                &account,
                credential.as_deref().map(|hash| (hash, must_change)),
            )
        })
        .await
    };
    match created {
        Ok(true) => {}
        Ok(false) => {
            return (StatusCode::CONFLICT, "that subject already has a console account\n")
                .into_response()
        }
        Err(err) => {
            return (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response()
        }
    }
    tracing::info!(subject = %subject, role = %account.role, "console user created");
    let mut grants = Vec::with_capacity(body.projects.len());
    for grant in &body.projects {
        let outcome = relay_raw(
            &state,
            RelayTarget { project: &grant.project, instance: grant.instance.as_deref() },
            Method::POST,
            "/api/auth/admin/users",
            Some(grant.user.clone()),
            Scope::Admin,
            DIRECTORY_TIMEOUT,
        )
        .await;
        grants.push(match outcome {
            Ok(relayed) => serde_json::json!({
                "project": grant.project,
                "status": relayed.status.as_u16(),
                "instance": relayed.instance,
                "detail": relay_detail(&relayed.bytes, relayed.status),
            }),
            Err(response) => serde_json::json!({
                "project": grant.project,
                "status": response.status().as_u16(),
                "detail": "the project could not be reached",
            }),
        });
    }
    (StatusCode::CREATED, Json(serde_json::json!({ "account": account, "projects": grants })))
        .into_response()
}

/// The project's own refusal text out of a relayed body, for the relayed grant's outcome — the
/// `{detail}` JSON when it is one, a trimmed line otherwise, nothing on success.
fn relay_detail(bytes: &axum::body::Bytes, status: StatusCode) -> Option<String> {
    if status.is_success() {
        return None;
    }
    let text = String::from_utf8_lossy(bytes);
    let detail = serde_json::from_str::<serde_json::Value>(&text)
        .ok()
        .and_then(|value| value.get("detail")?.as_str().map(str::to_owned))
        .unwrap_or_else(|| text.trim().to_owned());
    Some(detail.chars().take(300).collect())
}

/// Refuse a write that would lock the caller out of the console with their own hand.
///
/// Disabling or deleting your own account takes effect on your **very next request** — the session
/// is re-resolved per request, not trusted for its lifetime — so the operator who does it loses the
/// screen they would undo it from, mid-gesture. Every other account is somebody else's to restore;
/// this one is not, and on a launcher with one administrator it is unrecoverable short of the
/// break-glass route (ADR 0036).
///
/// Enforced here rather than only in the console because the console is one client of several: the
/// CLI and any script hold the same session and reach the same route.
///
/// Deliberately *not* extended to a self role change. Demoting yourself is a legitimate act, it is
/// reversible by anyone else who governs, and `WriteOutcome::LastAdmin` already refuses the case
/// where it would leave nobody able to undo it.
///
/// Both sides are canonicalised before comparing: `valid_subject` normalises the body, but an
/// edge-asserted principal carries the identity header verbatim (`AdminPrincipal` is built straight
/// from it), so `Ada@Example.com` there and `ada@example.com` here are the same operator.
pub(crate) fn refuse_self_lockout(
    principal: &crate::admin_auth::AdminPrincipal,
    subject: &str,
    verb: &str,
) -> Option<Response> {
    let caller = admin_accounts::valid_subject(&principal.subject).ok()?;
    if caller != subject {
        return None;
    }
    Some(
        (
            StatusCode::CONFLICT,
            format!(
                "refused: you cannot {verb} your own console account — it would end your session \
                 on your next request. Ask another administrator, or use a different account.\n"
            ),
        )
            .into_response(),
    )
}

#[derive(Deserialize)]
pub struct UpdateAdminBody {
    subject: String,
    #[serde(default)]
    role: Option<String>,
    #[serde(default)]
    disabled: Option<bool>,
    #[serde(default)]
    display_name: Option<String>,
}

/// `PATCH /api/admins` — role, disabled, display name. The subject rides the body, never a
/// path segment: it is usually an address (ADR 0036 set the precedent for subjects on this API).
pub async fn update_admin(
    State(state): State<AppState>,
    Extension(principal): Extension<crate::admin_auth::AdminPrincipal>,
    Json(body): Json<UpdateAdminBody>,
) -> Response {
    let disabling_self = body.disabled == Some(true);
    let update = admin_accounts::AccountUpdate {
        role: body.role,
        role_source: None,
        disabled: body.disabled,
        display_name: body.display_name,
        // Not this route's business: overrides are a list, and a PATCH that could half-replace one
        // is how two operators end up with a set neither chose. `PUT /api/users/overrides`.
        overrides: None,
    };
    // Canonicalised the same way `create` and the password `PUT` canonicalise it. The store keys
    // rows on the normalized address (retired record 0069; current contract: ADR 0233) and does no normalizing of its own, so a subject
    // taken raw from the body meant `Ada@Example.com` 404'd on this route while the same string
    // worked on the one beside it.
    let Ok(subject) = admin_accounts::valid_subject(&body.subject) else {
        return (StatusCode::NOT_FOUND, "no console account for that subject\n").into_response();
    };
    // Only a *disable* is refused. Renaming yourself or changing your own role is fine.
    if disabling_self {
        if let Some(refused) = refuse_self_lockout(&principal, &subject, "disable") {
            return refused;
        }
    }
    let registry = state.registry.clone();
    match write_off_runtime(move || admin_accounts::update_account(&registry, &subject, update))
        .await
    {
        Ok(WriteOutcome::Done(account)) => Json(serde_json::json!(account)).into_response(),
        Ok(WriteOutcome::Missing) => {
            (StatusCode::NOT_FOUND, "no console account for that subject\n").into_response()
        }
        Ok(WriteOutcome::LastAdmin) => (
            StatusCode::CONFLICT,
            "refused: that would leave this launcher with nobody able to manage its console users \
             and roles\n",
        )
            .into_response(),
        Ok(WriteOutcome::NoSuchRole(role)) => (
            StatusCode::UNPROCESSABLE_ENTITY,
            format!("no console role {role:?} — create it first\n"),
        )
            .into_response(),
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response(),
    }
}

/// `DELETE /api/admins` — the account, its credential and its live sessions, together.
pub async fn delete_admin(
    State(state): State<AppState>,
    Extension(principal): Extension<crate::admin_auth::AdminPrincipal>,
    Json(body): Json<SubjectBody>,
) -> Response {
    let Ok(subject) = admin_accounts::valid_subject(&body.subject) else {
        return (StatusCode::NOT_FOUND, "no console account for that subject\n").into_response();
    };
    // The same lock-out as a self-disable, and worse: there is no row left to re-enable.
    if let Some(refused) = refuse_self_lockout(&principal, &subject, "delete") {
        return refused;
    }
    let registry = state.registry.clone();
    let echoed = subject.clone();
    match write_off_runtime(move || admin_accounts::delete_account(&registry, &subject)).await {
        Ok(WriteOutcome::Done(())) => {
            // The canonical form is echoed, not the caller's spelling: it is the row that was
            // actually deleted.
            Json(serde_json::json!({"subject": echoed, "deleted": true})).into_response()
        }
        Ok(WriteOutcome::Missing) => {
            (StatusCode::NOT_FOUND, "no console account for that subject\n").into_response()
        }
        Ok(WriteOutcome::LastAdmin) => (
            StatusCode::CONFLICT,
            "refused: that would leave this launcher with nobody able to manage its console users \
             and roles\n",
        )
            .into_response(),
        Ok(WriteOutcome::NoSuchRole(role)) => (
            StatusCode::UNPROCESSABLE_ENTITY,
            format!("no console role {role:?} — create it first\n"),
        )
            .into_response(),
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response(),
    }
}

#[derive(Deserialize)]
pub struct SetAdminPasswordBody {
    subject: String,
    password: String,
    #[serde(default = "default_true")]
    must_change_password: bool,
}

/// `PUT /api/admins/password` — an admin resets someone's password. Sets
/// `must_change_password` by default: a password an administrator chose is one they know
/// (ADR 0047). Requires the account to exist — creating one is `POST /api/admins`.
pub async fn set_admin_password(
    State(state): State<AppState>,
    Json(body): Json<SetAdminPasswordBody>,
) -> Response {
    if let Err(err) = admin_accounts::validate_password(&body.password) {
        return (StatusCode::UNPROCESSABLE_ENTITY, format!("{err:#}\n")).into_response();
    }
    let password = body.password;
    let hash = match tokio::task::spawn_blocking(move || {
        admin_accounts::hash_password_blocking(&password)
    })
    .await
    {
        Ok(Ok(hash)) => hash,
        _ => {
            return (StatusCode::INTERNAL_SERVER_ERROR, "cannot hash the password\n")
                .into_response()
        }
    };
    let Ok(subject) = admin_accounts::valid_subject(&body.subject) else {
        return (StatusCode::NOT_FOUND, "no console account for that subject\n").into_response();
    };
    let registry = state.registry.clone();
    let must_change = body.must_change_password;
    match write_off_runtime(move || {
        admin_accounts::set_password(&registry, &subject, &hash, must_change)
    })
    .await
    {
        Ok(true) => StatusCode::NO_CONTENT.into_response(),
        Ok(false) => {
            (StatusCode::NOT_FOUND, "no console account for that subject\n").into_response()
        }
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response(),
    }
}

// --- console roles and permissions (ADR 0067) --------------------------------------------------

/// `GET /api/permissions` — the catalogue this binary enforces.
///
/// Server-driven on purpose: the role builder renders whatever arrives here, so a permission added
/// to `crate::admin_permissions` reaches the console without a second edit in TypeScript, and the
/// console can never offer a tick-box for a permission no route checks.
pub async fn list_permissions(State(state): State<AppState>) -> Response {
    let catalogue = match admin_permissions::catalogue(&state).await {
        Ok(catalogue) => catalogue,
        Err(error) => {
            return (StatusCode::SERVICE_UNAVAILABLE, format!("{error:#}\n")).into_response()
        }
    };
    Json(serde_json::json!({
        "permissions": catalogue,
        // Which two a role needs before its holder can restore anyone else — what the console
        // warns about before an operator saves a role edit that would strand the launcher.
        "governing": admin_permissions::GOVERNING,
    }))
    .into_response()
}

/// `GET /api/roles` — every role, with how many console users hold each.
///
/// The counts ride along because the two things the console does with them — warning before an
/// edit and refusing a delete — both need them, and a per-role round trip for a number would be a
/// request per row.
pub async fn list_roles(State(state): State<AppState>) -> Response {
    let roles = match admin_roles::list_roles(&state.registry) {
        Ok(roles) => roles,
        Err(err) => {
            return (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response()
        }
    };
    let accounts = match admin_accounts::list_accounts(&state.registry) {
        Ok(accounts) => accounts,
        Err(err) => {
            return (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response()
        }
    };
    let mut in_use: std::collections::BTreeMap<String, usize> = std::collections::BTreeMap::new();
    for account in &accounts {
        *in_use.entry(account.role.clone()).or_default() += 1;
    }
    Json(serde_json::json!({ "roles": roles, "in_use": in_use })).into_response()
}

/// The shape a role is created or edited with. `grants` is the whole set, never a delta: a role is
/// a set of permissions, and half-applying an edit to one is how a role ends up granting something
/// nobody chose.
#[derive(Deserialize)]
pub struct RoleBody {
    #[serde(default)]
    id: Option<String>,
    #[serde(default)]
    display_name: Option<String>,
    #[serde(default)]
    description: Option<String>,
    #[serde(default)]
    grants: Option<Vec<admin_roles::Grant>>,
}

/// `POST /api/roles` — build a role.
pub async fn create_role(State(state): State<AppState>, Json(body): Json<RoleBody>) -> Response {
    let id = match admin_roles::valid_id(body.id.as_deref().unwrap_or_default()) {
        Ok(id) => id,
        Err(err) => {
            return (StatusCode::UNPROCESSABLE_ENTITY, format!("{err:#}\n")).into_response()
        }
    };
    let catalogue = match admin_permissions::catalogue(&state).await {
        Ok(catalogue) => catalogue,
        Err(error) => {
            return (StatusCode::SERVICE_UNAVAILABLE, format!("{error:#}\n")).into_response()
        }
    };
    let grants = match admin_roles::valid_grants_with_catalogue(
        &body.grants.unwrap_or_default(),
        &catalogue,
    ) {
        Ok(grants) => grants,
        Err(err) => {
            return (StatusCode::UNPROCESSABLE_ENTITY, format!("{err:#}\n")).into_response()
        }
    };
    let named = admin_roles::valid_display_name(&body.display_name.unwrap_or_default(), &id)
        .and_then(|display_name| {
            Ok((
                display_name,
                admin_roles::valid_description(&body.description.unwrap_or_default())?,
            ))
        });
    let (display_name, description) = match named {
        Ok(pair) => pair,
        Err(err) => {
            return (StatusCode::UNPROCESSABLE_ENTITY, format!("{err:#}\n")).into_response()
        }
    };
    let now = chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, true);
    let role = admin_roles::RoleRow {
        display_name,
        description,
        id,
        grants,
        built_in: false,
        edited: false,
        created_at: now.clone(),
        updated_at: now,
    };
    let registry = state.registry.clone();
    match write_off_runtime(move || admin_roles::create_role(&registry, &role)).await {
        Ok(RoleOutcome::Done(role)) => (StatusCode::CREATED, Json(role)).into_response(),
        Ok(RoleOutcome::Exists) => {
            (StatusCode::CONFLICT, "a console role with that id already exists\n").into_response()
        }
        Ok(other) => unexpected_role_outcome(other),
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response(),
    }
}

/// `PATCH /api/roles/{id}` — edit a role. The id rides the path, unlike a console user's
/// subject: it is a validated slug, not an address (ADR 0067).
pub async fn update_role(
    State(state): State<AppState>,
    Path(id): Path<String>,
    Json(body): Json<RoleBody>,
) -> Response {
    let Ok(id) = admin_roles::valid_id(&id) else {
        return (StatusCode::NOT_FOUND, "no console role with that id\n").into_response();
    };
    let catalogue = match admin_permissions::catalogue(&state).await {
        Ok(catalogue) => catalogue,
        Err(error) => {
            return (StatusCode::SERVICE_UNAVAILABLE, format!("{error:#}\n")).into_response()
        }
    };
    let grants = match body
        .grants
        .as_deref()
        .map(|grants| admin_roles::valid_grants_with_catalogue(grants, &catalogue))
        .transpose()
    {
        Ok(grants) => grants,
        Err(err) => {
            return (StatusCode::UNPROCESSABLE_ENTITY, format!("{err:#}\n")).into_response()
        }
    };
    let named = body
        .display_name
        .as_deref()
        .map(|name| admin_roles::valid_display_name(name, &id))
        .transpose()
        .and_then(|display_name| {
            Ok((
                display_name,
                body.description.as_deref().map(admin_roles::valid_description).transpose()?,
            ))
        });
    let (display_name, description) = match named {
        Ok(pair) => pair,
        Err(err) => {
            return (StatusCode::UNPROCESSABLE_ENTITY, format!("{err:#}\n")).into_response()
        }
    };
    let update = admin_roles::RoleUpdate { display_name, description, grants };
    let registry = state.registry.clone();
    match write_off_runtime(move || admin_roles::update_role(&registry, &id, update)).await {
        Ok(RoleOutcome::Done(role)) => Json(role).into_response(),
        Ok(RoleOutcome::Missing) => {
            (StatusCode::NOT_FOUND, "no console role with that id\n").into_response()
        }
        Ok(RoleOutcome::WouldStrand) => (
            StatusCode::CONFLICT,
            "refused: that edit would leave this launcher with nobody able to manage its console \
             users and roles\n",
        )
            .into_response(),
        Ok(other) => unexpected_role_outcome(other),
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response(),
    }
}

/// `DELETE /api/roles/{id}` — refused while anyone holds it, naming who.
pub async fn delete_role(State(state): State<AppState>, Path(id): Path<String>) -> Response {
    let Ok(id) = admin_roles::valid_id(&id) else {
        return (StatusCode::NOT_FOUND, "no console role with that id\n").into_response();
    };
    let registry = state.registry.clone();
    match write_off_runtime(move || admin_roles::delete_role(&registry, &id)).await {
        Ok(RoleOutcome::Deleted) => StatusCode::NO_CONTENT.into_response(),
        Ok(RoleOutcome::Missing) => {
            (StatusCode::NOT_FOUND, "no console role with that id\n").into_response()
        }
        Ok(RoleOutcome::InUse(holders)) => (
            StatusCode::CONFLICT,
            format!(
                "refused: {} still hold this role — move them to another one first\n",
                holders.join(", ")
            ),
        )
            .into_response(),
        Ok(RoleOutcome::WouldStrand) => (
            StatusCode::CONFLICT,
            "refused: deleting that role would leave this launcher with nobody able to manage its \
             console users and roles\n",
        )
            .into_response(),
        Ok(other) => unexpected_role_outcome(other),
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response(),
    }
}

/// An outcome the calling route cannot produce. A 500 rather than a plausible-looking refusal:
/// silently mapping it to a 409 would hide the wiring bug behind a sentence an operator would read
/// as a rule of the system.
fn unexpected_role_outcome(outcome: RoleOutcome) -> Response {
    tracing::error!("a role write answered {outcome:?} on a route that cannot produce it");
    (StatusCode::INTERNAL_SERVER_ERROR, "unexpected role write outcome\n").into_response()
}

/// The body of `PUT /api/users/overrides` — the whole list, always.
#[derive(Deserialize)]
pub struct OverridesBody {
    subject: String,
    #[serde(default)]
    overrides: Vec<admin_roles::Override>,
}

/// `PUT /api/users/overrides` — replace one console user's per-person exceptions.
///
/// A replace rather than an add/remove pair: the set is small, the console edits it as a whole,
/// and two operators patching one entry each cannot interleave into a set neither of them chose.
/// `granted_by` is stamped from the acting principal, never read from the body.
pub async fn set_admin_overrides(
    State(state): State<AppState>,
    Extension(principal): Extension<crate::admin_auth::AdminPrincipal>,
    Json(body): Json<OverridesBody>,
) -> Response {
    let now = chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, true);
    let catalogue = match admin_permissions::catalogue(&state).await {
        Ok(catalogue) => catalogue,
        Err(error) => {
            return (StatusCode::SERVICE_UNAVAILABLE, format!("{error:#}\n")).into_response()
        }
    };
    let overrides = match admin_roles::valid_overrides_with_catalogue(
        &catalogue,
        &body.overrides,
        &principal.subject,
        &now,
    ) {
        Ok(overrides) => overrides,
        Err(err) => {
            return (StatusCode::UNPROCESSABLE_ENTITY, format!("{err:#}\n")).into_response()
        }
    };
    let Ok(subject) = admin_accounts::valid_subject(&body.subject) else {
        return (StatusCode::NOT_FOUND, "no console user for that subject\n").into_response();
    };
    let update = admin_accounts::AccountUpdate { overrides: Some(overrides), ..Default::default() };
    let registry = state.registry.clone();
    match write_off_runtime(move || admin_accounts::update_account(&registry, &subject, update))
        .await
    {
        Ok(WriteOutcome::Done(account)) => Json(serde_json::json!(account)).into_response(),
        Ok(WriteOutcome::Missing) => {
            (StatusCode::NOT_FOUND, "no console user for that subject\n").into_response()
        }
        Ok(WriteOutcome::LastAdmin) => (
            StatusCode::CONFLICT,
            "refused: that would leave this launcher with nobody able to manage its console users \
             and roles\n",
        )
            .into_response(),
        Ok(WriteOutcome::NoSuchRole(role)) => (
            StatusCode::UNPROCESSABLE_ENTITY,
            format!("no console role {role:?} — create it first\n"),
        )
            .into_response(),
        Err(err) => (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response(),
    }
}

// --- redirect sign-in (`crate::console_oidc`, ADR 0068) ----------------------------------------

/// Where the browser lands after a console redirect sign-in, win or lose. An application sign-in
/// lands on `/`, or — when it succeeds — on the `return_to` it began with, which
/// [`crate::console_oidc::safe_return_to`] holds to a same-origin relative path so it cannot be an
/// open redirect.
const CONSOLE_PATH: &str = "/admin/";

/// Land the browser back where its sign-in began — the application (`/`) or the console — with a
/// reason, clearing the one-flow state cookie.
///
/// Every terminal outcome of a sign-in passes through here or through the success path, and both
/// clear it: the flow is over either way, and a state that outlives its flow is only ever useful
/// to whoever planted it.
fn to_landing(query: &str, application: bool, secure: bool) -> Response {
    let landing = if application { "/" } else { CONSOLE_PATH };
    let mut response = axum::response::Redirect::to(&format!("{landing}{query}")).into_response();
    append_cookie(&mut response, &oidc_state_clear(secure));
    clear_setup_cookie(&mut response, secure);
    response
}

/// Send a browser that navigated to another spelling of loopback (`127.0.0.1`, `[::1]`) to the
/// one this launcher publishes ([`crate::config::loopback_origin`]), path and query kept.
///
/// The two spellings are two cookie jars, so a session set on one is missing on the other, and a
/// sign-in begun on one returns on the redirect URI's host without its state cookie. Only
/// navigations move: a page served from the canonical host only ever fetches from it, and the
/// calls from this machine's own processes — an instance reading its configuration, the CLI —
/// keep `127.0.0.1`, the address the launcher binds. A deployment that states a `public_url`
/// owns its host at the edge and is left alone.
pub async fn to_loopback_origin(
    State(state): State<AppState>,
    request: axum::extract::Request,
    next: axum::middleware::Next,
) -> Response {
    let navigation = matches!(*request.method(), hyper::Method::GET | hyper::Method::HEAD)
        && match request.headers().get("sec-fetch-mode").and_then(|value| value.to_str().ok()) {
            Some(mode) => mode == "navigate",
            None => request
                .headers()
                .get(hyper::header::ACCEPT)
                .and_then(|value| value.to_str().ok())
                .is_some_and(|accept| accept.contains("text/html")),
        };
    if navigation {
        if let Some(origin) =
            canonical_loopback(request.headers(), state.public_url.as_deref(), state.server_port)
        {
            let path = request.uri().path_and_query().map_or("/", |path| path.as_str());
            return axum::response::Redirect::temporary(&format!("{origin}{path}")).into_response();
        }
    }
    next.run(request).await
}

/// The loopback origin to move this request to, when it arrived on another spelling of loopback
/// than the one the launcher publishes. `None` when the deployment states a `public_url` — the
/// edge owns the host there — or the host already matches.
fn canonical_loopback(
    headers: &hyper::HeaderMap,
    public_url: Option<&str>,
    port: u16,
) -> Option<String> {
    if public_url.is_some() {
        return None;
    }
    let host = headers.get(hyper::header::HOST)?.to_str().ok()?;
    let name = match host.split_once(']') {
        Some((bracketed, _)) => bracketed.trim_start_matches('['),
        None => host.split(':').next().unwrap_or(host),
    };
    matches!(name, "127.0.0.1" | "::1").then(|| crate::config::loopback_origin(port))
}

#[cfg(test)]
mod return_to_tests {
    use super::{success_landing, SignInQuery, CONSOLE_PATH};
    use crate::console_oidc::ResumedFlow;

    fn query(application: bool, return_to: Option<&str>) -> SignInQuery {
        SignInQuery { application, return_to: return_to.map(str::to_owned) }
    }

    #[test]
    fn only_an_application_sign_in_keeps_a_safe_return_to() {
        let wanted = "/oauth/authorize?request=abc";
        assert_eq!(query(true, Some(wanted)).application_return_to(), Some(wanted));
        assert_eq!(query(false, Some(wanted)).application_return_to(), None);
        assert_eq!(query(true, Some("https://evil.example/")).application_return_to(), None);
        assert_eq!(query(true, None).application_return_to(), None);
    }

    fn flow(application: bool, return_to: Option<&str>) -> ResumedFlow {
        ResumedFlow {
            application,
            return_to: return_to.map(str::to_owned),
            link_session: None,
            verifier: String::new(),
            nonce: String::new(),
        }
    }

    #[test]
    fn a_successful_application_sign_in_lands_on_its_return_to() {
        assert_eq!(
            success_landing(&flow(true, Some("/oauth/authorize?r=1"))),
            "/oauth/authorize?r=1"
        );
        assert_eq!(success_landing(&flow(true, None)), "/");
        assert_eq!(success_landing(&flow(false, Some("/oauth/authorize"))), CONSOLE_PATH);
    }
}

#[cfg(test)]
mod canonical_loopback_tests {
    use super::canonical_loopback;

    fn host(value: &str) -> hyper::HeaderMap {
        let mut headers = hyper::HeaderMap::new();
        headers.insert(hyper::header::HOST, value.parse().unwrap());
        headers
    }

    #[test]
    fn a_loopback_alias_moves_to_the_published_host() {
        for alias in ["127.0.0.1:8000", "127.0.0.1", "[::1]:8000", "[::1]"] {
            assert_eq!(
                canonical_loopback(&host(alias), None, 8000).as_deref(),
                Some("http://localhost:8000"),
                "{alias}"
            );
        }
    }

    #[test]
    fn the_published_host_or_a_public_url_is_left_alone() {
        assert_eq!(canonical_loopback(&host("localhost:8000"), None, 8000), None);
        assert_eq!(canonical_loopback(&host("127.0.0.1:8000"), Some("https://x.test"), 8000), None);
    }
}

/// `GET /api/auth/login/{provider}` — begin a redirect sign-in. Outside `require_admin`: it is
/// how a caller becomes authenticated.
#[derive(Default, Deserialize)]
pub struct SignInQuery {
    #[serde(default)]
    application: bool,
    /// Where a successful application sign-in lands instead of `/` (an MCP client's authorization
    /// page, say). Ignored unless `application` is set and it passes
    /// [`crate::console_oidc::safe_return_to`].
    #[serde(default)]
    return_to: Option<String>,
}

impl SignInQuery {
    /// The vetted `return_to`, for an application sign-in only.
    fn application_return_to(&self) -> Option<&str> {
        if !self.application {
            return None;
        }
        self.return_to.as_deref().and_then(crate::console_oidc::safe_return_to)
    }
}

pub async fn console_login(
    State(state): State<AppState>,
    axum::extract::ConnectInfo(peer): axum::extract::ConnectInfo<std::net::SocketAddr>,
    Path(provider): Path<String>,
    Query(query): Query<SignInQuery>,
    headers: hyper::HeaderMap,
) -> Response {
    let Some(provider) = state.console_providers.by_name(&provider) else {
        return (StatusCode::NOT_FOUND, "no such sign-in provider\n").into_response();
    };
    let public_url = state.config.read().await.server.public_url.clone();
    if provider.is_developer() {
        // No issuer to send the browser to: the developer sign-in is the launcher's own page
        // (ADR 0167), which finishes at `POST /api/auth/developer/sign-in`.
        let path =
            crate::developer_sign_in::page_path(query.application, query.application_return_to());
        return axum::response::Redirect::to(&path).into_response();
    }
    if let Some(missing) = provider.missing() {
        // A provider an operator declared but did not finish: say what it needs rather than
        // failing somewhere inside the issuer round trip.
        return (
            StatusCode::SERVICE_UNAVAILABLE,
            format!("the {} sign-in provider has no {missing} configured\n", provider.name()),
        )
            .into_response();
    }
    // Behind an edge the TCP peer is the proxy for everyone, so the per-address cap keys on the
    // forwarded hop when — and only when — the peer is trusted to assert one. The same keying
    // `POST /api/login` uses, for the same reason.
    let client =
        crate::admin_auth::throttled_address(&headers, peer.ip(), state.admin_auth.as_ref());
    match provider
        .start(
            crate::console_oidc::issuer_client(),
            &state.console_providers.pending,
            public_url.as_deref(),
            state.server_port,
            client,
        )
        .await
    {
        Ok(authorization) => {
            if query.application {
                state
                    .console_providers
                    .pending
                    .for_application(&authorization.state, query.application_return_to());
            }
            // Mirror the state into a cookie so the callback can prove the same browser began
            // this flow (login CSRF). Scoped to the callback path, HttpOnly, and short-lived —
            // it is a one-flow token, not a session.
            let mut response = axum::response::Redirect::to(&authorization.url).into_response();
            let cookie = format!(
                "{OIDC_STATE_COOKIE}={}; HttpOnly; SameSite=Lax; Path=/api/auth/callback; \
                 Max-Age=600{}",
                authorization.state,
                if cookies_secure(&state).await { "; Secure" } else { "" },
            );
            if let Ok(header) = hyper::header::HeaderValue::from_str(&cookie) {
                response.headers_mut().append(hyper::header::SET_COOKIE, header);
            }
            response
        }
        // This caller already has as many sign-ins open as it may. Its own doing, so it is told
        // so — and told with 429, which is the status that means "yours, and it will pass",
        // rather than a 503 that reads as the issuer being down and sends an operator to look at
        // the wrong system.
        Err(crate::console_oidc::StartError::Full(crate::console_oidc::Full::ThisAddress)) => {
            tracing::warn!(
                provider = provider.name(),
                %client,
                "refused a console sign-in: too many already in flight from this address"
            );
            (
                StatusCode::TOO_MANY_REQUESTS,
                "too many sign-ins are already open from here — finish or abandon one, or try \
                 again in a few minutes\n",
            )
                .into_response()
        }
        // The whole map is full: real load rather than one caller, and worth a louder log because
        // no single address can cause it any more.
        Err(crate::console_oidc::StartError::Full(crate::console_oidc::Full::Everyone)) => {
            tracing::error!(provider = provider.name(), "the console sign-in map is full");
            (
                StatusCode::SERVICE_UNAVAILABLE,
                "this launcher has too many sign-ins in flight — try again in a few minutes\n",
            )
                .into_response()
        }
        Err(crate::console_oidc::StartError::Issuer(err)) => {
            // The issuer's problem, not the caller's, and the detail belongs in the log rather
            // than in a browser: it names internal URLs.
            tracing::error!(provider = provider.name(), "starting a console sign-in: {err:#}");
            (StatusCode::SERVICE_UNAVAILABLE, "that sign-in provider is not answering\n")
                .into_response()
        }
    }
}

#[derive(Deserialize)]
pub struct CallbackQuery {
    #[serde(default)]
    code: Option<String>,
    #[serde(default)]
    state: Option<String>,
    #[serde(default)]
    error: Option<String>,
}

/// `GET /api/auth/callback/{provider}` — the issuer sends the browser back here.
///
/// Every refusal lands the browser on the console with a reason it can render, rather than a bare
/// status page: the person is mid-sign-in and needs to know whether to try again or ask an
/// administrator for an account.
pub async fn console_callback(
    State(state): State<AppState>,
    Path(named): Path<String>,
    Query(query): Query<CallbackQuery>,
    headers: hyper::HeaderMap,
) -> Response {
    // Read once, before the first refusal: every exit from here writes cookies, and the flag they
    // all need comes from the same config read.
    let secure = cookies_secure(&state).await;
    // Read before the first refusal, which must land where the flow began; peeked, not consumed,
    // so the checks below still decide whether this state completes anything.
    let application = query
        .state
        .as_deref()
        .is_some_and(|returned| state.console_providers.pending.is_application(returned));
    let linking = query
        .state
        .as_deref()
        .is_some_and(|returned| state.console_providers.pending.is_link(returned));
    let landing = |query: &str, application: bool, secure: bool| {
        if linking {
            let mut response =
                axum::response::Redirect::to("/admin/sign-ins?link=refused").into_response();
            append_cookie(&mut response, &oidc_state_clear(secure));
            response
        } else {
            to_landing(query, application, secure)
        }
    };
    if let Some(error) = query.error {
        tracing::warn!(provider = %named, "the issuer refused a console sign-in: {error}");
        return landing("?signin=issuer_refused", application, secure);
    }
    let (Some(code), Some(returned_state)) = (query.code, query.state) else {
        return landing("?signin=malformed", application, secure);
    };
    // The browser must present the state it was given when this flow began: the pending map
    // proves *a* flow started, the cookie proves *this browser* started it. Without the pairing an
    // attacker can complete their own sign-in and hand the victim the callback URL, landing them
    // in the attacker's account (login CSRF).
    let mirrored = admin_accounts::cookie_values(&headers, OIDC_STATE_COOKIE);
    if !mirrored.iter().any(|value| value == &returned_state) {
        tracing::warn!("a console sign-in callback arrived without its state cookie");
        return landing("?signin=malformed", application, secure);
    }
    // Consumed exactly once, and it names the provider — so a callback cannot be replayed, and
    // cannot be steered at a provider other than the one the flow started with.
    let Some((provider, flow)) = state.console_providers.take_pending(&returned_state) else {
        return landing("?signin=expired", application, secure);
    };
    if provider.name() != named {
        return landing("?signin=malformed", flow.application, secure);
    }
    let public_url = state.config.read().await.server.public_url.clone();
    let identity = match provider
        .complete(
            crate::console_oidc::issuer_client(),
            &code,
            &flow,
            public_url.as_deref(),
            state.server_port,
        )
        .await
    {
        Ok(identity) => identity,
        Err(err) => {
            // The two are told apart on the way out (ADR 0072): an issuer that would not answer is
            // a retry, an identity that did not verify is a client id, a clock, or an attack. The
            // log carries which check failed; the query carries only which kind, because it lands
            // in browser history.
            tracing::error!(provider = provider.name(), "completing a console sign-in: {err}");
            return landing(err.refusal_query(), flow.application, secure);
        }
    };
    if let Some(expected) = &flow.link_session {
        let result =
            crate::identity_links::complete(&state, &headers, expected, provider.name(), &identity)
                .await;
        let outcome = match &result {
            Ok(()) => "linked",
            Err(error) if error.is::<crate::identity_links::PartialLink>() => "partial",
            Err(_) => "refused",
        };
        if let Err(error) = result {
            tracing::warn!("account linking refused: {error:#}");
        }
        let mut response = axum::response::Redirect::to(&format!("/admin/sign-ins?link={outcome}"))
            .into_response();
        append_cookie(&mut response, &oidc_state_clear(secure));
        return response;
    }
    let session = match establish_session(&state, provider.name(), &identity, &headers).await {
        Ok(session) => session,
        Err(refusal) => return landing(&format!("?signin={refusal}"), flow.application, secure),
    };
    // The flow is over, so the state cookie goes with it — the same clear every refusal writes.
    with_session_cookies(
        &state,
        axum::response::Redirect::to(success_landing(&flow)).into_response(),
        &session,
        secure,
    )
    .await
}

/// Where a successful redirect sign-in lands: the console, or for an application sign-in its vetted
/// `return_to` and `/` without one. Only success honours `return_to` — a refusal lands on `/` or the
/// console, where its reason can be rendered.
fn success_landing(flow: &crate::console_oidc::ResumedFlow) -> &str {
    match (flow.application, flow.return_to.as_deref()) {
        (true, Some(return_to)) => return_to,
        (true, None) => "/",
        (false, _) => CONSOLE_PATH,
    }
}

/// Hand a signed-in browser its shared application/console session, clearing the one-flow
/// state and setup cookies. One place, so the
/// redirect callback and the developer sign-in (ADR 0167) cannot drift in what they set.
pub(crate) async fn with_session_cookies(
    state: &AppState,
    response: Response,
    session: &str,
    secure: bool,
) -> Response {
    let max_age = admin_accounts::max_age_secs(session_ttl(state).await);
    let mut response = set_session_cookie(response, session, max_age, secure);
    append_cookie(&mut response, &oidc_state_clear(secure));
    clear_setup_cookie(&mut response, secure);
    crate::shared_auth::cookie(&mut response, session, max_age, secure);
    response
}

/// Provision an account's console role from the application's hook, through the guarded update.
///
/// Only while nobody has decided it (ADR 0222): the first answer is recorded and the hook is not
/// read again, so a console edit survives every later sign-in. `None` is no opinion yet.
async fn apply_login_role(
    state: &AppState,
    mut account: admin_accounts::Account,
    role: Option<String>,
) -> Result<admin_accounts::Account, &'static str> {
    if let Some(role) = role.filter(|_| account.role_source.is_none()) {
        let registry = state.registry.clone();
        let subject = account.subject.clone();
        let update = admin_accounts::AccountUpdate {
            role: Some(role),
            role_source: Some(admin_accounts::RoleSource::Application),
            ..Default::default()
        };
        match write_off_runtime(move || admin_accounts::update_account(&registry, &subject, update))
            .await
        {
            Ok(admin_accounts::WriteOutcome::Done(updated)) => account = updated,
            Ok(admin_accounts::WriteOutcome::LastAdmin) => tracing::warn!(
                subject = %account.subject, "keeping the last governing console role despite the application's login hook"
            ),
            Ok(admin_accounts::WriteOutcome::NoSuchRole(_)) => return Err("application_refused"),
            Ok(_) => return Err("application_refused"),
            Err(error) => {
                tracing::error!("cannot apply the login hook's console role: {error:#}");
                return Err("unavailable");
            }
        }
    }
    Ok(account)
}

/// Everything after an identity is known, for every sign-in that ends at a launcher session: the
/// application's hook (ADR 0144), the owner setup claim, the account the identity resolves to (or
/// is created as), the hook's console role (ADR 0151), the session and its application identity.
///
/// Answers the session id, or the `?signin=` refusal the console renders. Shared by the redirect
/// callback and the developer sign-in (ADR 0167), which differ only in how they learned who this is.
pub(crate) async fn establish_session(
    state: &AppState,
    provider: &str,
    identity: &crate::console_oidc::ExternalIdentity,
    headers: &hyper::HeaderMap,
) -> Result<String, &'static str> {
    let application = match crate::shared_auth::prepare(state, provider, identity).await {
        Ok(profile) => profile,
        Err(err) => {
            tracing::warn!(provider, "the application refused a sign-in: {err:#}");
            return Err("application_refused");
        }
    };
    if let Some(token) = setup_token(headers) {
        if !identity.email_verified {
            return Err("unverified");
        }
        let registry = state.registry.clone();
        let email = identity.email.clone();
        match write_off_runtime(move || {
            admin_accounts::claim_owner(&registry, &token, &email, None)
        })
        .await
        {
            Ok(true) => {}
            Ok(false) => return Err("expired"),
            Err(_) => return Err("unavailable"),
        }
    }
    // ADR 0195: an application's hook role is authoritative whenever it supplies one.
    let hook_role = application.as_ref().and_then(|profile| profile.console_role.clone());
    if let Some(previous) = identity.previous_subject.as_deref() {
        if admin_accounts::rekey_identity(&state.registry, provider, previous, &identity.subject)
            .is_err()
        {
            return Err("unavailable");
        }
    }
    let mut claim = admin_accounts::account_for_claim(
        &state.registry,
        provider,
        &identity.subject,
        &identity.email,
        identity.email_verified,
    );
    if matches!(&claim, Ok(Err(admin_accounts::ClaimRefusal::NoAccount))) && application.is_some() {
        let registry = state.registry.clone();
        let email = identity.email.clone();
        // A role-less account under an existing owner, as before; the hook's role is applied
        // below with the same validation an operator's edit gets. With no owner yet only the hook
        // can supply one, and only a governing role will do.
        let created = if admin_accounts::accounts_exist(&state.registry).unwrap_or(false) {
            let now = admin_accounts::now_rfc3339();
            write_off_runtime(move || {
                admin_accounts::create_account(
                    &registry,
                    &admin_accounts::Account {
                        subject: email.clone(),
                        display_name: email,
                        role: String::new(),
                        role_source: None,
                        identities: Vec::new(),
                        claimed_at: None,
                        overrides: Vec::new(),
                        disabled: false,
                        created_at: now.clone(),
                        updated_at: now,
                    },
                    None,
                )
            })
            .await
        } else if let Some(role) = hook_role.clone() {
            write_off_runtime(move || {
                admin_accounts::create_first_account_from_hook(&registry, &email, &role)
            })
            .await
        } else {
            Ok(false)
        };
        if created.is_err() {
            return Err("unavailable");
        }
        claim = admin_accounts::account_for_claim(
            &state.registry,
            provider,
            &identity.subject,
            &identity.email,
            identity.email_verified,
        );
    }
    let mut account = match claim {
        Ok(Ok(account)) => account,
        Ok(Err(refusal)) => {
            // Logged with the address because an operator debugging "why can't Ada sign in"
            // needs it; never returned in the query, which lands in browser history.
            tracing::warn!(
                provider = provider,
                email = %identity.email,
                "console sign-in refused: {refusal:?}"
            );
            return Err(match refusal {
                admin_accounts::ClaimRefusal::Unverified => "unverified",
                admin_accounts::ClaimRefusal::NoAccount => "no_account",
                admin_accounts::ClaimRefusal::Disabled => "disabled",
                admin_accounts::ClaimRefusal::Ambiguous => "ambiguous",
                admin_accounts::ClaimRefusal::LinkRequired => "link_required",
            });
        }
        Err(err) => {
            tracing::error!("cannot read console accounts: {err:#}");
            return Err("unavailable");
        }
    };
    account = apply_login_role(state, account, hook_role).await?;
    let ttl = session_ttl(state).await;
    let session = {
        let registry = state.registry.clone();
        let subject = account.subject.clone();
        // Stamped `Redirect`: the issuer verified the address, so there is no launcher-set password
        // in this story to force a replacement of. An account provisioned with one and reached this
        // way would otherwise land on the change-password form holding a secret it was never told.
        write_off_runtime(move || {
            admin_accounts::new_session(
                &registry,
                &subject,
                admin_accounts::SessionOrigin::Redirect,
                ttl,
            )
        })
        .await
    };
    let session = match session {
        Ok(session) => session,
        Err(err) => {
            tracing::error!("cannot mint a console session: {err:#}");
            return Err("unavailable");
        }
    };
    if crate::shared_auth::save(state, &session, application).await.is_err() {
        return Err("unavailable");
    }
    // Both, and the address as the issuer asserted it *now*: after a rename the account's subject
    // and the address it was reached by differ, and an incident is reconstructed from what was
    // true at the time. Full rather than masked because the launcher's own log is not the one the
    // console serves — only per-agent files are (`GET /api/agents/{name}/logs`).
    tracing::info!(
        subject = %account.subject,
        address = %identity.email,
        provider = provider,
        "console sign-in"
    );
    Ok(session)
}

#[cfg(test)]
mod cookie_tests {
    use super::{legacy_ragbits_cookie_clear, set_session_cookie};
    use crate::admin_accounts::SESSION_COOKIE;
    use axum::http::{header::SET_COOKIE, StatusCode};
    use axum::response::IntoResponse;

    /// The three routes that name an existing account by subject must canonicalise it the one way
    /// the store keys rows (retired record 0069; current contract: ADR 0233), or an operator pasting `Ada@Example.com` gets a 404 from
    /// two of them and a success from the third. They take only `State` and `Json`, so this drives
    /// the real handlers rather than asserting on a helper they might stop calling.
    #[tokio::test]
    async fn update_delete_and_set_password_all_canonicalise_the_subject() {
        use axum::extract::State;
        use axum::Json;

        let state = crate::admin_auth::test_state();
        let now = chrono::Utc::now().to_rfc3339();
        crate::admin_accounts::create_account(
            &state.registry,
            &crate::admin_accounts::Account {
                subject: "ada@example.com".into(),
                display_name: "Ada".into(),
                role: "admin".into(),
                role_source: None,
                identities: Vec::new(),
                claimed_at: None,
                overrides: Vec::new(),
                disabled: false,
                created_at: now.clone(),
                updated_at: now,
            },
            None,
        )
        .unwrap();
        // A second admin, so disabling the first is not refused as "the last enabled admin".
        let now = chrono::Utc::now().to_rfc3339();
        crate::admin_accounts::create_account(
            &state.registry,
            &crate::admin_accounts::Account {
                subject: "grace@example.com".into(),
                display_name: "Grace".into(),
                role: "admin".into(),
                role_source: None,
                identities: Vec::new(),
                claimed_at: None,
                overrides: Vec::new(),
                disabled: false,
                created_at: now.clone(),
                updated_at: now,
            },
            None,
        )
        .unwrap();

        // The spelling an operator pastes out of a directory: mixed case, stray space.
        let typed = "  Ada@Example.COM ";

        let updated = super::update_admin(
            State(state.clone()),
            caller("grace@example.com"),
            Json(
                serde_json::from_value(serde_json::json!({"subject": typed, "disabled": true}))
                    .unwrap(),
            ),
        )
        .await;
        assert_eq!(updated.status(), StatusCode::OK, "update reached the row");

        let set = super::set_admin_password(
            State(state.clone()),
            Json(
                serde_json::from_value(
                    serde_json::json!({"subject": typed, "password": "a-long-enough-secret"}),
                )
                .unwrap(),
            ),
        )
        .await;
        assert_eq!(set.status(), StatusCode::NO_CONTENT, "the password PUT reached the row");

        let deleted = super::delete_admin(
            State(state.clone()),
            caller("grace@example.com"),
            Json(serde_json::from_value(serde_json::json!({"subject": typed})).unwrap()),
        )
        .await;
        assert_eq!(deleted.status(), StatusCode::OK, "delete reached the row");
        assert!(
            crate::admin_accounts::get_account(&state.registry, "ada@example.com")
                .unwrap()
                .is_none(),
            "and it is the canonical row that went, not a near-miss beside it"
        );
    }

    /// A configured lifetime reaches both cookies a sign-in sets — the console's and, under shared
    /// sign-in, `ragbits_session` — so neither outlives nor undercuts the session row.
    #[tokio::test]
    async fn sign_in_cookies_carry_the_configured_session_lifetime() {
        use axum::extract::{ConnectInfo, State};
        use axum::Json;

        let state = crate::admin_auth::test_state();
        {
            let mut config = state.config.write().await;
            config.project =
                toml::from_str::<crate::config::Config>("[project]\nname = 'app'\npath = '.'\n")
                    .unwrap()
                    .project;
            config.server.console_auth = Some(crate::config::ConsoleAuthConfig {
                allowed_domains: vec![],
                providers: vec![],
                session_ttl_hours: Some(720),
            });
        }
        let now = chrono::Utc::now().to_rfc3339();
        let hash = crate::admin_accounts::hash_password_blocking("a fine password").unwrap();
        crate::admin_accounts::create_account(
            &state.registry,
            &crate::admin_accounts::Account {
                subject: "ada@example.com".into(),
                display_name: "Ada".into(),
                role: "admin".into(),
                role_source: None,
                identities: Vec::new(),
                claimed_at: None,
                overrides: Vec::new(),
                disabled: false,
                created_at: now.clone(),
                updated_at: now,
            },
            Some((&hash, false)),
        )
        .unwrap();

        let response = super::login(
            State(state),
            ConnectInfo(std::net::SocketAddr::from(([127, 0, 0, 1], 4444))),
            hyper::HeaderMap::new(),
            Json(super::LoginBody {
                subject: "ada@example.com".into(),
                password: "a fine password".into(),
            }),
        )
        .await;

        assert_eq!(response.status(), StatusCode::OK);
        let cookies: Vec<String> = response
            .headers()
            .get_all(SET_COOKIE)
            .iter()
            .map(|value| value.to_str().unwrap().to_owned())
            .collect();
        for name in [SESSION_COOKIE, crate::shared_auth::COOKIE] {
            let cookie = cookies
                .iter()
                .find(|cookie| cookie.starts_with(&format!("{name}=")))
                .unwrap_or_else(|| panic!("no {name} cookie in {cookies:?}"));
            assert!(cookie.contains("Max-Age=2592000"), "{cookie}");
        }
    }

    /// The principal a handler sees, as the auth layer inserts it.
    fn caller(subject: &str) -> axum::extract::Extension<crate::admin_auth::AdminPrincipal> {
        axum::extract::Extension(crate::admin_auth::AdminPrincipal {
            subject: subject.into(),
            display_name: subject.into(),
            role: "admin".into(),
            permissions: crate::admin_roles::Permissions::all(),
        })
    }

    /// Two accounts, both governing, so nothing here is refused as "the last administrator" — the
    /// refusal under test has to be the self-lockout one and not that.
    fn two_admins() -> crate::server::AppState {
        let state = crate::admin_auth::test_state();
        for subject in ["ada@example.com", "grace@example.com"] {
            let now = chrono::Utc::now().to_rfc3339();
            crate::admin_accounts::create_account(
                &state.registry,
                &crate::admin_accounts::Account {
                    subject: subject.into(),
                    display_name: subject.into(),
                    role: "admin".into(),
                    role_source: None,
                    identities: Vec::new(),
                    claimed_at: None,
                    overrides: Vec::new(),
                    disabled: false,
                    created_at: now.clone(),
                    updated_at: now,
                },
                None,
            )
            .unwrap();
        }
        state
    }

    /// Disabling yourself ends your own session on the next request, from the screen you would
    /// undo it on. The console greys the switch, but the console is one client of several.
    #[tokio::test]
    async fn an_operator_cannot_disable_or_delete_their_own_account() {
        use axum::extract::State;
        use axum::Json;

        let state = two_admins();

        let disabled = super::update_admin(
            State(state.clone()),
            caller("ada@example.com"),
            Json(
                serde_json::from_value(
                    serde_json::json!({"subject": "ada@example.com", "disabled": true}),
                )
                .unwrap(),
            ),
        )
        .await;
        assert_eq!(disabled.status(), StatusCode::CONFLICT, "refused, not applied");
        assert!(
            !crate::admin_accounts::get_account(&state.registry, "ada@example.com")
                .unwrap()
                .unwrap()
                .disabled,
            "and the row is untouched — a refusal that half-wrote would be worse than none"
        );

        let deleted = super::delete_admin(
            State(state.clone()),
            caller("ada@example.com"),
            Json(
                serde_json::from_value(serde_json::json!({"subject": "ada@example.com"})).unwrap(),
            ),
        )
        .await;
        assert_eq!(deleted.status(), StatusCode::CONFLICT);
        assert!(
            crate::admin_accounts::get_account(&state.registry, "ada@example.com")
                .unwrap()
                .is_some(),
            "the account is still there"
        );
    }

    /// The edge plugin builds a principal straight from the identity header, unnormalised, so the
    /// two sides of the comparison have to be canonicalised or the guard is bypassed by casing.
    #[tokio::test]
    async fn the_self_check_survives_a_differently_spelled_caller() {
        use axum::extract::State;
        use axum::Json;

        let state = two_admins();
        let refused = super::update_admin(
            State(state.clone()),
            caller("  Ada@Example.COM "),
            Json(
                serde_json::from_value(
                    serde_json::json!({"subject": "ada@example.com", "disabled": true}),
                )
                .unwrap(),
            ),
        )
        .await;
        assert_eq!(refused.status(), StatusCode::CONFLICT);
    }

    /// The guard is about *your own* account and nothing else: disabling a colleague, and changing
    /// your own role, both still work.
    #[tokio::test]
    async fn it_refuses_only_the_operators_own_disable() {
        use axum::extract::State;
        use axum::Json;

        let state = two_admins();

        let other = super::update_admin(
            State(state.clone()),
            caller("grace@example.com"),
            Json(
                serde_json::from_value(
                    serde_json::json!({"subject": "ada@example.com", "disabled": true}),
                )
                .unwrap(),
            ),
        )
        .await;
        assert_eq!(
            other.status(),
            StatusCode::OK,
            "somebody else's account is still theirs to disable"
        );

        // Re-enabling *yourself* is not a lock-out, so it is not refused either.
        let reenable = super::update_admin(
            State(state.clone()),
            caller("ada@example.com"),
            Json(
                serde_json::from_value(
                    serde_json::json!({"subject": "ada@example.com", "disabled": false}),
                )
                .unwrap(),
            ),
        )
        .await;
        assert_eq!(reenable.status(), StatusCode::OK);

        let renamed = super::update_admin(
            State(state.clone()),
            caller("grace@example.com"),
            Json(
                serde_json::from_value(
                    serde_json::json!({"subject": "grace@example.com", "display_name": "Grace H"}),
                )
                .unwrap(),
            ),
        )
        .await;
        assert_eq!(renamed.status(), StatusCode::OK, "and your own profile is still yours to edit");
    }

    /// ADR 0148: every path that issues a session must also clear the `Path=/ragbits` cookie
    /// ADR 0070 issued, or an upgraded browser carries two `ragbits_admin_session` cookies and trips
    /// the duplicate-refusal 400 on its next `/ragbits` request. `set_session_cookie` is the one writer, so this
    /// guards login, logout and the OIDC callback at once.
    #[test]
    fn every_session_issuance_also_clears_the_legacy_cookie() {
        let response =
            set_session_cookie(StatusCode::OK.into_response(), "the-session", 86400, true);
        let cookies: Vec<&str> = response
            .headers()
            .get_all(SET_COOKIE)
            .iter()
            .map(|value| value.to_str().unwrap())
            .collect();

        assert_eq!(cookies.len(), 2, "session + legacy clear, appended not replaced");
        let session = cookies.iter().find(|c| c.contains("the-session")).unwrap();
        assert!(
            session.contains("Path=/;"),
            "the real cookie reaches /admin and /api, so it is root-scoped"
        );
        assert!(session.contains("Secure"));
        let legacy = cookies.iter().find(|c| c.contains("Path=/ragbits;")).unwrap();
        assert!(
            legacy.contains(&format!("{SESSION_COOKIE}=;")),
            "the legacy clear is an empty value at Path=/ragbits"
        );
        assert!(legacy.contains("Max-Age=0"));
    }

    /// ADR 0148: the setup link is opened at `/ragbits/setup`, but every route that reads its cookie is
    /// under `/api` — scoped anywhere else, the browser never sends it back and the first owner
    /// can never be created.
    #[tokio::test]
    async fn the_setup_link_scopes_its_cookie_to_the_api() {
        use axum::extract::{Query, State};

        let state = crate::admin_auth::test_state();
        let token = crate::admin_accounts::owner_setup_token(&state.registry).unwrap().unwrap();
        let response = super::setup_link(State(state), Query(super::SetupQuery { token })).await;

        let cookie = response
            .headers()
            .get_all(SET_COOKIE)
            .iter()
            .filter_map(|value| value.to_str().ok())
            .find(|value| value.starts_with(crate::admin_accounts::SETUP_COOKIE))
            .expect("the setup link sets its cookie");
        assert!(cookie.contains("Path=/api;"), "{cookie}");
    }

    #[test]
    fn the_legacy_clear_is_a_ragbits_scoped_expiry() {
        let clear = legacy_ragbits_cookie_clear(false);
        assert!(clear.starts_with(&format!("{SESSION_COOKIE}=;")));
        assert!(clear.contains("Path=/ragbits;") && clear.contains("Max-Age=0"));
        assert!(!clear.contains("Secure"));
    }
}

#[cfg(test)]
mod annotation_tests {
    use axum::extract::{Path, State};
    use axum::http::StatusCode;
    use axum::response::Response;
    use axum::Json;

    /// `test_state` builds an `AppState` on `Config::default()`, whose project map is empty — so
    /// every route that asks `known_project` answers 404 until a test registers one. Spelled out
    /// because nothing else in this file needs it, and the 404 reads like a bug otherwise.
    async fn state_with_project(name: &str) -> crate::server::AppState {
        let state = crate::admin_auth::test_state();
        state.config.write().await.set_project(name.to_string(), record());
        state
    }

    fn record() -> crate::config::ProjectRecord {
        crate::config::ProjectRecord {
            config: serde_json::Value::Null,
            path: std::path::PathBuf::from("/tmp/x"),
            framework: "pydantic_ai".into(),
            command: vec!["true".into()],
            port: 8101,
            socket: None,
            autostart: true,
            env_file: None,
            env: Default::default(),
            revisions: Vec::new(),
            withhold_conversations: false,
        }
    }

    fn caller(subject: &str) -> axum::extract::Extension<crate::admin_auth::AdminPrincipal> {
        axum::extract::Extension(crate::admin_auth::AdminPrincipal {
            subject: subject.into(),
            display_name: subject.into(),
            role: "admin".into(),
            permissions: crate::admin_roles::Permissions::all(),
        })
    }

    async fn body_of(response: Response) -> serde_json::Value {
        let bytes = axum::body::to_bytes(response.into_body(), usize::MAX).await.unwrap();
        serde_json::from_slice(&bytes).unwrap()
    }

    fn dimension(name: &str, prompt: &str) -> serde_json::Value {
        serde_json::json!({"name": name, "labels": ["happy", "upset"], "prompt": prompt})
    }

    fn body(value: serde_json::Value) -> Json<super::AnnotationsBody> {
        Json(serde_json::from_value(value).unwrap())
    }

    #[tokio::test]
    async fn an_unconfigured_project_reads_as_an_empty_document() {
        let state = state_with_project("shop").await;

        let response = super::agent_annotations(State(state), Path("shop".into())).await;

        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(
            body_of(response).await,
            serde_json::json!({"revision": 0, "updated_at": "", "updated_by": "", "dimensions": []})
        );
    }

    #[tokio::test]
    async fn an_unregistered_project_has_no_dimensions_to_read_or_write() {
        let state = crate::admin_auth::test_state();

        let read = super::agent_annotations(State(state.clone()), Path("ghost".into())).await;
        let written = super::save_agent_annotations(
            State(state),
            caller("ada@example.com"),
            Path("ghost".into()),
            body(serde_json::json!({"revision": 0, "dimensions": []})),
        )
        .await;

        assert_eq!(read.status(), StatusCode::NOT_FOUND);
        assert_eq!(written.status(), StatusCode::NOT_FOUND);
    }

    #[tokio::test]
    async fn a_saved_document_comes_back_stamped_with_who_wrote_it() {
        let state = state_with_project("shop").await;

        let saved = super::save_agent_annotations(
            State(state.clone()),
            caller("ada@example.com"),
            Path("shop".into()),
            body(serde_json::json!({"revision": 0, "dimensions": [dimension("mood", "pick one")]})),
        )
        .await;

        assert_eq!(saved.status(), StatusCode::OK);
        let document = body_of(saved).await;
        assert_eq!(document["revision"], 1);
        assert_eq!(
            document["updated_by"], "ada@example.com",
            "stamped from the session, never the body"
        );
        assert_eq!(document["dimensions"][0]["version"], "1");

        let read = super::agent_annotations(State(state), Path("shop".into())).await;
        assert_eq!(body_of(read).await, document);
    }

    /// The console's whole recovery from a concurrent edit is to show what the other writer saved,
    /// so the refusal carries the current document rather than only a sentence.
    #[tokio::test]
    async fn a_stale_write_is_refused_with_the_document_that_won() {
        let state = state_with_project("shop").await;
        super::save_agent_annotations(
            State(state.clone()),
            caller("ada@example.com"),
            Path("shop".into()),
            body(serde_json::json!({"revision": 0, "dimensions": [dimension("mood", "pick one")]})),
        )
        .await;

        let response = super::save_agent_annotations(
            State(state),
            caller("grace@example.com"),
            Path("shop".into()),
            body(serde_json::json!({"revision": 0, "dimensions": [dimension("topic", "pick a topic")]})),
        )
        .await;

        assert_eq!(response.status(), StatusCode::CONFLICT);
        let refusal = body_of(response).await;
        assert!(refusal["detail"].as_str().unwrap().contains("someone else"));
        assert_eq!(refusal["current"]["dimensions"][0]["name"], "mood");
    }

    /// The whole-document write means an empty array deletes everything; a body that forgot the
    /// key must not be read as that array. Asserted at the extractor: `Json<AnnotationsBody>` refuses
    /// it before the handler runs, which is the 422 the route answers with.
    #[test]
    fn a_body_without_the_dimensions_key_is_refused_rather_than_read_as_empty() {
        let missing =
            serde_json::from_value::<super::AnnotationsBody>(serde_json::json!({"revision": 0}));
        assert!(missing.is_err(), "an omitted array is not an empty one");
        let present = serde_json::from_value::<super::AnnotationsBody>(
            serde_json::json!({"revision": 0, "dimensions": []}),
        );
        assert!(present.is_ok(), "an explicit empty array is the deletion it says it is");
    }

    #[tokio::test]
    async fn a_malformed_dimension_is_refused_with_the_sentence_the_operator_reads() {
        let state = state_with_project("shop").await;

        let response = super::save_agent_annotations(
            State(state),
            caller("ada@example.com"),
            Path("shop".into()),
            body(serde_json::json!({
                "revision": 0,
                "dimensions": [{"name": "mood", "labels": ["only"], "prompt": "pick one"}],
            })),
        )
        .await;

        assert_eq!(response.status(), StatusCode::UNPROCESSABLE_ENTITY);
        assert!(body_of(response).await["detail"]
            .as_str()
            .unwrap()
            .contains("between 2 and 64 labels"));
    }
}

// Business dashboards use a fixed route vocabulary, never an operator-supplied upstream URL.
fn path_segment(value: &str) -> String {
    value
        .bytes()
        .map(|byte| {
            if byte.is_ascii_alphanumeric() || byte == b'-' || byte == b'_' {
                (byte as char).to_string()
            } else {
                format!("%{byte:02X}")
            }
        })
        .collect()
}

pub async fn workflow_list(State(state): State<AppState>, Path(name): Path<String>) -> Response {
    let path = "/api/console/workflows".to_string();
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        &path,
        None,
        Scope::WorkflowsRead,
        std::time::Duration::from_secs(30),
    )
    .await
}

pub async fn workflow_timeseries(
    State(state): State<AppState>,
    Path(name): Path<String>,
    RawQuery(query): RawQuery,
) -> Response {
    let mut path = "/api/console/workflows/timeseries".to_string();
    if let Some(query) = query {
        path.push('?');
        path.push_str(&query);
    }
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        &path,
        None,
        Scope::WorkflowsRead,
        std::time::Duration::from_secs(30),
    )
    .await
}

pub async fn workflow_config(
    State(state): State<AppState>,
    Path((name, id)): Path<(String, String)>,
) -> Response {
    if !is_relayable_user_id(&id) {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    let id = path_segment(&id);
    let path = format!("/api/console/workflows/{id}/config");
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        &path,
        None,
        Scope::WorkflowsRead,
        std::time::Duration::from_secs(30),
    )
    .await
}

pub async fn workflow_save(
    State(state): State<AppState>,
    Path((name, id)): Path<(String, String)>,
    Json(body): Json<serde_json::Value>,
) -> Response {
    if !is_relayable_user_id(&id) {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    let id = path_segment(&id);
    let path = format!("/api/console/workflows/{id}/config");
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::PUT,
        &path,
        Some(body),
        Scope::WorkflowsManage,
        std::time::Duration::from_secs(30),
    )
    .await
}

pub async fn workflow_enable(
    State(state): State<AppState>,
    Path((name, id)): Path<(String, String)>,
    Json(body): Json<serde_json::Value>,
) -> Response {
    if !is_relayable_user_id(&id) {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    let id = path_segment(&id);
    let path = format!("/api/console/workflows/{id}/enabled");
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::PUT,
        &path,
        Some(body),
        Scope::WorkflowsManage,
        std::time::Duration::from_secs(30),
    )
    .await
}

pub async fn workflow_run(
    State(state): State<AppState>,
    Path((name, id)): Path<(String, String)>,
    Json(body): Json<serde_json::Value>,
) -> Response {
    if !is_relayable_user_id(&id) {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    let id = path_segment(&id);
    let path = format!("/api/console/workflows/{id}/run");
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::POST,
        &path,
        Some(body),
        Scope::WorkflowsRun,
        std::time::Duration::from_secs(660),
    )
    .await
}

pub async fn workflow_runs(
    State(state): State<AppState>,
    Path((name, id)): Path<(String, String)>,
    RawQuery(query): RawQuery,
) -> Response {
    if !is_relayable_user_id(&id) {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    let id = path_segment(&id);
    let mut path = format!("/api/console/workflows/{id}/runs");
    if let Some(query) = query {
        path.push('?');
        path.push_str(&query);
    }
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        &path,
        None,
        Scope::WorkflowsRead,
        std::time::Duration::from_secs(30),
    )
    .await
}

/// One run's status, for a background workflow the console polls until it is terminal
/// (`rb2-workflows`). Read scope: polling observes, it starts nothing.
pub async fn workflow_run_status(
    State(state): State<AppState>,
    Path((name, id, run)): Path<(String, String, String)>,
) -> Response {
    if !is_relayable_user_id(&id) || !is_relayable_user_id(&run) {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    let path = format!("/api/console/workflows/{}/runs/{}", path_segment(&id), path_segment(&run));
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        &path,
        None,
        Scope::WorkflowsRead,
        std::time::Duration::from_secs(30),
    )
    .await
}

/// Cancel one run. Run scope, like starting one: stopping a workflow is operating it. The project
/// answers 409 for a workflow whose adapter cannot cancel, so the console only offers it when the
/// descriptor advertises it. No body is relayed.
pub async fn workflow_run_cancel(
    State(state): State<AppState>,
    Path((name, id, run)): Path<(String, String, String)>,
) -> Response {
    if !is_relayable_user_id(&id) || !is_relayable_user_id(&run) {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    let path =
        format!("/api/console/workflows/{}/runs/{}/cancel", path_segment(&id), path_segment(&run));
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::POST,
        &path,
        None,
        Scope::WorkflowsRun,
        std::time::Duration::from_secs(60),
    )
    .await
}

// --- simulations ---------------------------------------------------------------------------------
//
// A project's simulations (`ragbits.simulations.v1`, the `simulations` extension) are relayed on five
// fixed routes and nothing else: the launcher never forwards an operator-chosen path, query or
// header to them. Every call is signed for the answering instance with a simulations scope, the
// route gate has already checked the operator's permission for the project in the path, and a run
// body is re-serialized from the typed contract shape, so a field the contract does not name — a
// key, a token, an upstream URL — is refused here rather than carried to the project.
//
// The bounds below are the launcher's outer fence. The project validates the same body again with
// its own, possibly tighter, limits; what the launcher guarantees is that an oversized or
// malformed body never costs the project a signed call.

/// Starting, listing, reading and cancelling a run are all bookkeeping on the project: a run is
/// executed in the background and the start answers `202` before any turn is taken.
const SIMULATIONS_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(30);
/// The largest run body the launcher reads. Twenty tasks of maximal text fit well inside it.
pub const SIMULATION_BODY_LIMIT: usize = 256 * 1024;
const SIMULATION_MAX_TURNS: u32 = 30;
const SIMULATION_MAX_TASKS: usize = 20;
const SIMULATION_MAX_TARGET_ID: usize = 128;
const SIMULATION_MAX_NAME: usize = 200;
const SIMULATION_MAX_TEXT: usize = 4_000;
const SIMULATION_MAX_RUNS_LIMIT: u32 = 100;

/// `POST /runs`, exactly as the contract states it. `deny_unknown_fields` at every level is what
/// keeps anything but these fields — a credential included — from crossing to the project.
#[derive(Debug, Deserialize, serde::Serialize)]
#[serde(deny_unknown_fields)]
pub struct SimulationRunBody {
    target_id: String,
    scenario: SimulationScenario,
    max_turns: u32,
    /// The recorded run this one repeats; the project checks the body matches it. Relayed only
    /// when present, so a plain start is byte-for-byte what it was.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    rerun_of: Option<String>,
}

#[derive(Debug, Deserialize, serde::Serialize)]
#[serde(deny_unknown_fields)]
struct SimulationScenario {
    name: String,
    persona: String,
    tasks: Vec<SimulationTask>,
}

/// An empty `expected` is structurally valid and relayed as such: whether a task with nothing to
/// check can pass is the project's checker's decision (it cannot), not a shape error.
#[derive(Debug, Deserialize, serde::Serialize)]
#[serde(deny_unknown_fields)]
struct SimulationTask {
    goal: String,
    expected: String,
}

/// `GET /runs?limit=N` — the only query the list relays.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SimulationRunsQuery {
    limit: Option<u32>,
}

impl SimulationRunBody {
    /// The sentence an operator reads for the first bound the body breaks, or `None` when it fits.
    fn violation(&self) -> Option<&'static str> {
        let target = &self.target_id;
        if target.len() > SIMULATION_MAX_TARGET_ID || !is_relayable_user_id(target) {
            return Some("target_id must be 1-128 characters of letters, digits and '_-.@+'");
        }
        if !(1..=SIMULATION_MAX_TURNS).contains(&self.max_turns) {
            return Some("max_turns must be between 1 and 30");
        }
        if self.rerun_of.as_deref().is_some_and(|run| !is_simulation_run_id(run)) {
            return Some("rerun_of must be a run id: 32 lowercase hex digits");
        }
        let scenario = &self.scenario;
        if scenario.name.trim().is_empty() || scenario.name.chars().count() > SIMULATION_MAX_NAME {
            return Some("scenario.name must be 1-200 characters");
        }
        if scenario.persona.chars().count() > SIMULATION_MAX_TEXT {
            return Some("scenario.persona must be at most 4000 characters");
        }
        if scenario.tasks.is_empty() || scenario.tasks.len() > SIMULATION_MAX_TASKS {
            return Some("scenario.tasks must hold between 1 and 20 tasks");
        }
        let too_long = |text: &str| text.chars().count() > SIMULATION_MAX_TEXT;
        if scenario.tasks.iter().any(|task| too_long(&task.goal) || too_long(&task.expected)) {
            return Some("a task's goal and expected must each be at most 4000 characters");
        }
        None
    }
}

/// A run id as the project mints it: 32 lowercase hex digits, and nothing a path could be steered by.
fn is_simulation_run_id(id: &str) -> bool {
    id.len() == 32 && id.bytes().all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
}

fn simulation_refusal(detail: &str) -> Response {
    (StatusCode::UNPROCESSABLE_ENTITY, Json(serde_json::json!({"detail": detail}))).into_response()
}

/// The project's simulation targets and limits. Read scope.
pub async fn simulations_describe(
    State(state): State<AppState>,
    Path(name): Path<String>,
) -> Response {
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        "/api/console/simulations",
        None,
        Scope::SimulationsRead,
        SIMULATIONS_TIMEOUT,
    )
    .await
}

/// Recent runs, newest first. Read scope; only `limit` is relayed, rebuilt from its parsed value.
pub async fn simulation_runs(
    State(state): State<AppState>,
    Path(name): Path<String>,
    Query(query): Query<SimulationRunsQuery>,
) -> Response {
    let mut path = "/api/console/simulations/runs".to_string();
    if let Some(limit) = query.limit {
        if !(1..=SIMULATION_MAX_RUNS_LIMIT).contains(&limit) {
            return simulation_refusal("limit must be between 1 and 100");
        }
        path.push_str(&format!("?limit={limit}"));
    }
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        &path,
        None,
        Scope::SimulationsRead,
        SIMULATIONS_TIMEOUT,
    )
    .await
}

/// Start a run. Run scope: it spends the project's model budget against a test target.
pub async fn simulation_start(
    State(state): State<AppState>,
    Path(name): Path<String>,
    Json(body): Json<SimulationRunBody>,
) -> Response {
    if let Some(detail) = body.violation() {
        return simulation_refusal(detail);
    }
    let Ok(body) = serde_json::to_value(&body) else {
        return StatusCode::INTERNAL_SERVER_ERROR.into_response();
    };
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::POST,
        "/api/console/simulations/runs",
        Some(body),
        Scope::SimulationsRun,
        SIMULATIONS_TIMEOUT,
    )
    .await
}

/// One run with its turns, polled by the console until it is terminal. Read scope.
pub async fn simulation_run_status(
    State(state): State<AppState>,
    Path((name, run)): Path<(String, String)>,
) -> Response {
    if !is_simulation_run_id(&run) {
        return simulation_refusal("a run id is 32 lowercase hex digits");
    }
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        &format!("/api/console/simulations/runs/{run}"),
        None,
        Scope::SimulationsRead,
        SIMULATIONS_TIMEOUT,
    )
    .await
}

/// Cancel one run. Run scope, like starting one: stopping a run changes it. No body is relayed.
pub async fn simulation_run_cancel(
    State(state): State<AppState>,
    Path((name, run)): Path<(String, String)>,
) -> Response {
    if !is_simulation_run_id(&run) {
        return simulation_refusal("a run id is 32 lowercase hex digits");
    }
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::POST,
        &format!("/api/console/simulations/runs/{run}/cancel"),
        None,
        Scope::SimulationsRun,
        SIMULATIONS_TIMEOUT,
    )
    .await
}

#[cfg(test)]
mod simulation_tests {
    use super::{is_simulation_run_id, SimulationRunBody};

    fn run_body() -> serde_json::Value {
        serde_json::json!({
            "target_id": "support-bot",
            "scenario": {
                "name": "refund",
                "persona": "An impatient customer.",
                "tasks": [{"goal": "Ask for a refund", "expected": "refund"}],
            },
            "max_turns": 5,
        })
    }

    fn parsed(value: serde_json::Value) -> Result<SimulationRunBody, serde_json::Error> {
        serde_json::from_value(value)
    }

    #[test]
    fn a_contract_body_is_relayed_as_exactly_the_contract_fields() {
        let body = parsed(run_body()).unwrap();
        assert_eq!(body.violation(), None);
        assert_eq!(serde_json::to_value(&body).unwrap(), run_body());
    }

    /// Nothing the contract does not name crosses to the project, at any level of the body.
    #[test]
    fn an_unknown_field_is_refused_rather_than_forwarded() {
        let mut top = run_body();
        top["api_key"] = "sk-secret".into();
        let mut scenario = run_body();
        scenario["scenario"]["authorization"] = "Bearer x".into();
        let mut task = run_body();
        task["scenario"]["tasks"][0]["token"] = "x".into();
        for body in [top, scenario, task] {
            assert!(parsed(body).is_err());
        }
    }

    #[test]
    fn a_rerun_names_a_run_id_and_is_relayed_only_when_present() {
        let mut rerun = run_body();
        rerun["rerun_of"] = "a".repeat(32).into();
        let body = parsed(rerun.clone()).unwrap();
        assert_eq!(body.violation(), None);
        assert_eq!(serde_json::to_value(&body).unwrap(), rerun);
        for bad in ["../runs", "A".repeat(32).as_str(), "a".repeat(33).as_str(), ""] {
            let mut body = run_body();
            body["rerun_of"] = bad.into();
            assert!(
                parsed(body).unwrap().violation().is_some(),
                "rerun_of {bad:?} should be refused"
            );
        }
        let mut null = run_body();
        null["rerun_of"] = serde_json::Value::Null;
        assert_eq!(serde_json::to_value(parsed(null).unwrap()).unwrap(), run_body());
    }

    #[test]
    fn max_turns_is_bounded_to_one_through_thirty() {
        for (turns, fits) in [(0, false), (1, true), (30, true), (31, false)] {
            let mut body = run_body();
            body["max_turns"] = turns.into();
            assert_eq!(parsed(body).unwrap().violation().is_none(), fits, "max_turns {turns}");
        }
        for turns in [serde_json::json!(-1), serde_json::json!(2.5), serde_json::json!("5")] {
            let mut body = run_body();
            body["max_turns"] = turns;
            assert!(parsed(body).is_err());
        }
    }

    #[test]
    fn texts_task_counts_and_target_ids_are_bounded() {
        let long = "x".repeat(4_001);
        let task = serde_json::json!({"goal": "g", "expected": "e"});
        let cases: Vec<(&str, serde_json::Value)> = vec![
            ("/target_id", "".into()),
            ("/target_id", "../admin".into()),
            ("/target_id", "a/b".into()),
            ("/target_id", "t".repeat(129).into()),
            ("/scenario/name", " ".into()),
            ("/scenario/name", "n".repeat(201).into()),
            ("/scenario/persona", long.clone().into()),
            ("/scenario/tasks", serde_json::json!([])),
            ("/scenario/tasks", serde_json::Value::Array(vec![task; 21])),
            ("/scenario/tasks/0/goal", long.clone().into()),
            ("/scenario/tasks/0/expected", long.into()),
        ];
        for (pointer, value) in cases {
            let mut body = run_body();
            *body.pointer_mut(pointer).unwrap() = value;
            assert!(parsed(body).unwrap().violation().is_some(), "{pointer} should be refused");
        }
    }

    /// A missing `expected` is a shape error; an empty one is the checker's to fail, not ours.
    #[test]
    fn expected_must_be_present_but_may_be_empty() {
        let mut missing = run_body();
        missing["scenario"]["tasks"][0].as_object_mut().unwrap().remove("expected");
        assert!(parsed(missing).is_err());
        let mut empty = run_body();
        empty["scenario"]["tasks"][0]["expected"] = "".into();
        assert_eq!(parsed(empty).unwrap().violation(), None);
    }

    #[test]
    fn a_run_id_is_exactly_thirty_two_lowercase_hex_digits() {
        assert!(is_simulation_run_id("0123456789abcdef0123456789abcdef"));
        for id in [
            "",
            "0123456789abcdef0123456789abcde",
            "0123456789abcdef0123456789abcdef0",
            "0123456789ABCDEF0123456789ABCDEF",
            "0123456789abcdef0123456789abcdeg",
            "0123456789abcdef/123456789abcdef",
            "..",
        ] {
            assert!(!is_simulation_run_id(id), "{id:?}");
        }
    }
}

/// A project's runtime feature flags, relayed (ADR 0166).
///
/// The application decides which of its extensions sit behind a flag; the console lists them and
/// switches one, through the project's launcher-only `/api/console/features` routes. The extension
/// id rides in the path: ragbits spells every id `[a-z][a-z0-9_]*` (ADR 0020), so it is a path
/// segment by its own grammar, and anything else is refused here before a token is minted. Who
/// switched it is stamped from the operator's session — the browser's body carries only `enabled`.
const FEATURES_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(15);

/// An extension id as ragbits spells one (`rb2.core.extension.EXTENSION_ID_RE`).
fn is_extension_id(id: &str) -> bool {
    let mut bytes = id.bytes();
    id.len() <= 64
        && matches!(bytes.next(), Some(b'a'..=b'z'))
        && bytes.all(|byte| matches!(byte, b'a'..=b'z' | b'0'..=b'9' | b'_'))
}

/// What the console sends to switch one flag. Only `enabled`: an `updated_by` in the browser's
/// body would be a claim about who is asking, and the session already answers that.
#[derive(Debug, Deserialize)]
pub struct FeatureSwitchBody {
    pub enabled: bool,
}

/// The body relayed to the project: the operator's choice, stamped with the operator.
fn feature_switch_body(principal: &AdminPrincipal, body: &FeatureSwitchBody) -> serde_json::Value {
    serde_json::json!({"enabled": body.enabled, "updated_by": principal.subject})
}

pub async fn project_features(State(state): State<AppState>, Path(name): Path<String>) -> Response {
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        "/api/console/features",
        None,
        Scope::FeaturesRead,
        FEATURES_TIMEOUT,
    )
    .await
}

pub async fn project_feature_switch(
    State(state): State<AppState>,
    Extension(principal): Extension<AdminPrincipal>,
    Path((name, id)): Path<(String, String)>,
    Json(body): Json<FeatureSwitchBody>,
) -> Response {
    if !is_extension_id(&id) {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::PUT,
        &format!("/api/console/features/{id}"),
        Some(feature_switch_body(&principal, &body)),
        Scope::FeaturesManage,
        FEATURES_TIMEOUT,
    )
    .await
}

#[cfg(test)]
mod feature_flag_tests {
    use super::{feature_switch_body, is_extension_id, FeatureSwitchBody};
    use crate::admin_auth::AdminPrincipal;

    #[test]
    fn only_an_extension_id_reaches_the_path() {
        for id in ["memory", "web_search", "a1"] {
            assert!(is_extension_id(id), "{id} is an extension id");
        }
        for id in ["", "Memory", "1memory", "mem-ory", "../admin", "mem%2Fory", &"a".repeat(65)] {
            assert!(!is_extension_id(id), "{id:?} must be refused");
        }
    }

    #[test]
    fn the_switch_is_stamped_with_the_operator_not_the_browser() {
        let principal = AdminPrincipal {
            subject: "ada@example.com".into(),
            display_name: "Ada".into(),
            role: "manager".into(),
            permissions: crate::admin_roles::Permissions::all(),
        };
        let body: FeatureSwitchBody =
            serde_json::from_value(serde_json::json!({"enabled": false, "updated_by": "mallory"}))
                .unwrap();
        assert_eq!(
            feature_switch_body(&principal, &body),
            serde_json::json!({"enabled": false, "updated_by": "ada@example.com"})
        );
    }
}

/// A project's app config, relayed (ADR 0279).
///
/// The application declares its values in one class (`rb2.AppConfig`) and marks which an operator
/// may change; the console lists them and sets or resets one through the project's launcher-only
/// `/api/console/config` routes. The field's path rides in the path: a field name is
/// `[A-Za-z][A-Za-z0-9_]{0,63}`, behind the names of up to three groups it sits in
/// (`limits.turns_per_hour`), so anything else is refused here before a token is minted.
/// Who changed it is stamped from the operator's session — the browser's body carries only the value.
const CONFIG_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(15);

/// The largest value the console may send; the project validates it against the field's type.
pub const CONFIG_BODY_LIMIT: usize = 64 * 1024;

/// A field's path as `rb2.AppConfig` addresses one (`rb2.core.app_config.FIELD_PATH_RE`).
fn is_config_field(path: &str) -> bool {
    let segments: Vec<&str> = path.split('.').collect();
    segments.len() <= 4
        && segments.iter().all(|name| {
            let mut bytes = name.bytes();
            name.len() <= 64
                && matches!(bytes.next(), Some(b'a'..=b'z' | b'A'..=b'Z'))
                && bytes.all(|byte| byte.is_ascii_alphanumeric() || byte == b'_')
        })
}

/// What the console sends to set one value. Only `value`: an `updated_by` in the browser's body would
/// be a claim about who is asking, and the session already answers that.
#[derive(Debug, Deserialize)]
pub struct ConfigValueBody {
    pub value: serde_json::Value,
}

/// The body relayed to the project: the operator's value, stamped with the operator.
fn config_value_body(principal: &AdminPrincipal, body: ConfigValueBody) -> serde_json::Value {
    serde_json::json!({"value": body.value, "updated_by": principal.subject})
}

pub async fn project_config(State(state): State<AppState>, Path(name): Path<String>) -> Response {
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        "/api/console/config",
        None,
        Scope::ConfigRead,
        CONFIG_TIMEOUT,
    )
    .await
}

pub async fn project_config_set(
    State(state): State<AppState>,
    Extension(principal): Extension<AdminPrincipal>,
    Path((name, field)): Path<(String, String)>,
    Json(body): Json<ConfigValueBody>,
) -> Response {
    if !is_config_field(&field) {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::PUT,
        &format!("/api/console/config/{field}"),
        Some(config_value_body(&principal, body)),
        Scope::ConfigManage,
        CONFIG_TIMEOUT,
    )
    .await
}

pub async fn project_config_reset(
    State(state): State<AppState>,
    Path((name, field)): Path<(String, String)>,
) -> Response {
    if !is_config_field(&field) {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::DELETE,
        &format!("/api/console/config/{field}"),
        None,
        Scope::ConfigManage,
        CONFIG_TIMEOUT,
    )
    .await
}

#[cfg(test)]
mod app_config_tests {
    use super::{config_value_body, is_config_field, ConfigValueBody};
    use crate::admin_auth::AdminPrincipal;

    #[test]
    fn only_a_config_field_path_reaches_the_path() {
        for name in [
            "welcome_title",
            "OPENAI_MODEL",
            "a1",
            &"a".repeat(64),
            "limits.turns_per_hour",
            "landing.copy.title",
            "a.b.c.d",
        ] {
            assert!(is_config_field(name), "{name} is a field path");
        }
        for name in [
            "",
            "_private",
            "1st",
            "welcome-title",
            "../admin",
            "..",
            "limits.",
            ".limits",
            "limits..turns",
            "limits._hidden",
            "a.b.c.d.e",
            "a%2Fb",
            "é",
            &"a".repeat(65),
        ] {
            assert!(!is_config_field(name), "{name:?} must be refused");
        }
    }

    #[test]
    fn the_value_is_stamped_with_the_operator_not_the_browser() {
        let principal = AdminPrincipal {
            subject: "ada@example.com".into(),
            display_name: "Ada".into(),
            role: "manager".into(),
            permissions: crate::admin_roles::Permissions::all(),
        };
        let body: ConfigValueBody = serde_json::from_value(
            serde_json::json!({"value": {"nested": [1, 2]}, "updated_by": "mallory"}),
        )
        .unwrap();
        assert_eq!(
            config_value_body(&principal, body),
            serde_json::json!({"value": {"nested": [1, 2]}, "updated_by": "ada@example.com"})
        );
    }
}

/// A project's declared tools, relayed (ADR 0169).
///
/// The application declares its tools (`rb2.declare_tool`) and hands them to `rb2.tool_console`;
/// the console lists the declarations and calls one through the project's launcher-only
/// `/api/console/tools` routes. The tool name rides in the path: a declaration's name is
/// `[A-Za-z0-9_-]{1,64}` by its own grammar, so anything else is refused here before a token is
/// minted. The browser sends only the arguments; who is calling is stamped from the operator's
/// session, and the project binds the tool for that operator.
const TOOLS_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(15);

/// A call runs the tool for real — a search, a sub-agent, a document build — so it may take a while.
const TOOL_CALL_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(300);

/// The largest call body the console may send; the project bounds the same body again.
pub const TOOL_CALL_BODY_LIMIT: usize = 256 * 1024;

/// A tool name as `rb2.declare_tool` accepts one.
fn is_tool_name(name: &str) -> bool {
    (1..=64).contains(&name.len())
        && name.bytes().all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-'))
}

/// What the console sends to call one tool: its arguments, a JSON object the tool's declaration
/// validates. No `invoked_by` — that would be a claim about who is asking, and the session answers it.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ToolCallBody {
    #[serde(default)]
    arguments: serde_json::Map<String, serde_json::Value>,
}

/// The body relayed to the project: the operator's arguments, stamped with the operator.
fn tool_call_body(principal: &AdminPrincipal, body: ToolCallBody) -> serde_json::Value {
    serde_json::json!({"arguments": body.arguments, "invoked_by": principal.subject})
}

pub async fn project_tools(State(state): State<AppState>, Path(name): Path<String>) -> Response {
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        "/api/console/tools",
        None,
        Scope::ToolsRead,
        TOOLS_TIMEOUT,
    )
    .await
}

pub async fn project_tool_call(
    State(state): State<AppState>,
    Extension(principal): Extension<AdminPrincipal>,
    Path((name, tool)): Path<(String, String)>,
    Json(body): Json<ToolCallBody>,
) -> Response {
    if !is_tool_name(&tool) {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::POST,
        &format!("/api/console/tools/{tool}/call"),
        Some(tool_call_body(&principal, body)),
        Scope::ToolsRun,
        TOOL_CALL_TIMEOUT,
    )
    .await
}

/// A project's registered sub-agents, relayed — the tools relay (ADR 0169) for sub-agents.
///
/// The application registers a sub-agent (`app.subagent(...)`); the console lists the
/// registrations and runs one through the project's launcher-only `/api/console/subagents` routes.
/// The sub-agent name rides in the path and has a tool name's grammar, `[A-Za-z0-9_-]{1,64}`, so
/// anything else is refused here before a token is minted. The browser sends only the input; who
/// is running it is stamped from the operator's session.
const SUBAGENTS_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(15);

/// A run drives the sub-agent's model and tools to its structured output, so it may take a while.
const SUBAGENT_RUN_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(300);

/// A streamed run (ADR 0252) answers its head as soon as its input is validated.
const SUBAGENT_STREAM_ANSWER: std::time::Duration = std::time::Duration::from_secs(30);

/// The longest a streamed run is relayed. The operator watches it the whole time and can stop it;
/// past this the launcher ends the stream with an `interrupted` frame and the project cancels the run.
pub const SUBAGENT_STREAM_LIMIT: std::time::Duration = std::time::Duration::from_secs(900);

/// The largest run body the console may send; the project bounds the same body again.
pub const SUBAGENT_RUN_BODY_LIMIT: usize = 256 * 1024;

/// What the console sends to run one sub-agent: its input, which the sub-agent's input type
/// validates. No `invoked_by` — that would be a claim about who is asking, and the session answers it.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SubagentRunBody {
    input: serde_json::Value,
}

/// The body relayed to the project: the operator's input, stamped with the operator.
fn subagent_run_body(principal: &AdminPrincipal, body: SubagentRunBody) -> serde_json::Value {
    serde_json::json!({"input": body.input, "invoked_by": principal.subject})
}

pub async fn project_subagents(
    State(state): State<AppState>,
    Path(name): Path<String>,
) -> Response {
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        "/api/console/subagents",
        None,
        Scope::SubagentsRead,
        SUBAGENTS_TIMEOUT,
    )
    .await
}

pub async fn project_subagent_run(
    State(state): State<AppState>,
    Extension(principal): Extension<AdminPrincipal>,
    Path((name, subagent)): Path<(String, String)>,
    Json(body): Json<SubagentRunBody>,
) -> Response {
    if !is_tool_name(&subagent) {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::POST,
        &format!("/api/console/subagents/{subagent}/run"),
        Some(subagent_run_body(&principal, body)),
        Scope::SubagentsRun,
        SUBAGENT_RUN_TIMEOUT,
    )
    .await
}

/// Run one sub-agent and stream its run as it happens (ADR 0252): the same input, scope and stamped
/// operator as [`project_subagent_run`], answered as the project's SSE frames — one per inner event,
/// then the result — instead of one body at the end.
pub async fn project_subagent_stream(
    State(state): State<AppState>,
    Extension(principal): Extension<AdminPrincipal>,
    Path((name, subagent)): Path<(String, String)>,
    Json(body): Json<SubagentRunBody>,
) -> Response {
    if !is_tool_name(&subagent) {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    relay_stream(
        &state,
        RelayTarget { project: &name, instance: None },
        &format!("/api/console/subagents/{subagent}/stream"),
        subagent_run_body(&principal, body),
        Scope::SubagentsRun,
        SUBAGENT_STREAM_ANSWER,
        SUBAGENT_STREAM_LIMIT,
    )
    .await
}

/// The channels a project added, relayed (ADR 0181): each as it describes itself — what it is
/// configured with, the URLs and files another system must be given, and what is wrong with it.
pub async fn project_channels(State(state): State<AppState>, Path(name): Path<String>) -> Response {
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        "/api/console/channels",
        None,
        Scope::ChannelsRead,
        TOOLS_TIMEOUT,
    )
    .await
}

/// What the console sends for one channel action (ADR 0198): the action, the location it is about and
/// its arguments. No `by` — the operator is the session's answer, stamped by [`channel_action_body`].
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ChannelActionBody {
    name: String,
    #[serde(default)]
    location: Option<String>,
    #[serde(default)]
    arguments: serde_json::Map<String, serde_json::Value>,
}

/// The body relayed to the project: the operator's action, stamped with the operator.
fn channel_action_body(principal: &AdminPrincipal, body: ChannelActionBody) -> serde_json::Value {
    serde_json::json!({
        "name": body.name,
        "location": body.location,
        "arguments": body.arguments,
        "by": principal.subject,
    })
}

/// What a channel action needs beyond `channels.manage`, read off the fields it would change.
///
/// A service account holds roles and scopes like anyone's, so changing them is the same authority
/// the project's Users page (`roles`) and Scopes page (`direct_scopes`, `denied_scopes`) need —
/// `channels.manage` alone operates a channel's reach (enable, disable, connections) but never mints
/// access. Naming a `service_account` counts as a roles change: assigning a location to an account
/// gives everyone there what that account holds (ADR 0220). Keyed on the argument names, not on the
/// action's, so no channel can grant either under another name; the retired `scopes` field counts as
/// a scope change too.
fn channel_action_needs(body: &ChannelActionBody) -> Vec<&'static str> {
    let changes = |field: &str| body.arguments.contains_key(field);
    let mut needs = Vec::new();
    if changes("roles") || changes("service_account") {
        needs.push(admin_permissions::PROJECT_USERS_MANAGE);
    }
    if changes("direct_scopes") || changes("denied_scopes") || changes("scopes") {
        needs.push(admin_permissions::PROJECT_SCOPES_MANAGE);
    }
    needs
}

/// One operator action on a channel's administration, relayed (ADR 0198) — enable a shared location,
/// change what it holds, bind a connection to it. The channel answers or refuses with a sentence.
/// Changing a location's roles or scopes also needs the project's users or scopes permission
/// ([`channel_action_needs`]).
pub async fn project_channel_action(
    State(state): State<AppState>,
    Extension(principal): Extension<AdminPrincipal>,
    Path((name, channel)): Path<(String, String)>,
    Json(body): Json<ChannelActionBody>,
) -> Response {
    if !is_tool_name(&channel) || !is_tool_name(&body.name) {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    if let Some(missing) = channel_action_needs(&body)
        .into_iter()
        .find(|permission| !principal.permissions.allows(permission))
    {
        return (
            StatusCode::FORBIDDEN,
            format!(
                "this needs the {missing:?} permission for {name:?}, and {} does not hold it \
                 there\n",
                principal.subject
            ),
        )
            .into_response();
    }
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::POST,
        &format!("/api/console/channels/{channel}/actions"),
        Some(channel_action_body(&principal, body)),
        Scope::ChannelsManage,
        TOOLS_TIMEOUT,
    )
    .await
}

/// Which page of a location's records the console asks for (ADR 0209).
#[derive(Debug, Deserialize, Default)]
#[serde(deny_unknown_fields)]
pub struct LocationPageQuery {
    #[serde(default)]
    offset: usize,
    #[serde(default)]
    limit: Option<usize>,
    #[serde(default)]
    search: Option<String>,
}

/// The most rows one place read asks for, the project's own cap.
const LOCATION_PAGE_MAX: usize = 100;

/// The relayed query: only the paging this route takes, clamped, the search percent-encoded.
fn location_page_query(query: &LocationPageQuery, with_search: bool) -> String {
    let limit = query.limit.unwrap_or(25).clamp(1, LOCATION_PAGE_MAX);
    let mut pairs = format!("offset={}&limit={limit}", query.offset);
    if with_search {
        if let Some(search) = query.search.as_deref().filter(|search| !search.is_empty()) {
            let search: String = search.chars().take(200).collect();
            pairs.push_str("&search=");
            pairs.push_str(&percent_encode_query(&search));
        }
    }
    pairs
}

fn percent_encode_query(value: &str) -> String {
    value
        .bytes()
        .map(|byte| match byte {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                (byte as char).to_string()
            }
            other => format!("%{other:02X}"),
        })
        .collect()
}

/// A location read needs, beyond its route's own gate, `channels.read` on the same project: the location
/// is reached through the channel's administration, which that permission opens (ADR 0209).
fn location_read_refused(principal: &AdminPrincipal, project: &str) -> Option<Response> {
    (!principal.permissions.allows(admin_permissions::CHANNELS_READ)).then(|| {
        (
            StatusCode::FORBIDDEN,
            format!(
                "this needs the {:?} permission for {project:?} as well, and {} does not hold it \
                 there\n",
                admin_permissions::CHANNELS_READ,
                principal.subject
            ),
        )
            .into_response()
    })
}

/// A path segment the location reads relay: a channel or location id, never anything to steer the path.
fn is_location_segment(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 64
        && value.bytes().all(|byte| byte.is_ascii_alphanumeric() || byte == b'_' || byte == b'-')
}

/// A shared location's conversation index (ADR 0209), gated on `conversations.read` (the route's
/// layer) and `channels.read` here. The rows link to the conversation viewer, which serves the
/// transcript under its own gate.
pub async fn project_location_conversations(
    State(state): State<AppState>,
    Extension(principal): Extension<AdminPrincipal>,
    Path((name, channel, location)): Path<(String, String, String)>,
    Query(query): Query<LocationPageQuery>,
) -> Response {
    if !is_location_segment(&channel) || !is_location_segment(&location) {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    if let Some(refused) = location_read_refused(&principal, &name) {
        return refused;
    }
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        &format!(
            "/api/console/channels/{channel}/locations/{location}/conversations?{}",
            location_page_query(&query, false)
        ),
        None,
        Scope::ChannelsConversations,
        TOOLS_TIMEOUT,
    )
    .await
}

/// What a shared location remembers (ADR 0209), gated on `channels.memory.read` and `channels.read`.
pub async fn project_location_memory(
    State(state): State<AppState>,
    Extension(principal): Extension<AdminPrincipal>,
    Path((name, channel, location)): Path<(String, String, String)>,
    Query(query): Query<LocationPageQuery>,
) -> Response {
    if !is_location_segment(&channel) || !is_location_segment(&location) {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    if let Some(refused) = location_read_refused(&principal, &name) {
        return refused;
    }
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        &format!(
            "/api/console/channels/{channel}/locations/{location}/memory?{}",
            location_page_query(&query, true)
        ),
        None,
        Scope::ChannelsMemoryRead,
        TOOLS_TIMEOUT,
    )
    .await
}

/// Which memory entry to forget; the operator is the session's answer, stamped on the relay.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ForgetLocationMemoryBody {
    memory_id: String,
}

/// Forget one entry of a shared location's memory (ADR 0209), gated on `channels.memory.manage` and
/// `channels.read`, stamped with the operator.
pub async fn project_forget_location_memory(
    State(state): State<AppState>,
    Extension(principal): Extension<AdminPrincipal>,
    Path((name, channel, location)): Path<(String, String, String)>,
    Json(body): Json<ForgetLocationMemoryBody>,
) -> Response {
    if !is_location_segment(&channel)
        || !is_location_segment(&location)
        || !is_location_segment(&body.memory_id)
    {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    if let Some(refused) = location_read_refused(&principal, &name) {
        return refused;
    }
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::POST,
        &format!("/api/console/channels/{channel}/locations/{location}/memory/forget"),
        Some(serde_json::json!({"memory_id": body.memory_id, "by": principal.subject})),
        Scope::ChannelsMemoryManage,
        TOOLS_TIMEOUT,
    )
    .await
}

#[cfg(test)]
mod location_read_tests {
    use super::{
        is_location_segment, location_page_query, location_read_refused, ForgetLocationMemoryBody,
        LocationPageQuery,
    };
    use crate::admin_auth::AdminPrincipal;
    use crate::admin_permissions::{CHANNELS_MANAGE, CHANNELS_MEMORY_MANAGE, CHANNELS_READ};
    use crate::admin_roles::Permissions;

    fn holding(permissions: &[&str]) -> AdminPrincipal {
        let allow: Vec<_> = permissions
            .iter()
            .map(|permission| serde_json::json!({"permission": permission}))
            .collect();
        AdminPrincipal {
            subject: "ada@example.com".into(),
            display_name: "Ada".into(),
            role: "custom".into(),
            permissions: serde_json::from_value::<Permissions>(
                serde_json::json!({ "allow": allow }),
            )
            .unwrap(),
        }
    }

    #[test]
    fn a_location_read_also_needs_channels_read() {
        assert!(location_read_refused(&holding(&[CHANNELS_MEMORY_MANAGE]), "travel").is_some());
        assert!(location_read_refused(&holding(&[CHANNELS_READ]), "travel").is_none());
    }

    #[test]
    fn managing_a_location_does_not_open_its_memory() {
        let manager = holding(&[CHANNELS_READ, CHANNELS_MANAGE]);
        assert!(!manager.permissions.allows(crate::admin_permissions::CHANNELS_MEMORY_READ));
        assert!(!manager.permissions.allows(CHANNELS_MEMORY_MANAGE));
        let wildcard = holding(&["admin:channels:*"]);
        assert!(wildcard.permissions.allows(CHANNELS_MEMORY_MANAGE));
    }

    #[test]
    fn only_paging_is_relayed_and_segments_cannot_steer_the_path() {
        let query: LocationPageQuery = serde_json::from_value(
            serde_json::json!({"offset": 5, "limit": 900, "search": "a b&c"}),
        )
        .unwrap();
        assert_eq!(location_page_query(&query, true), "offset=5&limit=100&search=a%20b%26c");
        assert_eq!(location_page_query(&query, false), "offset=5&limit=100");
        assert!(serde_json::from_value::<LocationPageQuery>(serde_json::json!({"tenant": "x"}))
            .is_err());
        assert!(serde_json::from_value::<ForgetLocationMemoryBody>(
            serde_json::json!({"memory_id": "m1", "by": "mallory"})
        )
        .is_err());
        for bad in ["", "../x", "C1/../..", "a?b", "C1%2F"] {
            assert!(!is_location_segment(bad), "{bad}");
        }
        assert!(is_location_segment("C0NEWCHAN") && is_location_segment("mem_01-a"));
    }
}

#[cfg(test)]
mod channel_action_tests {
    use super::{channel_action_body, channel_action_needs, ChannelActionBody};
    use crate::admin_auth::AdminPrincipal;
    use crate::admin_permissions::{CHANNELS_MANAGE, PROJECT_SCOPES_MANAGE, PROJECT_USERS_MANAGE};
    use crate::admin_roles::Permissions;

    fn body(value: serde_json::Value) -> ChannelActionBody {
        serde_json::from_value(value).unwrap()
    }

    #[test]
    fn naming_a_service_account_needs_the_users_permission() {
        let needs = |value| channel_action_needs(&body(value));
        for action in ["enable", "assign"] {
            assert_eq!(
                needs(serde_json::json!({
                    "name": action, "location": "C1", "arguments": {"service_account": "admins"}
                })),
                vec![PROJECT_USERS_MANAGE]
            );
        }
        assert!(needs(serde_json::json!({"name": "enable", "location": "C1"})).is_empty());
    }

    #[test]
    fn changing_a_locations_roles_or_scopes_needs_the_users_or_scopes_permission() {
        let needs = |value| channel_action_needs(&body(value));
        assert!(needs(serde_json::json!({"name": "enable", "location": "C1"})).is_empty());
        assert!(needs(
            serde_json::json!({"name": "bind_connection", "arguments": {"connection": "gmail"}})
        )
        .is_empty());
        assert_eq!(
            needs(serde_json::json!({"name": "set_access", "arguments": {"roles": []}})),
            vec![PROJECT_USERS_MANAGE]
        );
        assert_eq!(
            needs(
                serde_json::json!({"name": "set_access", "arguments": {"denied_scopes": ["a:b"]}})
            ),
            vec![PROJECT_SCOPES_MANAGE]
        );
        assert_eq!(
            needs(
                serde_json::json!({"name": "anything", "arguments": {"roles": [], "direct_scopes": [], "scopes": []}})
            ),
            vec![PROJECT_USERS_MANAGE, PROJECT_SCOPES_MANAGE]
        );
    }

    #[test]
    fn a_custom_role_with_channels_manage_alone_cannot_mint_access() {
        let holding = |permissions: &[&str]| -> Permissions {
            let allow: Vec<_> = permissions
                .iter()
                .map(|permission| serde_json::json!({"permission": permission}))
                .collect();
            serde_json::from_value(serde_json::json!({ "allow": allow })).unwrap()
        };
        let channels_only = holding(&[CHANNELS_MANAGE]);
        let needs = channel_action_needs(&body(
            serde_json::json!({"name": "set_access", "arguments": {"roles": ["admin"], "direct_scopes": []}}),
        ));
        assert!(channels_only.allows(CHANNELS_MANAGE));
        assert!(needs.iter().all(|permission| !channels_only.allows(permission)));
        let full = holding(&[CHANNELS_MANAGE, PROJECT_USERS_MANAGE, PROJECT_SCOPES_MANAGE]);
        assert!(needs.iter().all(|permission| full.allows(permission)));
    }

    #[test]
    fn the_action_is_stamped_with_the_operator_not_the_browser() {
        let principal = AdminPrincipal {
            subject: "ada@example.com".into(),
            display_name: "Ada".into(),
            role: "manager".into(),
            permissions: crate::admin_roles::Permissions::all(),
        };
        let spoofed = serde_json::json!({"name": "enable", "location": "C1", "by": "mallory"});
        assert!(serde_json::from_value::<ChannelActionBody>(spoofed).is_err());
        let body: ChannelActionBody =
            serde_json::from_value(serde_json::json!({"name": "enable", "location": "C1"}))
                .unwrap();
        let relayed = channel_action_body(&principal, body);
        assert_eq!(relayed["by"], "ada@example.com");
        assert_eq!(relayed["location"], "C1");
    }
}

#[cfg(test)]
mod tool_console_tests {
    use super::{is_tool_name, tool_call_body, ToolCallBody};
    use crate::admin_auth::AdminPrincipal;

    #[test]
    fn only_a_declared_tool_name_reaches_the_path() {
        for name in ["search_drive", "get-current-date", "A1"] {
            assert!(is_tool_name(name), "{name} is a tool name");
        }
        for name in ["", "../admin", "a/b", "a%2Fb", "a.b", "a b", &"a".repeat(65)] {
            assert!(!is_tool_name(name), "{name:?} must be refused");
        }
    }

    #[test]
    fn the_call_is_stamped_with_the_operator_not_the_browser() {
        let principal = AdminPrincipal {
            subject: "ada@example.com".into(),
            display_name: "Ada".into(),
            role: "admin".into(),
            permissions: crate::admin_roles::Permissions::all(),
        };
        let spoofed = serde_json::json!({"arguments": {"q": 1}, "invoked_by": "mallory"});
        assert!(serde_json::from_value::<ToolCallBody>(spoofed).is_err());
        let body: ToolCallBody =
            serde_json::from_value(serde_json::json!({"arguments": {"q": 1}})).unwrap();
        assert_eq!(
            tool_call_body(&principal, body),
            serde_json::json!({"arguments": {"q": 1}, "invoked_by": "ada@example.com"})
        );
    }
}

/// A project's permissions administration, relayed (ADR 0107).
///
/// The console reads a project's scope catalog, its role-to-scope mappings and its per-user
/// grants and denies, and edits the last two, through `rb2-permissions`' launcher-only
/// `/api/console/permissions/*` routes. The query string travels whole: `tenant` names which of
/// the project's declared tenants the call administers, `role` and `user_id` name the record —
/// identifiers in the query, never a path segment (ADR 0054), which is also why no segment guard
/// is needed here. The catalog has no write route on purpose: a scope is declared in the
/// application's code, and the console shows it read-only.
pub(crate) const PERMISSIONS_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(15);

pub(crate) fn permissions_path(resource: &str, query: Option<String>) -> String {
    let mut path = format!("/api/console/permissions/{resource}");
    if let Some(query) = query {
        path.push('?');
        path.push_str(&query);
    }
    path
}

/// The project's scope catalog and role names, for the developer sign-in page's pickers
/// (ADR 0167). Read through the same signed relay the console uses; a project without
/// `rb2-permissions`, or one not answering yet, yields empty lists and the page takes free text.
pub(crate) async fn developer_catalog(state: &AppState) -> serde_json::Value {
    let Some(project) = state.config.read().await.project_name().map(str::to_owned) else {
        return serde_json::json!({"scopes": [], "roles": []});
    };
    let read = |resource: &'static str| {
        let project = project.clone();
        async move {
            let relayed = relay_raw(
                state,
                RelayTarget { project: &project, instance: None },
                Method::GET,
                &permissions_path(resource, None),
                None,
                Scope::PermissionsRead,
                PERMISSIONS_TIMEOUT,
            )
            .await
            .ok()
            .filter(|relayed| relayed.status.is_success())?;
            serde_json::from_slice::<serde_json::Value>(&relayed.bytes).ok()
        }
    };
    let scopes = read("scopes").await.and_then(|body| body.get("scopes").cloned());
    let roles = read("roles").await.and_then(|body| body.get("known_roles").cloned());
    serde_json::json!({
        "scopes": scopes.unwrap_or_else(|| serde_json::json!([])),
        "roles": roles.unwrap_or_else(|| serde_json::json!([])),
    })
}

pub async fn project_permission_tenants(
    State(state): State<AppState>,
    Path(name): Path<String>,
) -> Response {
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        &permissions_path("tenants", None),
        None,
        Scope::PermissionsRead,
        PERMISSIONS_TIMEOUT,
    )
    .await
}

pub async fn project_scopes(
    State(state): State<AppState>,
    Path(name): Path<String>,
    RawQuery(query): RawQuery,
) -> Response {
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        &permissions_path("scopes", query),
        None,
        Scope::PermissionsRead,
        PERMISSIONS_TIMEOUT,
    )
    .await
}

pub async fn project_role_mappings(
    State(state): State<AppState>,
    Path(name): Path<String>,
    RawQuery(query): RawQuery,
) -> Response {
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        &permissions_path("roles", query),
        None,
        Scope::PermissionsRead,
        PERMISSIONS_TIMEOUT,
    )
    .await
}

pub async fn project_set_role_mapping(
    State(state): State<AppState>,
    Path(name): Path<String>,
    RawQuery(query): RawQuery,
    Json(body): Json<serde_json::Value>,
) -> Response {
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::PUT,
        &permissions_path("roles", query),
        Some(body),
        Scope::PermissionsManage,
        PERMISSIONS_TIMEOUT,
    )
    .await
}

pub async fn project_clear_role_mapping(
    State(state): State<AppState>,
    Path(name): Path<String>,
    RawQuery(query): RawQuery,
) -> Response {
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::DELETE,
        &permissions_path("roles", query),
        None,
        Scope::PermissionsManage,
        PERMISSIONS_TIMEOUT,
    )
    .await
}

pub async fn project_user_assignments(
    State(state): State<AppState>,
    Path(name): Path<String>,
    RawQuery(query): RawQuery,
) -> Response {
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        &permissions_path("users", query),
        None,
        Scope::PermissionsRead,
        PERMISSIONS_TIMEOUT,
    )
    .await
}

pub async fn project_set_user_assignment(
    State(state): State<AppState>,
    Path(name): Path<String>,
    RawQuery(query): RawQuery,
    Json(body): Json<serde_json::Value>,
) -> Response {
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::PUT,
        &permissions_path("users", query),
        Some(body),
        Scope::PermissionsManage,
        PERMISSIONS_TIMEOUT,
    )
    .await
}

/// Generate a schema-grounded query using the project's model, under a separate budget permission.
pub async fn agent_analytics_query(
    State(state): State<AppState>,
    Path(name): Path<String>,
    Json(body): Json<serde_json::Value>,
) -> Response {
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::POST,
        "/api/analytics/query",
        Some(body),
        Scope::AnalyticsQuery,
        PREVIEW_TIMEOUT,
    )
    .await
}

#[derive(serde::Deserialize)]
pub struct AnalyticsTableQuery {
    after: Option<String>,
    limit: Option<usize>,
}

/// Cursor browse of primary history records. Derived indexes are not independent datasets.
pub async fn agent_analytics_table(
    State(state): State<AppState>,
    Path((name, table)): Path<(String, String)>,
    Query(query): Query<AnalyticsTableQuery>,
) -> Response {
    const TABLES: &[&str] = &[
        "conversations",
        "turns",
        "llm_calls",
        "agui_events",
        "messages",
        "tool_calls",
        "blobs",
        "conversation_blobs",
        "claude_sessions",
        "memory_journal",
    ];
    if !TABLES.contains(&table.as_str()) {
        return (StatusCode::NOT_FOUND, "unknown history table\n").into_response();
    }
    let limit = query.limit.unwrap_or(100);
    if !(1..=200).contains(&limit) || query.after.as_ref().is_some_and(|s| s.len() > 4096) {
        return (StatusCode::UNPROCESSABLE_ENTITY, "invalid page parameters\n").into_response();
    }
    let after: Option<Vec<serde_json::Value>> = match query.after.as_deref() {
        None => None,
        Some(raw) => match serde_json::from_str::<Vec<serde_json::Value>>(raw) {
            Ok(key)
                if !key.is_empty()
                    && key.len() <= 8
                    && key.iter().all(|v| v.is_string() || v.is_i64()) =>
            {
                Some(key)
            }
            _ => return (StatusCode::UNPROCESSABLE_ENTITY, "invalid cursor\n").into_response(),
        },
    };
    if !state.config.read().await.serves(&name) {
        return (StatusCode::NOT_FOUND, "unknown project\n").into_response();
    }
    crate::console_source::browse_table(&state, &name, &table, after.as_deref(), limit).await
}

#[cfg(test)]
mod dataset_relay_tests {
    use axum::extract::{Extension, Path, State};
    use axum::http::StatusCode;
    use axum::Json;

    fn caller(subject: &str) -> Extension<crate::admin_auth::AdminPrincipal> {
        Extension(crate::admin_auth::AdminPrincipal {
            subject: subject.into(),
            display_name: subject.into(),
            role: "admin".into(),
            permissions: crate::admin_roles::Permissions::all(),
        })
    }

    #[test]
    fn a_dataset_id_is_the_librarys_namespaced_shape_and_nothing_that_steers_a_path() {
        for good in ["shop.orders", "support.conversations", "a.b_2.c3"] {
            assert!(super::is_dataset_id(good), "{good}");
        }
        for bad in [
            "",
            "orders",
            "Shop.orders",
            "shop..orders",
            "shop.orders.",
            "shop/orders",
            "../facts",
            "shop.orders?x=1",
            "shop.orders%2F..",
            "a.b.c.d",
            "1shop.orders",
            &format!("shop.{}", "o".repeat(33)),
        ] {
            assert!(!super::is_dataset_id(bad), "{bad}");
        }
    }

    #[test]
    fn the_relayed_read_is_the_fixed_operation_with_the_operator_encoded() {
        assert_eq!(
            super::dataset_query_path("shop.orders", "ada+ops@example.com"),
            "/api/analytics/datasets/shop.orders/query?operator=ada%2Bops%40example%2Ecom"
        );
        assert_eq!(
            super::dataset_query_path("shop.orders", "x&operator=root"),
            "/api/analytics/datasets/shop.orders/query?operator=x%26operator%3Droot"
        );
        assert_eq!(
            super::dataset_imports_path("x&operator=root"),
            "/api/analytics/datasets/imports?operator=x%26operator%3Droot"
        );
    }

    #[tokio::test]
    async fn a_malformed_read_is_refused_before_anything_is_relayed() {
        let state = crate::admin_auth::test_state();
        let invalid_id = super::agent_analytics_dataset_query(
            State(state.clone()),
            Path(("shop".into(), "../facts".into())),
            caller("ada@example.com"),
            Json(serde_json::json!({})),
        )
        .await;
        assert_eq!(invalid_id.status(), StatusCode::UNPROCESSABLE_ENTITY);

        let not_object = super::agent_analytics_dataset_query(
            State(state.clone()),
            Path(("shop".into(), "shop.orders".into())),
            caller("ada@example.com"),
            Json(serde_json::json!(["select * from orders"])),
        )
        .await;
        assert_eq!(not_object.status(), StatusCode::UNPROCESSABLE_ENTITY);

        let oversized = super::agent_analytics_dataset_query(
            State(state.clone()),
            Path(("shop".into(), "shop.orders".into())),
            caller("ada@example.com"),
            Json(serde_json::json!({"filters": [{"value": "x".repeat(20_000)}]})),
        )
        .await;
        assert_eq!(oversized.status(), StatusCode::PAYLOAD_TOO_LARGE);

        // A well-formed read of a project the launcher does not know is the relay's own 404.
        let unknown = super::agent_analytics_dataset_query(
            State(state),
            Path(("ghost".into(), "shop.orders".into())),
            caller("ada@example.com"),
            Json(serde_json::json!({"limit": 10})),
        )
        .await;
        assert_eq!(unknown.status(), StatusCode::NOT_FOUND);
    }
}

#[cfg(test)]
mod dataset_disconnect_tests {
    use axum::{extract::Extension, routing::post, Router};
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    #[tokio::test]
    async fn disconnecting_a_dataset_caller_closes_the_pending_upstream_request() {
        let upstream = tokio::net::TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let port = upstream.local_addr().unwrap().port();
        let (started_tx, mut started_rx) = tokio::sync::mpsc::channel(1);
        let (closed_tx, mut closed_rx) = tokio::sync::mpsc::channel(1);
        let backend = tokio::spawn(async move {
            while let Ok((mut stream, _)) = upstream.accept().await {
                let started = started_tx.clone();
                let closed = closed_tx.clone();
                tokio::spawn(async move {
                    let mut request = Vec::new();
                    let mut buffer = [0u8; 4096];
                    loop {
                        let n = stream.read(&mut buffer).await.unwrap_or(0);
                        if n == 0 {
                            return;
                        }
                        request.extend_from_slice(&buffer[..n]);
                        if request.windows(4).any(|part| part == b"\r\n\r\n") {
                            break;
                        }
                    }
                    if String::from_utf8_lossy(&request).contains("/api/analytics/datasets/") {
                        started.send(()).await.unwrap();
                        // A real upstream sees EOF when the relaying client abandons this request.
                        let outcome =
                            tokio::time::timeout(std::time::Duration::from_secs(5), async {
                                loop {
                                    if stream.read(&mut buffer).await.unwrap_or(0) == 0 {
                                        break;
                                    }
                                }
                            })
                            .await;
                        let _ = closed.send(outcome.is_ok()).await;
                    } else {
                        let _ = stream.write_all(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\nconnection: close\r\n\r\n{}").await;
                    }
                });
            }
        });
        let state = crate::admin_auth::test_state();
        let record: crate::config::ProjectRecord = serde_json::from_value(serde_json::json!({
            "port": port, "path": ".", "framework": "pydantic_ai", "autostart": false
        }))
        .unwrap();
        if let crate::provider::Provider::Local(local) = state.provider.as_ref() {
            for instance in crate::routing::instances("shop", &record) {
                local.attach_test_process(&instance.id).await;
            }
        }
        state.config.write().await.set_project("shop", record.clone());
        let principal = crate::admin_auth::AdminPrincipal {
            subject: "operator@example.test".into(),
            display_name: "Operator".into(),
            role: "admin".into(),
            permissions: crate::admin_roles::Permissions::all(),
        };
        let app = Router::new()
            .route("/datasets/{name}/{dataset}", post(super::agent_analytics_dataset_query))
            .layer(Extension(principal))
            .with_state(state.clone());
        let listener = tokio::net::TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let address = listener.local_addr().unwrap();
        let relay = tokio::spawn(async move {
            axum::serve(listener, app).await.unwrap();
        });
        let mut caller = tokio::net::TcpStream::connect(address).await.unwrap();
        caller.write_all(b"POST /datasets/shop/shop.orders HTTP/1.1\r\nHost: localhost\r\ncontent-type: application/json\r\ncontent-length: 2\r\n\r\n{}").await.unwrap();
        let reached =
            tokio::time::timeout(std::time::Duration::from_secs(3), started_rx.recv()).await;
        drop(caller);
        let disconnected =
            tokio::time::timeout(std::time::Duration::from_secs(3), closed_rx.recv()).await;
        relay.abort();
        backend.abort();
        state.provider.stop("shop", &record).await.unwrap();
        assert!(matches!(reached, Ok(Some(()))), "request did not reach dataset provider");
        assert!(
            matches!(disconnected, Ok(Some(true))),
            "caller disconnect did not close dataset upstream"
        );
    }
}

#[cfg(test)]
mod subagent_stream_tests {
    //! The streamed sub-agent run (ADR 0252) over real sockets: a fake project writes SSE frames on
    //! its own schedule, and the console end reads what the relay passes on, and when.
    use axum::{extract::Extension, extract::State, routing::post, Router};
    use std::time::Duration;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::sync::{mpsc, oneshot};

    const EVENT: &str = "data: {\"event\":{\"type\":\"TEXT_MESSAGE_CONTENT\",\"messageId\":\"m1\",\"delta\":\"hi\"}}\n\n";
    const RESULT: &str = "data: {\"result\":{\"name\":\"writer\",\"ok\":true,\"output\":\"hi\",\"duration_ms\":3}}\n\n";

    fn chunk(text: &str) -> Vec<u8> {
        format!("{:x}\r\n{text}\r\n", text.len()).into_bytes()
    }

    /// A fake project: `/stream` answers one event, waits for `release`, then answers its result;
    /// `/refused/stream` answers 422. `closed` hears whether a stream's caller hung up on it.
    struct Project {
        port: u16,
        release: Option<oneshot::Sender<()>>,
        closed: mpsc::Receiver<bool>,
        task: tokio::task::JoinHandle<()>,
    }

    async fn project() -> Project {
        let listener = tokio::net::TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let (release_tx, release_rx) = oneshot::channel::<()>();
        let release_rx = std::sync::Arc::new(tokio::sync::Mutex::new(Some(release_rx)));
        let (closed_tx, closed) = mpsc::channel(1);
        let task = tokio::spawn(async move {
            while let Ok((mut stream, _)) = listener.accept().await {
                let release = release_rx.clone();
                let closed = closed_tx.clone();
                tokio::spawn(async move {
                    let mut request = Vec::new();
                    let mut buffer = [0u8; 4096];
                    while !request.windows(4).any(|part| part == b"\r\n\r\n") {
                        let n = stream.read(&mut buffer).await.unwrap_or(0);
                        if n == 0 {
                            return;
                        }
                        request.extend_from_slice(&buffer[..n]);
                    }
                    let request = String::from_utf8_lossy(&request).to_string();
                    if request.contains("/refused/stream") {
                        let body = r#"{"detail":[{"loc":["task"],"msg":"Field required"}]}"#;
                        let head = format!(
                            "HTTP/1.1 422 Unprocessable Entity\r\ncontent-type: application/json\r\ncontent-length: {}\r\nconnection: close\r\n\r\n",
                            body.len()
                        );
                        let _ = stream.write_all((head + body).as_bytes()).await;
                    } else if request.contains("/stream") {
                        let _ = stream
                            .write_all(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\nconnection: close\r\n\r\n")
                            .await;
                        let _ = stream.write_all(&chunk(EVENT)).await;
                        let gate = release.lock().await.take();
                        let hung_up = async {
                            loop {
                                if stream.read(&mut buffer).await.unwrap_or(0) == 0 {
                                    break;
                                }
                            }
                        };
                        tokio::select! {
                            _ = async { if let Some(gate) = gate { let _ = gate.await; } else { std::future::pending::<()>().await } } => {
                                let _ = stream.write_all(&chunk(RESULT)).await;
                                let _ = stream.write_all(b"0\r\n\r\n").await;
                            }
                            _ = tokio::time::timeout(Duration::from_secs(5), hung_up) => {
                                let _ = closed.send(true).await;
                            }
                        }
                    } else {
                        let _ = stream
                            .write_all(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\nconnection: close\r\n\r\n{}")
                            .await;
                    }
                });
            }
        });
        Project { port, release: Some(release_tx), closed, task }
    }

    /// A relay in front of `project`, its handler `route` mounted at `/{name}/{subagent}`.
    async fn relay(
        project: &Project,
        route: axum::routing::MethodRouter<crate::server::AppState>,
    ) -> (
        std::net::SocketAddr,
        tokio::task::JoinHandle<()>,
        crate::server::AppState,
        crate::config::ProjectRecord,
    ) {
        let state = crate::admin_auth::test_state();
        let record: crate::config::ProjectRecord = serde_json::from_value(serde_json::json!({
            "port": project.port, "path": ".", "framework": "pydantic_ai", "autostart": false
        }))
        .unwrap();
        if let crate::provider::Provider::Local(local) = state.provider.as_ref() {
            for instance in crate::routing::instances("shop", &record) {
                local.attach_test_process(&instance.id).await;
            }
        }
        state.config.write().await.set_project("shop", record.clone());
        let principal = crate::admin_auth::AdminPrincipal {
            subject: "operator@example.test".into(),
            display_name: "Operator".into(),
            role: "admin".into(),
            permissions: crate::admin_roles::Permissions::all(),
        };
        let app = Router::new()
            .route("/{name}/{subagent}", route)
            .layer(Extension(principal))
            .with_state(state.clone());
        let listener = tokio::net::TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let address = listener.local_addr().unwrap();
        let task = tokio::spawn(async move {
            axum::serve(listener, app).await.unwrap();
        });
        (address, task, state, record)
    }

    async fn call(address: std::net::SocketAddr, path: &str) -> tokio::net::TcpStream {
        let mut caller = tokio::net::TcpStream::connect(address).await.unwrap();
        let body = r#"{"input":{"task":"hi"}}"#;
        let request = format!(
            "POST {path} HTTP/1.1\r\nHost: localhost\r\ncontent-type: application/json\r\ncontent-length: {}\r\n\r\n{body}",
            body.len()
        );
        caller.write_all(request.as_bytes()).await.unwrap();
        caller
    }

    /// Read into `seen` until `needle` appears; `false` when the stream ends or stalls first.
    async fn read_until(
        caller: &mut tokio::net::TcpStream,
        seen: &mut String,
        needle: &str,
    ) -> bool {
        let mut buffer = [0u8; 4096];
        while !seen.contains(needle) {
            match tokio::time::timeout(Duration::from_secs(3), caller.read(&mut buffer)).await {
                Ok(Ok(n)) if n > 0 => seen.push_str(&String::from_utf8_lossy(&buffer[..n])),
                _ => return false,
            }
        }
        true
    }

    #[tokio::test]
    async fn a_streamed_run_reaches_the_console_while_it_runs() {
        let mut project = project().await;
        let (address, relay, state, record) =
            relay(&project, post(super::project_subagent_stream)).await;
        let mut caller = call(address, "/shop/writer").await;
        let mut seen = String::new();

        let early = read_until(&mut caller, &mut seen, "TEXT_MESSAGE_CONTENT").await;
        let before_result = seen.clone();
        project.release.take().unwrap().send(()).unwrap();
        let late = read_until(&mut caller, &mut seen, "\"result\"").await;

        relay.abort();
        project.task.abort();
        state.provider.stop("shop", &record).await.unwrap();
        assert!(early, "the run's first event never arrived: {seen}");
        assert!(!before_result.contains("\"result\""), "the result came with the first event");
        let head = before_result.to_lowercase();
        assert!(head.starts_with("http/1.1 200"), "{head}");
        assert!(head.contains("content-type: text/event-stream"), "{head}");
        assert!(head.contains("cache-control: no-store"), "{head}");
        assert!(late, "the run's result never arrived: {seen}");
        assert!(!seen.contains("interrupted"), "{seen}");
    }

    #[tokio::test]
    async fn a_refusal_is_relayed_with_its_status() {
        let project = project().await;
        let (address, relay, state, record) =
            relay(&project, post(super::project_subagent_stream)).await;
        let mut caller = call(address, "/shop/refused").await;
        let mut seen = String::new();

        let answered = read_until(&mut caller, &mut seen, "Field required").await;

        relay.abort();
        project.task.abort();
        state.provider.stop("shop", &record).await.unwrap();
        assert!(answered, "{seen}");
        let head = seen.to_lowercase();
        assert!(head.starts_with("http/1.1 422"), "{head}");
        assert!(head.contains("content-type: application/json"), "{head}");
        assert!(head.contains("cache-control: no-store"), "{head}");
    }

    #[tokio::test]
    async fn a_caller_that_leaves_closes_the_project_stream() {
        let mut project = project().await;
        let (address, relay, state, record) =
            relay(&project, post(super::project_subagent_stream)).await;
        let mut caller = call(address, "/shop/writer").await;
        let mut seen = String::new();

        let started = read_until(&mut caller, &mut seen, "TEXT_MESSAGE_CONTENT").await;
        drop(caller);
        let closed = tokio::time::timeout(Duration::from_secs(3), project.closed.recv()).await;

        relay.abort();
        project.task.abort();
        state.provider.stop("shop", &record).await.unwrap();
        assert!(started, "{seen}");
        assert!(matches!(closed, Ok(Some(true))), "the project's stream outlived its caller");
    }

    #[tokio::test]
    async fn a_run_past_its_limit_ends_with_an_interrupted_frame() {
        let mut project = project().await;
        let limited = post(
            |State(state): State<crate::server::AppState>,
             axum::extract::Path((name, subagent)): axum::extract::Path<(String, String)>| async move {
                super::relay_stream(
                    &state,
                    super::RelayTarget { project: &name, instance: None },
                    &format!("/api/console/subagents/{subagent}/stream"),
                    serde_json::json!({"input": {}}),
                    crate::identity::Scope::SubagentsRun,
                    Duration::from_secs(5),
                    Duration::from_millis(300),
                )
                .await
            },
        );
        let (address, relay, state, record) = relay(&project, limited).await;
        let mut caller = call(address, "/shop/writer").await;
        let mut seen = String::new();

        let interrupted = read_until(&mut caller, &mut seen, "\"reason\":\"deadline\"").await;
        let closed = tokio::time::timeout(Duration::from_secs(3), project.closed.recv()).await;

        relay.abort();
        project.task.abort();
        state.provider.stop("shop", &record).await.unwrap();
        assert!(interrupted, "{seen}");
        assert!(seen.contains("TEXT_MESSAGE_CONTENT"), "{seen}");
        assert!(seen.contains("\n\ndata: {\"interrupted\""), "{seen}");
        assert!(matches!(closed, Ok(Some(true))), "the project's stream outlived the deadline");
    }
}

// Vector storage uses fixed routes, project permission gates and per-operation signed tokens.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct VectorQuery {
    tenant: String,
    cursor: Option<String>,
    limit: Option<u32>,
}

fn vector_path(query: &VectorQuery, suffix: &str, browse: bool) -> Result<String, StatusCode> {
    if query.tenant.trim().is_empty()
        || query.tenant.chars().count() > 200
        || query.limit.is_some_and(|n| !(1..=100).contains(&n))
        || query.cursor.as_ref().is_some_and(|s| s.is_empty() || s.len() > 2048)
        || (!browse && (query.cursor.is_some() || query.limit.is_some()))
    {
        return Err(StatusCode::UNPROCESSABLE_ENTITY);
    }
    let mut path =
        format!("/api/console/vector-store{suffix}?tenant={}", path_segment(&query.tenant));
    if let Some(cursor) = &query.cursor {
        path.push_str(&format!("&cursor={}", path_segment(cursor)));
    }
    if let Some(limit) = query.limit {
        path.push_str(&format!("&limit={limit}"));
    }
    Ok(path)
}

fn vector_id(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 128
        && id.as_bytes()[0].is_ascii_alphanumeric()
        && id.bytes().all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b))
}

pub async fn vector_describe(State(state): State<AppState>, Path(name): Path<String>) -> Response {
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        "/api/console/vector-store",
        None,
        Scope::VectorStoreRead,
        std::time::Duration::from_secs(30),
    )
    .await
}

pub async fn vector_indexes(
    State(state): State<AppState>,
    Path(name): Path<String>,
    Query(query): Query<VectorQuery>,
) -> Response {
    let path = match vector_path(&query, "/indexes", false) {
        Ok(path) => path,
        Err(status) => return status.into_response(),
    };
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        &path,
        None,
        Scope::VectorStoreRead,
        std::time::Duration::from_secs(30),
    )
    .await
}

pub async fn vector_create(
    State(state): State<AppState>,
    Path(name): Path<String>,
    Query(query): Query<VectorQuery>,
    Json(body): Json<serde_json::Value>,
) -> Response {
    let path = match vector_path(&query, "/indexes", false) {
        Ok(path) => path,
        Err(status) => return status.into_response(),
    };
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::POST,
        &path,
        Some(body),
        Scope::VectorStoreManage,
        std::time::Duration::from_secs(30),
    )
    .await
}

pub async fn vector_delete(
    State(state): State<AppState>,
    Path((name, id)): Path<(String, String)>,
    Query(query): Query<VectorQuery>,
) -> Response {
    if !vector_id(&id) {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    let path = match vector_path(&query, &format!("/indexes/{id}"), false) {
        Ok(path) => path,
        Err(status) => return status.into_response(),
    };
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::DELETE,
        &path,
        None,
        Scope::VectorStoreManage,
        std::time::Duration::from_secs(30),
    )
    .await
}

pub async fn vector_browse(
    State(state): State<AppState>,
    Path((name, id)): Path<(String, String)>,
    Query(query): Query<VectorQuery>,
) -> Response {
    if !vector_id(&id) {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    let path = match vector_path(&query, &format!("/indexes/{id}/records"), true) {
        Ok(path) => path,
        Err(status) => return status.into_response(),
    };
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        &path,
        None,
        Scope::VectorStoreRead,
        std::time::Duration::from_secs(30),
    )
    .await
}

pub async fn vector_upsert(
    State(state): State<AppState>,
    Path((name, id)): Path<(String, String)>,
    Query(query): Query<VectorQuery>,
    Json(body): Json<serde_json::Value>,
) -> Response {
    if !vector_id(&id) {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    let path = match vector_path(&query, &format!("/indexes/{id}/records"), false) {
        Ok(path) => path,
        Err(status) => return status.into_response(),
    };
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::PUT,
        &path,
        Some(body),
        Scope::VectorStoreManage,
        std::time::Duration::from_secs(30),
    )
    .await
}

pub async fn vector_delete_record(
    State(state): State<AppState>,
    Path((name, id, record)): Path<(String, String, String)>,
    Query(query): Query<VectorQuery>,
) -> Response {
    if !vector_id(&id) || !vector_id(&record) {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    let path = match vector_path(&query, &format!("/indexes/{id}/records/{record}"), false) {
        Ok(path) => path,
        Err(status) => return status.into_response(),
    };
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::DELETE,
        &path,
        None,
        Scope::VectorStoreManage,
        std::time::Duration::from_secs(30),
    )
    .await
}

pub async fn vector_search(
    State(state): State<AppState>,
    Path((name, id)): Path<(String, String)>,
    Query(query): Query<VectorQuery>,
    Json(body): Json<serde_json::Value>,
) -> Response {
    if !vector_id(&id) {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    let path = match vector_path(&query, &format!("/indexes/{id}/search"), false) {
        Ok(path) => path,
        Err(status) => return status.into_response(),
    };
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::POST,
        &path,
        Some(body),
        Scope::VectorStoreRead,
        std::time::Duration::from_secs(30),
    )
    .await
}

/// The owner-setup cookie's scope (ADR 0148): every route that reads it — `/api/session`,
/// `/api/setup` and `/api/auth/callback/{provider}` — is under `/api`, so it never rides along to
/// the console shell, the legacy `/ragbits` routes or a non-root agent.
const SETUP_COOKIE_PATH: &str = "/api";

fn setup_token(headers: &hyper::HeaderMap) -> Option<String> {
    match admin_accounts::cookie_value(headers, admin_accounts::SETUP_COOKIE) {
        admin_accounts::CookieLookup::One(value) => Some(value),
        _ => None,
    }
}

#[derive(Deserialize)]
pub struct SetupQuery {
    token: String,
}

/// Exchange the operator's capability for a browser-bound setup context, immediately removing
/// it from the URL. Opening the link does not consume the owner claim.
pub async fn setup_link(
    State(state): State<AppState>,
    Query(query): Query<SetupQuery>,
) -> Response {
    let mut response =
        match admin_accounts::owner_setup_valid(&state.registry, &query.token) {
            Ok(true) => {
                let mut response = axum::response::Redirect::to(CONSOLE_PATH).into_response();
                append_cookie(
                    &mut response,
                    &format!(
                        "{}={}; HttpOnly; SameSite=Lax; Path={SETUP_COOKIE_PATH}; Max-Age=1800{}",
                        admin_accounts::SETUP_COOKIE,
                        query.token,
                        if cookies_secure(&state).await { "; Secure" } else { "" },
                    ),
                );
                response
            }
            Ok(false) => (StatusCode::GONE, "This setup link has expired or was already used.")
                .into_response(),
            Err(_) => (StatusCode::SERVICE_UNAVAILABLE, "Setup is temporarily unavailable.")
                .into_response(),
        };
    response.headers_mut().insert(hyper::header::CACHE_CONTROL, "no-store".parse().unwrap());
    response.headers_mut().insert("referrer-policy", "no-referrer".parse().unwrap());
    response
}

#[derive(Deserialize)]
pub struct SetupPasswordBody {
    subject: String,
    password: String,
}

pub async fn setup_password(
    State(state): State<AppState>,
    headers: hyper::HeaderMap,
    Json(body): Json<SetupPasswordBody>,
) -> Response {
    let Some(token) = setup_token(&headers) else {
        return (StatusCode::FORBIDDEN, "Open the setup link first.").into_response();
    };
    if !admin_accounts::owner_setup_valid(&state.registry, &token).unwrap_or(false) {
        return (StatusCode::GONE, "This setup link has expired or was already used.")
            .into_response();
    }
    let subject = match admin_accounts::valid_subject(&body.subject) {
        Ok(subject) if admin_accounts::address_shaped(&subject) => subject,
        _ => return (StatusCode::BAD_REQUEST, "Enter a valid email address.").into_response(),
    };
    if let Err(error) = admin_accounts::validate_password(&body.password) {
        return (StatusCode::BAD_REQUEST, error.to_string()).into_response();
    }
    let application =
        match crate::shared_auth::prepare(&state, "password", &password_identity(&subject)).await {
            Ok(profile) => profile,
            Err(_) => {
                return (StatusCode::FORBIDDEN, "application refused sign-in").into_response()
            }
        };
    let ttl = session_ttl(&state).await;
    let registry = state.registry.clone();
    let result = write_off_runtime(move || {
        let hash = admin_accounts::hash_password_blocking(&body.password)?;
        if !admin_accounts::claim_owner(&registry, &token, &subject, Some(&hash))? {
            anyhow::bail!("setup is no longer available");
        }
        admin_accounts::new_session(
            &registry,
            &subject,
            admin_accounts::SessionOrigin::Password,
            ttl,
        )
    })
    .await;
    match result {
        Ok(session) => {
            if crate::shared_auth::save(&state, &session, application).await.is_err() {
                return StatusCode::SERVICE_UNAVAILABLE.into_response();
            }
            let secure = cookies_secure(&state).await;
            let max_age = admin_accounts::max_age_secs(ttl);
            let mut response = set_session_cookie(
                StatusCode::NO_CONTENT.into_response(),
                &session,
                max_age,
                secure,
            );
            append_cookie(
                &mut response,
                &format!(
                    "{}=; HttpOnly; SameSite=Lax; Path={SETUP_COOKIE_PATH}; Max-Age=0{}",
                    admin_accounts::SETUP_COOKIE,
                    if secure { "; Secure" } else { "" }
                ),
            );
            crate::shared_auth::cookie(&mut response, &session, max_age, secure);
            response
        }
        Err(_) => (
            StatusCode::CONFLICT,
            "Setup did not complete. Sign in if the account was already created.",
        )
            .into_response(),
    }
}

fn password_identity(subject: &str) -> crate::console_oidc::ExternalIdentity {
    crate::console_oidc::ExternalIdentity {
        subject: subject.into(),
        email: subject.into(),
        email_verified: false,
        access_token: None,
        refresh_token: None,
        expires_in: None,
        developer: None,
        issuer: None,
        forwarded_claims: Default::default(),
        previous_subject: None,
    }
}
fn clear_setup_cookie(response: &mut Response, secure: bool) {
    append_cookie(
        response,
        &format!(
            "{}=; HttpOnly; SameSite=Lax; Path={SETUP_COOKIE_PATH}; Max-Age=0{}",
            admin_accounts::SETUP_COOKIE,
            if secure { "; Secure" } else { "" }
        ),
    );
}

/// Pet catalog and grants are their own signed route family; no browser-supplied tenant or operator.
pub async fn project_pets(State(state): State<AppState>, Path(name): Path<String>) -> Response {
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        "/api/console/pets",
        None,
        Scope::PetsRead,
        TOOLS_TIMEOUT,
    )
    .await
}

pub async fn project_pet_collection(
    State(state): State<AppState>,
    Path((name, user)): Path<(String, String)>,
) -> Response {
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        &format!("/api/console/pets/users/{}", percent_encode_query(&user)),
        None,
        Scope::PetsRead,
        TOOLS_TIMEOUT,
    )
    .await
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PetAccessBody {
    user_id: String,
    pet_id: String,
    access: String,
}

pub async fn project_pet_access(
    State(state): State<AppState>,
    Extension(principal): Extension<AdminPrincipal>,
    Path(name): Path<String>,
    Json(body): Json<PetAccessBody>,
) -> Response {
    if !matches!(body.access.as_str(), "grant" | "revoke" | "automatic")
        || body.user_id.is_empty()
        || body.user_id.len() > 320
    {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::POST,
        "/api/console/pets/access",
        Some(serde_json::json!({"user_id": body.user_id, "pet_id": body.pet_id,
            "access": body.access, "invoked_by": principal.subject})),
        Scope::PetsManage,
        TOOLS_TIMEOUT,
    )
    .await
}

// --- production evaluations ---------------------------------------------------------------------

#[derive(Debug, Deserialize, serde::Serialize)]
#[serde(deny_unknown_fields)]
pub struct EvaluationDefinitionBody {
    name: String,
    #[serde(default)]
    filters: EvaluationFilters,
    metrics: Vec<EvaluationMetric>,
    /// Score live conversations after each turn, not only in queued runs.
    #[serde(default)]
    online: bool,
}

#[derive(Debug, Default, Deserialize, serde::Serialize)]
#[serde(deny_unknown_fields)]
struct EvaluationFilters {
    #[serde(skip_serializing_if = "Option::is_none")]
    annotations: Option<std::collections::BTreeMap<String, Vec<String>>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    user_properties: Option<std::collections::BTreeMap<String, serde_json::Value>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    tools: Option<Vec<String>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    user_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    agent_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    min_messages: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    max_messages: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    sample_percent: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    sample_seed: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    max_conversations: Option<u32>,
}

#[derive(Debug, Deserialize, serde::Serialize)]
#[serde(deny_unknown_fields)]
struct EvaluationMetric {
    id: String,
    metric: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    minimum: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    maximum: Option<f64>,
    #[serde(default)]
    text: String,
}

#[derive(Debug, Deserialize, serde::Serialize)]
#[serde(deny_unknown_fields)]
pub struct EvaluationStartBody {
    definition_id: String,
}

pub async fn evaluations_describe(
    State(state): State<AppState>,
    Path(name): Path<String>,
) -> Response {
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        "/api/console/evaluations",
        None,
        Scope::EvaluationsRead,
        SIMULATIONS_TIMEOUT,
    )
    .await
}

pub async fn evaluation_definitions(
    State(state): State<AppState>,
    Path(name): Path<String>,
) -> Response {
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        "/api/console/evaluations/definitions",
        None,
        Scope::EvaluationsRead,
        SIMULATIONS_TIMEOUT,
    )
    .await
}

pub async fn evaluation_create(
    State(state): State<AppState>,
    Path(name): Path<String>,
    Json(body): Json<EvaluationDefinitionBody>,
) -> Response {
    if body.name.trim().is_empty()
        || body.name.chars().count() > 200
        || body.metrics.is_empty()
        || body.metrics.len() > 20
    {
        return simulation_refusal("Invalid evaluation definition");
    }
    let Ok(body) = serde_json::to_value(body) else {
        return StatusCode::INTERNAL_SERVER_ERROR.into_response();
    };
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::POST,
        "/api/console/evaluations/definitions",
        Some(body),
        Scope::EvaluationsManage,
        SIMULATIONS_TIMEOUT,
    )
    .await
}

pub async fn evaluation_update(
    State(state): State<AppState>,
    Path((name, id)): Path<(String, String)>,
    Json(body): Json<EvaluationDefinitionBody>,
) -> Response {
    if !is_simulation_run_id(&id) {
        return simulation_refusal("Invalid evaluation id");
    }
    if body.name.trim().is_empty()
        || body.name.chars().count() > 200
        || body.metrics.is_empty()
        || body.metrics.len() > 20
    {
        return simulation_refusal("Invalid evaluation definition");
    }
    let Ok(body) = serde_json::to_value(body) else {
        return StatusCode::INTERNAL_SERVER_ERROR.into_response();
    };
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::PUT,
        &format!("/api/console/evaluations/definitions/{id}"),
        Some(body),
        Scope::EvaluationsManage,
        SIMULATIONS_TIMEOUT,
    )
    .await
}

pub async fn evaluation_runs(State(state): State<AppState>, Path(name): Path<String>) -> Response {
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        "/api/console/evaluations/runs",
        None,
        Scope::EvaluationsRead,
        SIMULATIONS_TIMEOUT,
    )
    .await
}

pub async fn evaluation_start(
    State(state): State<AppState>,
    Path(name): Path<String>,
    Json(body): Json<EvaluationStartBody>,
) -> Response {
    if !is_simulation_run_id(&body.definition_id) {
        return simulation_refusal("Invalid evaluation definition id");
    }
    let Ok(body) = serde_json::to_value(body) else {
        return StatusCode::INTERNAL_SERVER_ERROR.into_response();
    };
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::POST,
        "/api/console/evaluations/runs",
        Some(body),
        Scope::EvaluationsRun,
        SIMULATIONS_TIMEOUT,
    )
    .await
}

pub async fn evaluation_status(
    State(state): State<AppState>,
    Path((name, id)): Path<(String, String)>,
) -> Response {
    if !is_simulation_run_id(&id) {
        return simulation_refusal("Invalid evaluation id");
    }
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        &format!("/api/console/evaluations/runs/{id}"),
        None,
        Scope::EvaluationsRead,
        SIMULATIONS_TIMEOUT,
    )
    .await
}

pub async fn evaluation_cancel(
    State(state): State<AppState>,
    Path((name, id)): Path<(String, String)>,
) -> Response {
    if !is_simulation_run_id(&id) {
        return simulation_refusal("Invalid evaluation id");
    }
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::POST,
        &format!("/api/console/evaluations/runs/{id}/cancel"),
        None,
        Scope::EvaluationsRun,
        SIMULATIONS_TIMEOUT,
    )
    .await
}

// --- A/B experiments ----------------------------------------------------------------------------

/// An experiment as the console writes it (`ragbits.experiments.v1`). Typed and closed, like an
/// evaluation definition, so the relay forwards nothing the instance did not declare; the instance
/// owns the finer rules (agents registered, weights summing above zero, one running per agent).
#[derive(Debug, Deserialize, serde::Serialize)]
#[serde(deny_unknown_fields)]
pub struct ExperimentBody {
    name: String,
    #[serde(default)]
    description: String,
    agent: String,
    status: String,
    variants: Vec<ExperimentVariant>,
    #[serde(default)]
    segment: ExperimentSegment,
}

#[derive(Debug, Deserialize, serde::Serialize)]
#[serde(deny_unknown_fields)]
struct ExperimentVariant {
    id: String,
    agent: String,
    weight: u32,
}

#[derive(Debug, Default, Deserialize, serde::Serialize)]
#[serde(deny_unknown_fields)]
struct ExperimentSegment {
    #[serde(default)]
    users: Vec<String>,
    #[serde(default)]
    members: std::collections::BTreeMap<String, String>,
    #[serde(default)]
    roles: Vec<String>,
    #[serde(default)]
    user_properties: std::collections::BTreeMap<String, serde_json::Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    traffic_percent: Option<f64>,
}

fn is_experiment_variant_id(id: &str) -> bool {
    (1..=64).contains(&id.len())
        && id.bytes().all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'.' | b'-'))
}

/// The shape checks the relay can make without the instance: bounds, enumerations and that no
/// segment value is a nested structure.
fn experiment_body_valid(body: &ExperimentBody) -> bool {
    let name = body.name.chars().count();
    let segment = &body.segment;
    let mut ids = std::collections::BTreeSet::new();
    !body.name.trim().is_empty()
        && name <= 200
        && body.description.chars().count() <= 2000
        && !body.agent.trim().is_empty()
        && matches!(body.status.as_str(), "draft" | "running" | "stopped")
        && (2..=10).contains(&body.variants.len())
        && body.variants.iter().all(|variant| {
            is_experiment_variant_id(&variant.id)
                && ids.insert(variant.id.as_str())
                && !variant.agent.trim().is_empty()
                && variant.weight <= 100
        })
        && body.variants.iter().any(|variant| variant.weight > 0)
        && segment.users.len() <= 1000
        && segment.members.len() <= 1000
        && segment.members.values().all(|variant| ids.contains(variant.as_str()))
        && segment.roles.len() <= 50
        && segment.user_properties.len() <= 20
        && segment.user_properties.values().all(|value| !value.is_array() && !value.is_object())
        && segment.traffic_percent.is_none_or(|percent| (0.0..=100.0).contains(&percent))
}

fn experiment_relay_body(body: &ExperimentBody) -> Result<serde_json::Value, Box<Response>> {
    if !experiment_body_valid(body) {
        return Err(Box::new(simulation_refusal("Invalid experiment")));
    }
    serde_json::to_value(body)
        .map_err(|_| Box::new(StatusCode::INTERNAL_SERVER_ERROR.into_response()))
}

/// The project's experiments and the agents a variant may name. Read scope.
pub async fn experiments_list(State(state): State<AppState>, Path(name): Path<String>) -> Response {
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        "/api/console/experiments",
        None,
        Scope::ExperimentsRead,
        SIMULATIONS_TIMEOUT,
    )
    .await
}

pub async fn experiment_create(
    State(state): State<AppState>,
    Path(name): Path<String>,
    Json(body): Json<ExperimentBody>,
) -> Response {
    let body = match experiment_relay_body(&body) {
        Ok(body) => body,
        Err(response) => return *response,
    };
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::POST,
        "/api/console/experiments",
        Some(body),
        Scope::ExperimentsManage,
        SIMULATIONS_TIMEOUT,
    )
    .await
}

pub async fn experiment_update(
    State(state): State<AppState>,
    Path((name, id)): Path<(String, String)>,
    Json(body): Json<ExperimentBody>,
) -> Response {
    if !is_simulation_run_id(&id) {
        return simulation_refusal("Invalid experiment id");
    }
    let body = match experiment_relay_body(&body) {
        Ok(body) => body,
        Err(response) => return *response,
    };
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::PUT,
        &format!("/api/console/experiments/{id}"),
        Some(body),
        Scope::ExperimentsManage,
        SIMULATIONS_TIMEOUT,
    )
    .await
}

pub async fn experiment_delete(
    State(state): State<AppState>,
    Path((name, id)): Path<(String, String)>,
) -> Response {
    if !is_simulation_run_id(&id) {
        return simulation_refusal("Invalid experiment id");
    }
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::DELETE,
        &format!("/api/console/experiments/{id}"),
        None,
        Scope::ExperimentsManage,
        SIMULATIONS_TIMEOUT,
    )
    .await
}

/// Per-variant users and conversations of one experiment. Read scope.
pub async fn experiment_summary(
    State(state): State<AppState>,
    Path((name, id)): Path<(String, String)>,
) -> Response {
    if !is_simulation_run_id(&id) {
        return simulation_refusal("Invalid experiment id");
    }
    relay_to_project(
        &state,
        RelayTarget { project: &name, instance: None },
        Method::GET,
        &format!("/api/console/experiments/{id}/summary"),
        None,
        Scope::ExperimentsRead,
        SIMULATIONS_TIMEOUT,
    )
    .await
}
