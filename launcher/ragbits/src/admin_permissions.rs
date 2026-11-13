//! The console permission catalogue: every distinct thing a console user may be allowed to do
//! (ADR 0067).
//!
//! **The catalogue is code and the roles are data.** A permission is the name of a route gate, so
//! it can only be created by adding a gate — an operator who could invent one would be building a
//! role that grants nothing, and the console would be telling them a comforting lie about who can
//! reach what. Roles, by contrast, are rows an operator writes freely (`crate::admin_roles`): they
//! are combinations of these names, and a combination is exactly the thing that has no fixed set.
//!
//! Built-in route gates below and signed extension declarations form one catalogue (ADR 0195).
//! A terminal wildcard grants descendants. A launcher runs one project (ADR 0240), so a permission
//! is held or not — nothing narrows it to projects. `GET /api/permissions` publishes both actions
//! and branches to the role and override editors.

/// One permission: the id stored in a role or an override, and what the console shows for it.
#[derive(Clone, Copy, Debug, serde::Serialize)]
pub struct PermissionInfo {
    pub id: &'static str,
    /// The heading the role builder files it under. Ordering of the catalogue is the ordering of
    /// the form, so entries are grouped here rather than sorted in the browser.
    pub group: &'static str,
    pub label: &'static str,
    pub help: &'static str,
}

// --- the ids, as constants -----------------------------------------------------------------------
//
// Route gates name these constants rather than string literals, so a typo is a compile error
// instead of a route nobody can reach.

pub const VECTOR_STORE_READ: &str = "admin:vector_store:read";
pub const VECTOR_STORE_MANAGE: &str = "admin:vector_store:manage";
pub const WORKFLOWS_READ: &str = "admin:workflows:read";
pub const WORKFLOWS_MANAGE: &str = "admin:workflows:manage";
pub const WORKFLOWS_RUN: &str = "admin:workflows:run";
pub const EVALUATIONS_READ: &str = "admin:evaluations:read";
pub const EVALUATIONS_MANAGE: &str = "admin:evaluations:manage";
pub const EVALUATIONS_RUN: &str = "admin:evaluations:run";
/// A/B experiments (`rb2-experiments`): read lists experiments and their per-variant summary;
/// manage creates, edits, starts, stops and deletes one. Neither reads conversation content.
pub const EXPERIMENTS_READ: &str = "admin:experiments:read";
pub const EXPERIMENTS_MANAGE: &str = "admin:experiments:manage";
pub const SIMULATIONS_READ: &str = "admin:simulations:read";
pub const SIMULATIONS_RUN: &str = "admin:simulations:run";
pub const PROJECTS_READ: &str = "admin:projects:read";
pub const PROJECTS_OPERATE: &str = "admin:projects:operate";
pub const FEATURES_READ: &str = "admin:features:read";
pub const FEATURES_MANAGE: &str = "admin:features:manage";
/// A project's app config (ADR 0279): read lists every value the application declared and where it
/// came from; manage sets or resets the ones its class marked editable.
pub const CONFIG_READ: &str = "admin:config:read";
pub const CONFIG_MANAGE: &str = "admin:config:manage";
pub const PETS_READ: &str = "admin:pets:read";
pub const PETS_MANAGE: &str = "admin:pets:manage";
pub const TOOLS_READ: &str = "admin:tools:read";
pub const TOOLS_RUN: &str = "admin:tools:run";
pub const SUBAGENTS_READ: &str = "admin:subagents:read";
pub const SUBAGENTS_RUN: &str = "admin:subagents:run";
pub const CHANNELS_READ: &str = "admin:channels:read";
pub const CHANNELS_MANAGE: &str = "admin:channels:manage";
/// What a shared location remembers, and forgetting one entry of it (ADR 0209) — each its own gate,
/// apart from managing the location, because memory is content.
pub const CHANNELS_MEMORY_READ: &str = "admin:channels:memory:read";
pub const CHANNELS_MEMORY_MANAGE: &str = "admin:channels:memory:manage";
pub const LOGS_READ: &str = "admin:logs:read";
/// Conversation content: transcripts, their blobs, the conversation indexes and the history-table
/// browser. Never granted by a built-in role below Administrator, and withheld from every principal
/// on a deployment whose `[project]` sets `withhold_conversations` (ADR 0231).
pub const CONVERSATIONS_READ: &str = "admin:conversations:read";
pub const REPORTS_READ: &str = "admin:reports:read";
pub const REPORTS_TRIAGE: &str = "admin:reports:triage";
pub const ANALYTICS_QUERY: &str = "admin:analytics:query";
pub const ANALYTICS_READ: &str = "admin:analytics:read";
pub const ANALYTICS_LAYOUTS_WRITE: &str = "admin:analytics:layouts:write";
pub const ANNOTATIONS_READ: &str = "admin:annotations:read";
pub const ANNOTATIONS_MANAGE: &str = "admin:annotations:manage";
pub const PROJECT_USERS_READ: &str = "admin:auth:users:read";
pub const PROJECT_USERS_MANAGE: &str = "admin:auth:users:manage";
pub const PROJECT_SCOPES_READ: &str = "admin:permissions:read";
pub const PROJECT_SCOPES_MANAGE: &str = "admin:permissions:manage";
pub const CONSOLE_USERS_READ: &str = "admin:console:users:read";
pub const CONSOLE_USERS_MANAGE: &str = "admin:console:users:manage";
pub const CONSOLE_ROLES_MANAGE: &str = "admin:console:roles:manage";

/// The two permissions that, together, can restore any other: managing console users and managing
/// roles. A launcher may never be left without one enabled account holding both, which is the
/// invariant `crate::admin_accounts::someone_can_still_govern` enforces inside the write
/// transaction — the successor to "at least one enabled admin".
///
/// Both, not either: managing users without managing roles can only assign roles that already
/// exist, and managing roles without managing users can only edit roles nobody can be moved onto.
/// Losing either half strands the launcher just as surely.
pub const GOVERNING: &[&str] = &[CONSOLE_USERS_MANAGE, CONSOLE_ROLES_MANAGE];

/// What a deployment withholding conversation content (`[project] withhold_conversations`,
/// ADR 0231) takes out of the catalogue and denies to every principal, whatever they were granted.
pub const WITHHELD_WITH_CONVERSATIONS: &[&str] = &[CONVERSATIONS_READ];

/// Whether `id` names a permission the deployment withholds — the permission itself, or a branch
/// below `admin:*` that holds nothing else (`admin:conversations:*`).
pub fn is_withheld(id: &str) -> bool {
    let id = canonical(id);
    WITHHELD_WITH_CONVERSATIONS.iter().any(|withheld| {
        id == *withheld
            || (id != "admin:*"
                && matches(&id, withheld)
                && CATALOGUE.iter().all(|entry| {
                    !matches(&id, entry.id) || WITHHELD_WITH_CONVERSATIONS.contains(&entry.id)
                }))
    })
}

/// The whole catalogue, in the order the role builder renders it.
pub const CATALOGUE: &[PermissionInfo] = &[
    PermissionInfo {
        id: EVALUATIONS_READ,
        group: "Evaluations",
        label: "Read production evaluations",
        help: "Read definitions and scores. Also requires conversation read access.",
    },
    PermissionInfo {
        id: EVALUATIONS_MANAGE,
        group: "Evaluations",
        label: "Configure production evaluations",
        help: "Save selection filters and metric checks. Also requires conversation read access.",
    },
    PermissionInfo {
        id: EVALUATIONS_RUN,
        group: "Evaluations",
        label: "Run production evaluations",
        help: "Queue and cancel evaluations of production conversations. Also requires conversation read access.",
    },
    PermissionInfo {
        id: EXPERIMENTS_READ,
        group: "Experiments",
        label: "Read experiments",
        help: "List A/B experiments, their segments and how many users and conversations each variant has.",
    },
    PermissionInfo {
        id: EXPERIMENTS_MANAGE,
        group: "Experiments",
        label: "Configure experiments",
        help: "Create, edit, start, stop and delete experiments that split new conversations across agents.",
    },
    PermissionInfo {
        id: VECTOR_STORE_READ,
        group: "Vector store",
        label: "Read vector indexes",
        help: "List indexes, browse records and search vectors in configured tenants.",
    },
    PermissionInfo {
        id: VECTOR_STORE_MANAGE,
        group: "Vector store",
        label: "Manage vector indexes",
        help: "Create and delete indexes, store and delete vector records.",
    },
    PermissionInfo {
        id: WORKFLOWS_READ,
        group: "Workflows",
        label: "Read workflows",
        help: "View workflow configuration, run history and success rates.",
    },
    PermissionInfo {
        id: WORKFLOWS_MANAGE,
        group: "Workflows",
        label: "Configure workflows",
        help: "Enable, disable and edit workflow configuration.",
    },
    PermissionInfo {
        id: WORKFLOWS_RUN,
        group: "Workflows",
        label: "Run workflows",
        help: "Manually execute workflows, including their external actions.",
    },
    PermissionInfo {
        id: SIMULATIONS_READ,
        group: "Simulations",
        label: "Read simulations",
        help: "See a project's simulation targets and the transcripts and results of its runs.",
    },
    PermissionInfo {
        id: SIMULATIONS_RUN,
        group: "Simulations",
        label: "Run simulations",
        help: "Start and cancel simulated conversations against a project's test targets, using \
               the project's model budget.",
    },
    PermissionInfo {
        id: PETS_READ,
        group: "Pets",
        label: "Read pets",
        help: "Preview pets and read a person's collection.",
    },
    PermissionInfo {
        id: PETS_MANAGE,
        group: "Pets",
        label: "Manage pet unlocks",
        help: "Grant or revoke a person's pets and restore achievement access.",
    },
    // A project's declared tools (ADR 0169): a call runs the tool for real, against the
    // integrations it reaches on the operator's behalf, so running is its own permission.
    PermissionInfo {
        id: TOOLS_READ,
        group: "Tools",
        label: "Read tools",
        help: "See the tools a project declares: what each one does and the arguments it takes.",
    },
    PermissionInfo {
        id: TOOLS_RUN,
        group: "Tools",
        label: "Run tools",
        help: "Call a project's tools directly with chosen arguments, as yourself. A call reaches \
               the tool's live integrations and can send, write or spend.",
    },
    // A project's registered sub-agents: a run drives the sub-agent for real — its model and the
    // tools it reaches — on the operator's behalf, so running is its own permission, as for tools.
    PermissionInfo {
        id: SUBAGENTS_READ,
        group: "Sub-agents",
        label: "Read sub-agents",
        help: "See the sub-agents a project registers: what each one does, the input it takes and \
               the output it returns.",
    },
    PermissionInfo {
        id: SUBAGENTS_RUN,
        group: "Sub-agents",
        label: "Run sub-agents",
        help: "Run a project's sub-agents directly with chosen input, as yourself. A run spends the \
               project's model budget and reaches the sub-agent's tools, which can send, write or \
               spend.",
    },
    // The channels a project added (ADR 0181): what each is configured with, never a credential.
    PermissionInfo {
        id: CHANNELS_READ,
        group: "Channels",
        label: "Read channels",
        help: "See the channels a project serves — web, Slack — how each is configured, the URLs \
               and files another system must be given, and what is wrong with it.",
    },
    // Which shared locations a channel answers in, as whom and with what (ADR 0198).
    PermissionInfo {
        id: CHANNELS_MANAGE,
        group: "Channels",
        label: "Manage channel locations",
        help: "Enable or disable the agent in a shared location — a Slack channel or group DM — and \
               bind or unbind the connections it uses. Everyone in an enabled location talks to the \
               agent as the location. Changing the location's roles also needs Manage project users, and \
               its scopes Manage project scopes, for the same project.",
    },
    // A location's memory (ADR 0209): reading it is reading content the location's speakers left there,
    // and forgetting an entry is a write — neither comes with managing the location.
    PermissionInfo {
        id: CHANNELS_MEMORY_READ,
        group: "Channels",
        label: "Read location memory",
        help:
            "See what a shared location — a Slack channel or group DM — remembers. Never a person's \
               memory. Needs Read channels for the same project too.",
    },
    PermissionInfo {
        id: CHANNELS_MEMORY_MANAGE,
        group: "Channels",
        label: "Forget location memory",
        help: "Delete entries from a shared location's memory. The agent no longer recalls them in \
               that location. Needs Read location memory to find them.",
    },
    PermissionInfo {
        id: PROJECTS_READ,
        group: "Projects",
        label: "Read projects",
        help: "See the overview, the registry, the plugin list and a project's details.",
    },
    PermissionInfo {
        id: PROJECTS_OPERATE,
        group: "Projects",
        label: "Start and stop projects",
        help: "Start or stop a project's server.",
    },
    // A project's runtime feature flags (ADR 0166) sit with the project: switching one is
    // operating the project, like starting and stopping it, and the switch is on the Plugins page.
    PermissionInfo {
        id: FEATURES_READ,
        group: "Projects",
        label: "Read feature flags",
        help: "See which of a project's extensions sit behind a feature flag, whether each is on, \
               and who last switched it.",
    },
    PermissionInfo {
        id: FEATURES_MANAGE,
        group: "Projects",
        label: "Switch feature flags",
        help: "Turn a flagged extension of a project on or off while it runs. Off, its routes, \
               turn hooks and tools are gone for every user until it is switched back.",
    },
    // A project's app config (ADR 0279) sits with the project for the same reason its feature flags
    // do: changing a value while it runs is operating it.
    PermissionInfo {
        id: CONFIG_READ,
        group: "Projects",
        label: "Read app config",
        help: "See every value a project's app config declares, where each came from (the console, \
               the environment or its default) and who last changed it. Secrets show only whether \
               they are set.",
    },
    PermissionInfo {
        id: CONFIG_MANAGE,
        group: "Projects",
        label: "Change app config",
        help: "Set or reset the values a project's app config marks editable, while it runs. The \
               new value applies to the running server at once.",
    },
    PermissionInfo {
        id: LOGS_READ,
        group: "Logs",
        label: "Read logs",
        help: "Read a project's launcher-side log.",
    },
    PermissionInfo {
        id: CONVERSATIONS_READ,
        group: "Conversation history",
        label: "Read conversation history",
        help: "Read what users and the agent said: conversation transcripts and their attachments, \
               the conversation lists, and the raw history-table browser, for the permitted \
               projects. Not offered where the deployment withholds conversation content.",
    },
    // What users chose to send the team (ADR 0231): reading it is not reading their conversations,
    // so it is its own permission; a report's link to its conversation still needs the one above.
    PermissionInfo {
        id: REPORTS_READ,
        group: "Reports",
        label: "Read reports",
        help: "Read the reports and ratings users filed, with what each filer chose to share.",
    },
    PermissionInfo {
        id: REPORTS_TRIAGE,
        group: "Reports",
        label: "Triage reports",
        help: "Move a filed report through the triage lifecycle — accept it, mark it done or \
               decline it — and leave a note saying why. Needs Read reports to find them.",
    },
    PermissionInfo {
        id: ANALYTICS_QUERY,
        group: "Analytics",
        label: "Ask the analytics agent",
        help: "Generate analytics queries using the project's model budget.",
    },
    PermissionInfo {
        id: ANALYTICS_READ,
        group: "Analytics",
        label: "Read analytics",
        help: "Read usage totals, the hourly pulse, per-turn analytics facts, application dataset \
               rows and saved dashboard layouts — ids, measures and labels, never what was said.",
    },
    PermissionInfo {
        id: ANALYTICS_LAYOUTS_WRITE,
        group: "Analytics",
        label: "Save dashboard layouts",
        help: "Save and delete the shared and personal dashboard layouts for a project.",
    },
    // Grouped with Analytics rather than given a group of their own: a dimension exists to be
    // counted, and the labels it writes are read on the Analytics page. `each_group_is_contiguous`
    // is why these sit here rather than at the end of the catalogue.
    PermissionInfo {
        id: ANNOTATIONS_READ,
        group: "Analytics",
        label: "Read annotation dimensions",
        help: "See a project's configured annotation dimensions — their labels, and the prompts \
               their classifiers run.",
    },
    PermissionInfo {
        id: ANNOTATIONS_MANAGE,
        group: "Analytics",
        label: "Manage annotation dimensions",
        help: "Create, edit, disable and delete a project's annotation dimensions. A dimension's \
               prompt is sent to a model on every turn of every conversation.",
    },
    PermissionInfo {
        id: PROJECT_USERS_READ,
        group: "Project users",
        label: "Read project users",
        help: "See who has access to a project, and how they sign in.",
    },
    PermissionInfo {
        id: PROJECT_USERS_MANAGE,
        group: "Project users",
        label: "Manage project users",
        help: "Add a project's users, change their roles, disable them, reset their passwords.",
    },
    // A project's *scopes* — the application-declared permissions its own routes and tools gate
    // on (ADR 0103) — sit with project users rather than with console roles: they describe what a
    // project's users hold, and never what a console user may do here (ADR 0107).
    PermissionInfo {
        id: PROJECT_SCOPES_READ,
        group: "Project users",
        label: "Read project scopes",
        help: "See a project's scope catalog, what each project role confers, and which users \
               hold a scope directly.",
    },
    PermissionInfo {
        id: PROJECT_SCOPES_MANAGE,
        group: "Project users",
        label: "Manage project scopes",
        help: "Change what a project role confers and grant or deny scopes to a project's users. \
               The catalog itself is the application's code and cannot be edited here.",
    },
    PermissionInfo {
        id: CONSOLE_USERS_READ,
        group: "Console",
        label: "Read console users",
        help: "See who can sign in to this console, and what they hold.",
    },
    PermissionInfo {
        id: CONSOLE_USERS_MANAGE,
        group: "Console",
        label: "Manage console users",
        help: "Create console users, assign their role, grant or revoke permissions for one \
               person, disable, delete, reset passwords.",
    },
    PermissionInfo {
        id: CONSOLE_ROLES_MANAGE,
        group: "Console",
        label: "Manage roles",
        help: "Build, edit and delete the roles console users are assigned.",
    },
];

/// The catalogue entry for `id`, or `None` when nothing declares it.
#[cfg(test)]
pub fn lookup(id: &str) -> Option<&'static PermissionInfo> {
    CATALOGUE.iter().find(|entry| entry.id == id)
}

/// Read old stored grants without taking access away during the namespace migration.
pub fn canonical(id: &str) -> String {
    if id.starts_with("admin:") || id == "*" {
        id.to_owned()
    } else {
        let id = id.replace('.', ":");
        let id =
            id.replace("project_users:", "auth:users:").replace("project_scopes:", "permissions:");
        format!("admin:{id}")
    }
}

/// A wildcard covers descendants at a colon boundary. Interior wildcards are never accepted.
pub fn matches(grant: &str, permission: &str) -> bool {
    let grant = canonical(grant);
    let permission = canonical(permission);
    grant == permission
        || grant == "*"
        || grant
            .strip_suffix(":*")
            .is_some_and(|prefix| permission.starts_with(&format!("{prefix}:")))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Two entries with one id would make `lookup` order-dependent, and the console would render a
    /// duplicate tick-box that writes whichever the server happened to find.
    #[test]
    fn every_permission_id_appears_once() {
        let mut seen: Vec<&str> = CATALOGUE.iter().map(|entry| entry.id).collect();
        let total = seen.len();
        seen.sort_unstable();
        seen.dedup();
        assert_eq!(seen.len(), total, "the catalogue holds a duplicate id");
    }

    /// The governing pair is what the lockout invariant is expressed in. A rename here that did
    /// not reach the catalogue would leave the invariant asking about a permission no role can
    /// hold — and every account would look like it could not govern.
    #[test]
    fn the_governing_permissions_are_declared() {
        for id in GOVERNING {
            lookup(id).expect("a governing permission is missing from the catalogue");
        }
    }

    /// Both simulation permissions are declared on their own: holding one never implies the other.
    #[test]
    fn the_simulation_permissions_are_declared_separately() {
        for id in [SIMULATIONS_READ, SIMULATIONS_RUN] {
            let entry = lookup(id).expect("a simulation permission is missing from the catalogue");
            assert_eq!(entry.group, "Simulations");
        }
        assert_ne!(SIMULATIONS_READ, SIMULATIONS_RUN);
    }

    /// The console renders the catalogue in the order it arrives, grouped by `group`. Entries of
    /// one group scattered through the list would render as two headings with the same name.
    #[test]
    fn each_group_is_contiguous() {
        let mut seen: Vec<&str> = Vec::new();
        for entry in CATALOGUE {
            if seen.last() != Some(&entry.group) {
                assert!(!seen.contains(&entry.group), "group {:?} is split in two", entry.group);
                seen.push(entry.group);
            }
        }
    }
}

/// An extension's wire declaration, or an owned copy of a built-in route gate. A `scopable` key an
/// extension still sends is ignored: nothing narrows a permission to projects.
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct Declaration {
    pub id: String,
    pub group: String,
    pub label: String,
    pub help: String,
}

pub fn built_in_catalogue() -> Vec<Declaration> {
    CATALOGUE
        .iter()
        .map(|entry| Declaration {
            id: entry.id.into(),
            group: entry.group.into(),
            label: entry.label.into(),
            help: entry.help.into(),
        })
        .collect()
}

/// The catalogue includes known wildcard branches, so both role and per-user editors offer them.
pub fn with_wildcards(mut entries: Vec<Declaration>) -> Vec<Declaration> {
    let mut branches = std::collections::BTreeSet::new();
    for entry in &entries {
        let mut prefix = entry.id.as_str();
        while let Some((parent, _)) = prefix.rsplit_once(':') {
            branches.insert(format!("{parent}:*"));
            prefix = parent;
        }
    }
    for id in branches {
        let descendants: Vec<_> = entries
            .iter()
            .filter(|entry| !entry.id.ends_with(":*") && matches(&id, &entry.id))
            .collect();
        let group = if id == "admin:*" {
            "All console permissions".to_owned()
        } else {
            descendants.first().map(|entry| entry.group.clone()).unwrap_or_default()
        };
        entries.push(Declaration {
            label: id.clone(),
            help: format!(
                "Every permission under {} (including future actions).",
                id.trim_end_matches('*')
            ),
            id,
            group,
        });
    }
    entries.sort_by(|a, b| (&a.group, &a.id).cmp(&(&b.group, &b.id)));
    entries
}

use crate::store::ReadableTable as _;

const EXTENSION_CATALOGUE: crate::store::TableDefinition<&str, &str> =
    crate::store::TableDefinition::new("admin/extension_permissions");

/// Refresh from the signed host surface; retain the last declarations while the project is stopped.
pub async fn catalogue(state: &crate::server::AppState) -> anyhow::Result<Vec<Declaration>> {
    let (project, withheld) = {
        let config = state.config.read().await;
        let project = config.project.clone().map(|project| (project.name, project.record));
        (project, config.withholds_conversations())
    };
    let mut fresh = None;
    if let Some((name, record)) = project {
        if let Some(instance) = state.provider.healthy_upstream(&name, &record).await {
            if let Some(body) = crate::admin::fetch_agent_json(
                &state.client,
                &instance.upstream,
                "/api/console/feature-config",
                Some(&state.identity.mint(&instance.id, crate::identity::Scope::FeaturesRead)),
                std::time::Duration::from_secs(5),
            )
            .await
            {
                let entries: Vec<Declaration> = serde_json::from_value(
                    body.get("permissions").cloned().unwrap_or_else(|| serde_json::json!([])),
                )?;
                let mut seen = std::collections::BTreeSet::new();
                for entry in &entries {
                    let parts: Vec<_> = entry.id.split(':').collect();
                    anyhow::ensure!(
                        parts.len() >= 3
                            && parts[0] == "admin"
                            && parts.iter().all(|part| !part.is_empty()
                                && part.chars().all(|c| c.is_ascii_lowercase()
                                    || c.is_ascii_digit()
                                    || c == '_'
                                    || c == '-'))
                            && seen.insert(entry.id.clone()),
                        "invalid extension console permission {:?}",
                        entry.id
                    );
                }
                fresh = Some(entries);
            }
        }
    }
    let registry = state.registry.clone();
    let extensions = tokio::task::spawn_blocking(move || -> anyhow::Result<Vec<Declaration>> {
        if let Some(entries) = fresh {
            let encoded = serde_json::to_string(&entries)?;
            let txn = registry.database().begin_write()?;
            txn.open_table(EXTENSION_CATALOGUE)?.insert("current", encoded.as_str())?;
            txn.commit()?;
            Ok(entries)
        } else {
            let txn = registry.database().begin_read()?;
            let table = match txn.open_table(EXTENSION_CATALOGUE) {
                Ok(table) => table,
                Err(crate::store::TableError::TableDoesNotExist(_)) => return Ok(Vec::new()),
                Err(error) => return Err(error.into()),
            };
            table
                .get("current")?
                .map(|value| serde_json::from_str(value.value()))
                .transpose()
                .map(|value| value.unwrap_or_default())
                .map_err(Into::into)
        }
    })
    .await??;
    let mut entries = built_in_catalogue();
    for entry in extensions {
        // A built-in gate and its extension declare the same wire id. Keep its established group.
        if !entries.iter().any(|known| known.id == entry.id) {
            entries.push(entry);
        }
    }
    // A deployment that withholds conversation content offers no tick-box for reading it, so no
    // role or override can be built that grants it (ADR 0231).
    if withheld {
        entries.retain(|entry| !is_withheld(&entry.id));
    }
    Ok(with_wildcards(entries))
}

#[cfg(test)]
mod extension_tests {
    use super::*;
    use axum::{routing::get, Json, Router};
    use serde_json::json;

    #[tokio::test]
    async fn the_extension_catalogue_is_discovered_and_survives_a_stopped_project() {
        let server = Router::new().route("/health", get(|| async { "ok" })).route(
            "/api/console/feature-config",
            get(|headers: hyper::HeaderMap| async move {
                assert!(headers.contains_key(crate::brand::LAUNCHER_TOKEN_HEADER));
                Json(json!({"permissions": [{"id": "admin:custom:read", "group": "Custom",
                    "label": "Read custom", "help": "Inspect custom records", "scopable": true}]}))
            }),
        );
        let listener = tokio::net::TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let task = tokio::spawn(async move { axum::serve(listener, server).await.unwrap() });
        let state = crate::admin_auth::test_state();
        let record: crate::config::ProjectRecord = serde_json::from_value(json!({
            "port": port, "path": ".", "framework": "pydantic_ai", "autostart": false
        }))
        .unwrap();
        if let crate::provider::Provider::Local(local) = state.provider.as_ref() {
            for instance in crate::routing::instances("travel", &record) {
                local.attach_test_process(&instance.id).await;
            }
        }
        state.config.write().await.set_project("travel", record.clone());
        let entries = catalogue(&state).await.unwrap();
        assert!(entries.iter().any(|entry| entry.id == "admin:custom:read"));
        assert!(entries.iter().any(|entry| entry.id == "admin:custom:*"));
        crate::admin_roles::valid_grants_with_catalogue(
            &[crate::admin_roles::Grant { permission: "admin:custom:*".into() }],
            &entries,
        )
        .unwrap();
        state.provider.stop("travel", &record).await.unwrap();
        task.abort();
        let cached = catalogue(&state).await.unwrap();
        assert!(cached.iter().any(|entry| entry.id == "admin:custom:read"));
    }
}
