//! The console permission catalogue: every distinct thing a console user may be allowed to do
//! (ADR 0067).
//!
//! **The catalogue is code and the roles are data.** A permission is the name of a route gate, so
//! it can only be created by adding a gate — an operator who could invent one would be building a
//! role that grants nothing, and the console would be telling them a comforting lie about who can
//! reach what. Roles, by contrast, are rows an operator writes freely (`crate::admin_roles`): they
//! are combinations of these names, and a combination is exactly the thing that has no fixed set.
//!
//! Each entry declares whether it is **scopable** — narrowable to named projects. That is a fact
//! about the routes behind it, not a preference: `logs.read` gates
//! `/api/agents/{name}/logs`, whose project is in the path, while `console.users.manage`
//! gates routes that have no project at all and could only ever be launcher-wide. The console
//! reads this list from `GET /api/permissions` rather than carrying its own copy, so a
//! permission added here reaches the role builder without a second edit in TypeScript.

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

pub const VECTOR_STORE_READ: &str = "vector_store.read";
pub const VECTOR_STORE_MANAGE: &str = "vector_store.manage";
pub const WORKFLOWS_READ: &str = "workflows.read";
pub const WORKFLOWS_MANAGE: &str = "workflows.manage";
pub const WORKFLOWS_RUN: &str = "workflows.run";
pub const SIMULATIONS_READ: &str = "simulations.read";
pub const SIMULATIONS_RUN: &str = "simulations.run";
pub const PROJECTS_READ: &str = "projects.read";
pub const PROJECTS_OPERATE: &str = "projects.operate";
pub const FEATURES_READ: &str = "features.read";
pub const FEATURES_MANAGE: &str = "features.manage";
pub const TOOLS_READ: &str = "tools.read";
pub const TOOLS_RUN: &str = "tools.run";
pub const CHANNELS_READ: &str = "channels.read";
pub const LOGS_READ: &str = "logs.read";
pub const CONVERSATIONS_READ: &str = "conversations.read";
pub const REPORTS_TRIAGE: &str = "reports.triage";
pub const ANALYTICS_QUERY: &str = "analytics.query";
pub const ANALYTICS_READ: &str = "analytics.read";
pub const ANALYTICS_LAYOUTS_WRITE: &str = "analytics.layouts.write";
pub const ANNOTATIONS_READ: &str = "annotations.read";
pub const ANNOTATIONS_MANAGE: &str = "annotations.manage";
pub const PROJECT_USERS_READ: &str = "project_users.read";
pub const PROJECT_USERS_MANAGE: &str = "project_users.manage";
pub const PROJECT_SCOPES_READ: &str = "project_scopes.read";
pub const PROJECT_SCOPES_MANAGE: &str = "project_scopes.manage";
pub const CONSOLE_USERS_READ: &str = "console.users.read";
pub const CONSOLE_USERS_MANAGE: &str = "console.users.manage";
pub const CONSOLE_ROLES_MANAGE: &str = "console.roles.manage";

/// The two permissions that, together, can restore any other: managing console users and managing
/// roles. A launcher may never be left without one enabled account holding both, which is the
/// invariant `crate::admin_accounts::someone_can_still_govern` enforces inside the write
/// transaction — the successor to "at least one enabled admin".
///
/// Both, not either: managing users without managing roles can only assign roles that already
/// exist, and managing roles without managing users can only edit roles nobody can be moved onto.
/// Losing either half strands the launcher just as surely.
pub const GOVERNING: &[&str] = &[CONSOLE_USERS_MANAGE, CONSOLE_ROLES_MANAGE];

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
        help: "Read conversation transcripts, attachments, reports, per-turn Analytics facts and \
               application analytics dataset rows for the permitted projects, including retained \
               records of deleted projects.",
        scopable: true,
    },
    // Grouped with conversation history rather than given a group of its own: a report is read
    // there, beside the conversation it is about, and a group holding one permission is a heading
    // the role builder renders for nothing. `each_group_is_contiguous` is why it sits here.
    PermissionInfo {
        id: REPORTS_TRIAGE,
        group: "Conversation history",
        label: "Triage reports",
        help: "Move a filed report through the triage lifecycle — accept it, mark it done or \
               decline it — and leave a note saying why. Reading reports is part of reading \
               conversation history; this is changing where one stands.",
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
        help: "Read usage totals, the hourly pulse, and saved dashboard layouts.",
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
pub fn lookup(id: &str) -> Option<&'static PermissionInfo> {
    CATALOGUE.iter().find(|entry| entry.id == id)
}

/// Whether `id` is a permission this binary enforces. A role or an override naming anything else
/// is refused at the API rather than stored: a stored name nothing gates would read, in the
/// console, as access somebody has — and grant nothing.
pub fn is_declared(id: &str) -> bool {
    lookup(id).is_some()
}

/// Whether `id` may be narrowed to named projects. An unknown id answers `false`, which is the
/// safe direction: the caller is about to refuse it anyway.
pub fn is_scopable(id: &str) -> bool {
    lookup(id).is_some_and(|entry| entry.scopable)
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
