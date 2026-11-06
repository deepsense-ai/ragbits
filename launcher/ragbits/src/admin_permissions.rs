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
//! A terminal wildcard grants descendants. Each entry declares whether it can be narrowed to
//! projects; a wildcard can be narrowed only if all of its declared descendants can be.
//! `GET /api/permissions` publishes both actions and branches to the role and override editors.

/// One permission: the id stored in a role or an override, and what the console shows for it.
#[derive(Clone, Copy, Debug, serde::Serialize)]
pub struct PermissionInfo {
    pub id: &'static str,
    /// The heading the role builder files it under. Ordering of the catalogue is the ordering of
    /// the form, so entries are grouped here rather than sorted in the browser.
    pub group: &'static str,
    pub label: &'static str,
    pub help: &'static str,
    /// Whether this permission may be narrowed to named projects. False means launcher-wide or
    /// nothing — see the module note.
    pub scopable: bool,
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
pub const SIMULATIONS_READ: &str = "admin:simulations:read";
pub const SIMULATIONS_RUN: &str = "admin:simulations:run";
pub const PROJECTS_READ: &str = "admin:projects:read";
pub const PROJECTS_OPERATE: &str = "admin:projects:operate";
pub const FEATURES_READ: &str = "admin:features:read";
pub const FEATURES_MANAGE: &str = "admin:features:manage";
pub const PETS_READ: &str = "admin:pets:read";
pub const PETS_MANAGE: &str = "admin:pets:manage";
pub const TOOLS_READ: &str = "admin:tools:read";
pub const TOOLS_RUN: &str = "admin:tools:run";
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
        id: VECTOR_STORE_READ,
        group: "Vector store",
        label: "Read vector indexes",
        help: "List indexes, browse records and search vectors in configured tenants.",
        scopable: true,
    },
    PermissionInfo {
        id: VECTOR_STORE_MANAGE,
        group: "Vector store",
        label: "Manage vector indexes",
        help: "Create and delete indexes, store and delete vector records.",
        scopable: true,
    },
    PermissionInfo {
        id: WORKFLOWS_READ,
        group: "Workflows",
        label: "Read workflows",
        help: "View workflow configuration, run history and success rates.",
        scopable: true,
    },
    PermissionInfo {
        id: WORKFLOWS_MANAGE,
        group: "Workflows",
        label: "Configure workflows",
        help: "Enable, disable and edit workflow configuration.",
        scopable: true,
    },
    PermissionInfo {
        id: WORKFLOWS_RUN,
        group: "Workflows",
        label: "Run workflows",
        help: "Manually execute workflows, including their external actions.",
        scopable: true,
    },
    PermissionInfo {
        id: SIMULATIONS_READ,
        group: "Simulations",
        label: "Read simulations",
        help: "See a project's simulation targets and the transcripts and results of its runs.",
        scopable: true,
    },
    PermissionInfo {
        id: SIMULATIONS_RUN,
        group: "Simulations",
        label: "Run simulations",
        help: "Start and cancel simulated conversations against a project's test targets, using \
               the project's model budget.",
        scopable: true,
    },
    PermissionInfo {
        id: PETS_READ,
        group: "Pets",
        label: "Read pets",
        help: "Preview pets and read a person's collection.",
        scopable: true,
    },
    PermissionInfo {
        id: PETS_MANAGE,
        group: "Pets",
        label: "Manage pet unlocks",
        help: "Grant or revoke a person's pets and restore achievement access.",
        scopable: true,
    },
    // A project's declared tools (ADR 0169): a call runs the tool for real, against the
    // integrations it reaches on the operator's behalf, so running is its own permission.
    PermissionInfo {
        id: TOOLS_READ,
        group: "Tools",
        label: "Read tools",
        help: "See the tools a project declares: what each one does and the arguments it takes.",
        scopable: true,
    },
    PermissionInfo {
        id: TOOLS_RUN,
        group: "Tools",
        label: "Run tools",
        help: "Call a project's tools directly with chosen arguments, as yourself. A call reaches \
               the tool's live integrations and can send, write or spend.",
        scopable: true,
    },
    // The channels a project added (ADR 0181): what each is configured with, never a credential.
    PermissionInfo {
        id: CHANNELS_READ,
        group: "Channels",
        label: "Read channels",
        help: "See the channels a project serves — web, Slack — how each is configured, the URLs \
               and files another system must be given, and what is wrong with it.",
        scopable: true,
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
        scopable: true,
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
        scopable: true,
    },
    PermissionInfo {
        id: CHANNELS_MEMORY_MANAGE,
        group: "Channels",
        label: "Forget location memory",
        help: "Delete entries from a shared location's memory. The agent no longer recalls them in \
               that location. Needs Read location memory to find them.",
        scopable: true,
    },
    PermissionInfo {
        id: PROJECTS_READ,
        group: "Projects",
        label: "Read projects",
        help: "See the overview, the registry, the plugin list and a project's details.",
        scopable: true,
    },
    PermissionInfo {
        id: PROJECTS_OPERATE,
        group: "Projects",
        label: "Start and stop projects",
        scopable: true,
        help: "Start or stop a project's server.",
    },
    // A project's runtime feature flags (ADR 0166) sit with the projects: switching one is
    // operating the project, like starting and stopping it, and the switch is on the Plugins page.
    PermissionInfo {
        id: FEATURES_READ,
        group: "Projects",
        label: "Read feature flags",
        help: "See which of a project's extensions sit behind a feature flag, whether each is on, \
               and who last switched it.",
        scopable: true,
    },
    PermissionInfo {
        id: FEATURES_MANAGE,
        group: "Projects",
        label: "Switch feature flags",
        help: "Turn a flagged extension of a project on or off while it runs. Off, its routes, \
               turn hooks and tools are gone for every user until it is switched back.",
        scopable: true,
    },
    PermissionInfo {
        id: LOGS_READ,
        group: "Logs",
        label: "Read logs",
        help: "Read a project's launcher-side log.",
        scopable: true,
    },
    PermissionInfo {
        id: CONVERSATIONS_READ,
        group: "Conversation history",
        label: "Read conversation history",
        help: "Read what users and the agent said: conversation transcripts and their attachments, \
               the conversation lists, and the raw history-table browser, for the permitted \
               projects. Not offered where the deployment withholds conversation content.",
        scopable: true,
    },
    // What users chose to send the team (ADR 0231): reading it is not reading their conversations,
    // so it is its own permission; a report's link to its conversation still needs the one above.
    PermissionInfo {
        id: REPORTS_READ,
        group: "Reports",
        label: "Read reports",
        help: "Read the reports and ratings users filed, with what each filer chose to share.",
        scopable: true,
    },
    PermissionInfo {
        id: REPORTS_TRIAGE,
        group: "Reports",
        label: "Triage reports",
        help: "Move a filed report through the triage lifecycle — accept it, mark it done or \
               decline it — and leave a note saying why. Needs Read reports to find them.",
        scopable: true,
    },
    PermissionInfo {
        id: ANALYTICS_QUERY,
        group: "Analytics",
        label: "Ask the analytics agent",
        help: "Generate analytics queries using the project's model budget.",
        scopable: true,
    },
    PermissionInfo {
        id: ANALYTICS_READ,
        group: "Analytics",
        label: "Read analytics",
        help: "Read usage totals, the hourly pulse, per-turn analytics facts, application dataset \
               rows and saved dashboard layouts — ids, measures and labels, never what was said.",
        scopable: true,
    },
    PermissionInfo {
        id: ANALYTICS_LAYOUTS_WRITE,
        group: "Analytics",
        label: "Save dashboard layouts",
        help: "Save and delete the shared and personal dashboard layouts for a project.",
        scopable: true,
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
        scopable: true,
    },
    PermissionInfo {
        id: ANNOTATIONS_MANAGE,
        group: "Analytics",
        label: "Manage annotation dimensions",
        help: "Create, edit, disable and delete a project's annotation dimensions. A dimension's \
               prompt is sent to a model on every turn of every conversation.",
        scopable: true,
    },
    PermissionInfo {
        id: PROJECT_USERS_READ,
        group: "Project users",
        label: "Read project users",
        help: "See who has access to a project, and how they sign in.",
        scopable: true,
    },
    PermissionInfo {
        id: PROJECT_USERS_MANAGE,
        group: "Project users",
        label: "Manage project users",
        help: "Add a project's users, change their roles, disable them, reset their passwords.",
        scopable: true,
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
        scopable: true,
    },
    PermissionInfo {
        id: PROJECT_SCOPES_MANAGE,
        group: "Project users",
        label: "Manage project scopes",
        help: "Change what a project role confers and grant or deny scopes to a project's users. \
               The catalog itself is the application's code and cannot be edited here.",
        scopable: true,
    },
    PermissionInfo {
        id: CONSOLE_USERS_READ,
        group: "Console",
        label: "Read console users",
        help: "See who can sign in to this console, and what they hold.",
        scopable: false,
    },
    PermissionInfo {
        id: CONSOLE_USERS_MANAGE,
        group: "Console",
        label: "Manage console users",
        help: "Create console users, assign their role, grant or revoke permissions for one \
               person, disable, delete, reset passwords.",
        scopable: false,
    },
    PermissionInfo {
        id: CONSOLE_ROLES_MANAGE,
        group: "Console",
        label: "Manage roles",
        help: "Build, edit and delete the roles console users are assigned.",
        scopable: false,
    },
];

/// The catalogue entry for `id`, or `None` when nothing declares it.
#[cfg(test)]
pub fn lookup(id: &str) -> Option<&'static PermissionInfo> {
    CATALOGUE.iter().find(|entry| entry.id == id)
}

/// Whether `id` may be narrowed to named projects. An unknown id answers `false`, which is the
/// safe direction: the caller is about to refuse it anyway.
pub fn is_scopable(id: &str) -> bool {
    let entries: Vec<_> = CATALOGUE.iter().filter(|entry| matches(id, entry.id)).collect();
    !entries.is_empty() && entries.iter().all(|entry| entry.scopable)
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
    fn the_governing_permissions_are_declared_and_launcher_wide() {
        for id in GOVERNING {
            let entry = lookup(id).expect("a governing permission is missing from the catalogue");
            assert!(!entry.scopable, "{id} must be launcher-wide: it governs the launcher itself");
        }
    }

    /// Both simulation permissions gate routes with the project in the path, so each is narrowable
    /// to named projects, and on its own: holding one never implies the other.
    #[test]
    fn the_simulation_permissions_are_declared_separately_and_scopable() {
        for id in [SIMULATIONS_READ, SIMULATIONS_RUN] {
            let entry = lookup(id).expect("a simulation permission is missing from the catalogue");
            assert!(entry.scopable, "{id} must be narrowable to projects");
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

/// An extension's wire declaration, or an owned copy of a built-in route gate.
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct Declaration {
    pub id: String,
    pub group: String,
    pub label: String,
    pub help: String,
    pub scopable: bool,
}

pub fn built_in_catalogue() -> Vec<Declaration> {
    CATALOGUE
        .iter()
        .map(|entry| Declaration {
            id: entry.id.into(),
            group: entry.group.into(),
            label: entry.label.into(),
            help: entry.help.into(),
            scopable: entry.scopable,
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
        let scopable = descendants.iter().all(|entry| entry.scopable);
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
            scopable,
        });
    }
    entries.sort_by(|a, b| (&a.group, &a.id).cmp(&(&b.group, &b.id)));
    entries
}

const EXTENSION_CATALOGUE: redb::TableDefinition<&str, &str> =
    redb::TableDefinition::new("admin/extension_permissions");

/// Refresh from the signed host surface; retain the last declarations while the project is stopped.
pub async fn catalogue(state: &crate::server::AppState) -> anyhow::Result<Vec<Declaration>> {
    let (project, withheld) = {
        let config = state.config.read().await;
        let project =
            config.projects.iter().next().map(|(name, record)| (name.clone(), record.clone()));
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
                            && seen.insert(entry.id.clone())
                            && entry.scopable,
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
                Err(redb::TableError::TableDoesNotExist(_)) => return Ok(Vec::new()),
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
        state.config.write().await.projects.insert("travel".into(), record.clone());
        let entries = catalogue(&state).await.unwrap();
        assert!(entries.iter().any(|entry| entry.id == "admin:custom:read"));
        assert!(entries.iter().any(|entry| entry.id == "admin:custom:*" && entry.scopable));
        assert!(entries.iter().any(|entry| entry.id == "admin:*" && !entry.scopable));
        crate::admin_roles::valid_grants_with_catalogue(
            &[crate::admin_roles::Grant {
                permission: "admin:custom:*".into(),
                projects: Some(vec!["travel".into()]),
            }],
            &entries,
        )
        .unwrap();
        state.provider.stop("travel", &record).await.unwrap();
        task.abort();
        let cached = catalogue(&state).await.unwrap();
        assert!(cached.iter().any(|entry| entry.id == "admin:custom:read"));
    }
}
