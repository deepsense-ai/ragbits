//! Console roles: named, operator-built sets of permissions, and the per-user overrides that sit
//! on top of one (ADR 0067).
//!
//! The launcher used to compare three ordered roles — `viewer < manager < admin` — and a route
//! gate was one `>=`. That could not say "the logs for `travel`, nothing else", and it could not
//! say "for one week". This module replaces the ordering with **containment**: a role is a set of
//! [`Grant`]s, each naming a permission from `crate::admin_permissions` and how far it reaches,
//! and a gate asks whether the resolved set contains what the route needs.
//!
//! Three rules the rest of the launcher leans on:
//!
//! - **A missing role grants nothing.** [`resolve`] takes `Option<&RoleRow>` and an absent one
//!   resolves empty rather than erroring — the gate fails closed, and the console renders the
//!   account as holding a role that is gone.
//! - **Deny wins, whatever the order.** Overrides are not applied as a sequence of edits; allows
//!   and denies are collected separately and a deny cancels a matching allow wherever it sits in
//!   the list. An operator cannot reorder their way past a revocation.
//! - **Expiry is evaluated, never swept.** An override past its `expires_at` is skipped by
//!   [`resolve`], which runs on every request, so "until Friday" is correct at 00:00 Saturday with
//!   no background job having run and no launcher restart.
//!
//! The table is additive, so `SCHEMA_VERSION` stays `"1"` for the reason
//! `crate::admin_accounts` records: `check_schema` refuses *any* mismatch, and a bump would strand
//! every existing registry.

use anyhow::{bail, Context, Result};
use redb::{ReadableTable, TableDefinition};

use crate::admin_permissions;
use crate::registry::Registry;

/// Table names carry their module, as every ragbits redb table does (ADR 0014). Values are JSON.
const ROLES: TableDefinition<&str, &str> = TableDefinition::new("admin/roles");

/// The same tolerance `crate::admin_accounts` keeps: a registry written before this table existed
/// has never opened it, and a read transaction on a table that was never created errors. Reading
/// it as empty is what makes the table additive.
macro_rules! read_table {
    ($txn:expr, $def:expr, $absent:expr) => {
        match $txn.open_table($def) {
            Ok(table) => table,
            Err(redb::TableError::TableDoesNotExist(_)) => return Ok($absent),
            Err(err) => return Err(err.into()),
        }
    };
}

/// A role id is a slug: it rides the URL path, unlike a console user's subject, which is usually
/// an address and rides the body (ADR 0067).
const MAX_ID_LENGTH: usize = 64;
const MAX_NAME_LENGTH: usize = 120;
const MAX_DESCRIPTION_LENGTH: usize = 500;
/// A bound on the fan-out of one role or one override list, so a single write cannot make every
/// later request's resolution expensive. Well above any real role.
const MAX_GRANTS: usize = 64;
const MAX_PROJECTS_PER_GRANT: usize = 200;
const MAX_OVERRIDES: usize = 64;

// --- grants ------------------------------------------------------------------------------------

/// One permission, and how far it reaches.
///
/// `projects: None` is "every project, and launcher-wide" — the only shape an unscopable
/// permission may take. `Some(list)` names the projects it reaches and reaches nothing else,
/// *including* nothing launcher-wide: a grant narrowed to `travel` is not authority over the
/// launcher, which is why [`Permissions::allows`] with no project asks for an unscoped grant.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct Grant {
    #[serde(deserialize_with = "read_permission")]
    pub permission: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub projects: Option<Vec<String>>,
}

fn read_permission<'de, D: serde::Deserializer<'de>>(deserializer: D) -> Result<String, D::Error> {
    let id = <String as serde::Deserialize>::deserialize(deserializer)?;
    Ok(admin_permissions::canonical(&id))
}

impl Grant {
    /// Whether this grant reaches `project` — or, with `None`, whether it is launcher-wide.
    fn covers(&self, project: Option<&str>) -> bool {
        match (&self.projects, project) {
            (None, _) => true,
            (Some(named), Some(project)) => named.iter().any(|name| name == project),
            (Some(_), None) => false,
        }
    }

    /// The projects this grant names, or `None` when it reaches everything.
    fn named(&self) -> Option<&[String]> {
        self.projects.as_deref()
    }
}

/// Whether an override adds a permission or takes one away.
#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Effect {
    Allow,
    Deny,
}

/// One permission granted to, or taken from, a single console user on top of their role.
///
/// This is the "for one week" shape: `expires_at` is checked at resolution, so an expired entry
/// stops granting (or stops denying) the moment it passes, without a sweeper and without the
/// holder signing out. `note` is why, in the operator's own words, because a bare extra permission
/// six weeks later is unreadable.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct Override {
    pub effect: Effect,
    #[serde(deserialize_with = "read_permission")]
    pub permission: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub projects: Option<Vec<String>>,
    /// RFC3339, canonicalized on the way in. Absent means it stands until removed.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub expires_at: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub note: Option<String>,
    /// The subject who wrote it. Stamped by the launcher, never taken from the request body.
    #[serde(default)]
    pub granted_by: String,
    #[serde(default)]
    pub granted_at: String,
}

impl Override {
    fn grant(&self) -> Grant {
        Grant { permission: self.permission.clone(), projects: self.projects.clone() }
    }

    /// Whether this override still stands at `now`. An unparseable timestamp counts as expired:
    /// the safe direction for an allow, and for a deny it is a row the API could not have written.
    fn live_at(&self, now: chrono::DateTime<chrono::Utc>) -> bool {
        match &self.expires_at {
            None => true,
            Some(at) => chrono::DateTime::parse_from_rfc3339(at)
                .is_ok_and(|expires| expires.with_timezone(&chrono::Utc) > now),
        }
    }
}

// --- the resolved set ----------------------------------------------------------------------------

/// What one principal may do, resolved from their role and their live overrides.
///
/// Carried on `AdminPrincipal` and recomputed on every request, so a role edit or a revoked
/// override lands on the holder's *next request* rather than at their session's expiry — the
/// property `admin_accounts::resolve_cookie` already promised for the role itself.
#[derive(Clone, Debug, Default, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct Permissions {
    #[serde(default)]
    allow: Vec<Grant>,
    #[serde(default)]
    deny: Vec<Grant>,
}

impl Permissions {
    /// Narrow the signed application assertion to its project. No other project's grants cross.
    pub fn for_project(&self, project: &str) -> Self {
        let filter = |grants: &[Grant]| {
            grants
                .iter()
                .filter(|grant| grant.covers(Some(project)))
                .map(|grant| Grant {
                    permission: admin_permissions::canonical(&grant.permission),
                    projects: None,
                })
                .collect()
        };
        Self { allow: filter(&self.allow), deny: filter(&self.deny) }
    }
    /// Every permission, everywhere. The edge-asserted administrator and the loopback break-glass
    /// principal hold this: ADR 0024 leaves who may administer to the deployment's edge, and
    /// break-glass is a question about host access rather than about a role.
    pub fn all() -> Self {
        Self {
            allow: vec![Grant { permission: "admin:*".into(), projects: None }],
            deny: Vec::new(),
        }
    }

    /// Take `permission` away everywhere, whatever any allow says — how a deployment that withholds
    /// conversation content reaches every principal, `admin:*` included (ADR 0231).
    pub fn deny_everywhere(&mut self, permission: &str) {
        if !self.deny.iter().any(|grant| grant.permission == permission && grant.projects.is_none())
        {
            self.deny.push(Grant { permission: permission.into(), projects: None });
        }
    }

    /// Whether `permission` is held for `project` — or, with `None`, launcher-wide.
    pub fn allows(&self, permission: &str, project: Option<&str>) -> bool {
        covers(&self.allow, permission, project) && !covers(&self.deny, permission, project)
    }

    /// Whether `permission` is held for *some* project.
    ///
    /// The question a collection route asks: `GET /api/agents` has no project in its path,
    /// and refusing it to someone scoped to one project would lock them out of the console
    /// entirely. They pass the gate and the handler filters the answer with [`Self::allows`], so
    /// scope narrows what they see rather than whether they may look.
    pub fn allows_anywhere(&self, permission: &str) -> bool {
        let denied_everywhere = self.deny.iter().any(|grant| {
            admin_permissions::matches(&grant.permission, permission) && grant.projects.is_none()
        });
        if denied_everywhere {
            return false;
        }
        self.allow
            .iter()
            .filter(|grant| admin_permissions::matches(&grant.permission, permission))
            .any(|grant| {
                match grant.named() {
                    // An unscoped allow with only scoped denies still reaches whatever is not named —
                    // including a project registered tomorrow.
                    None => true,
                    Some(named) => {
                        named.iter().any(|project| self.allows(permission, Some(project)))
                    }
                }
            })
    }
}

fn covers(grants: &[Grant], permission: &str, project: Option<&str>) -> bool {
    grants.iter().any(|grant| {
        admin_permissions::matches(&grant.permission, permission) && grant.covers(project)
    })
}

/// Resolve a role and a set of overrides into the permissions a request is judged against.
///
/// Pure, and the whole authorization model: `(role ∪ allows) − denies`, with expired overrides
/// skipped and an absent role contributing nothing.
pub fn resolve(
    role: Option<&RoleRow>,
    overrides: &[Override],
    now: chrono::DateTime<chrono::Utc>,
) -> Permissions {
    let mut allow: Vec<Grant> = role.map(|role| role.grants.clone()).unwrap_or_default();
    let mut deny: Vec<Grant> = Vec::new();
    for entry in overrides.iter().filter(|entry| entry.live_at(now)) {
        match entry.effect {
            Effect::Allow => allow.push(entry.grant()),
            Effect::Deny => deny.push(entry.grant()),
        }
    }
    Permissions { allow, deny }
}

// --- rows ----------------------------------------------------------------------------------------

/// A console role as stored and as listed.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct RoleRow {
    /// The slug accounts refer to, and the table's key.
    pub id: String,
    pub display_name: String,
    #[serde(default)]
    pub description: String,
    pub grants: Vec<Grant>,
    /// Whether the launcher seeded it. Informational only — a seeded role is edited and deleted
    /// like any other, held back only by the rule that somebody must still be able to govern.
    #[serde(default)]
    pub built_in: bool,
    /// Whether an operator has ever saved this row. Set by [`update_role`] and never cleared: it
    /// is what tells an in-place upgrade which seeded rows are still the launcher's to extend
    /// (see [`extend_untouched_built_in_roles`]). Rows written before the field existed read
    /// `false`, so the timestamps stand in for them.
    #[serde(default)]
    pub edited: bool,
    pub created_at: String,
    pub updated_at: String,
}

/// What a role write did, or why it did nothing. Mirrors `admin_accounts::WriteOutcome`: the
/// refusals are outcomes rather than errors, because each is a sentence the console shows an
/// operator, not a fault.
#[derive(Debug)]
pub enum RoleOutcome {
    Done(RoleRow),
    Deleted,
    /// No role by that id.
    Missing,
    /// A create whose id is taken. Refused rather than overwriting, for the reason
    /// `create_account` refuses: "add" quietly replacing something is the worst surprise here.
    Exists,
    /// A delete refused because these console users still hold the role. Named, so the console can
    /// say who to move first.
    InUse(Vec<String>),
    /// A write refused because it would leave the launcher with nobody able to govern it.
    WouldStrand,
}

// --- validation ----------------------------------------------------------------------------------

/// Canonicalize and check a role id. Lower-cased; a slug because it rides the URL path.
pub fn valid_id(id: &str) -> Result<String> {
    let id = id.trim().to_lowercase();
    if id.is_empty() {
        bail!("a role id is required");
    }
    if id.len() > MAX_ID_LENGTH {
        bail!("a role id is at most {MAX_ID_LENGTH} characters");
    }
    if !id.starts_with(|ch: char| ch.is_ascii_lowercase()) {
        bail!("a role id starts with a letter");
    }
    if !id.chars().all(|ch| ch.is_ascii_lowercase() || ch.is_ascii_digit() || ch == '-') {
        bail!("a role id holds letters, digits and hyphens only");
    }
    Ok(id)
}

/// Check a set of grants against the catalogue, and canonicalize it.
///
/// Three refusals, each closing a way for the console to display access that does not exist: a
/// permission this binary does not gate, a project list on a permission that cannot be narrowed,
/// and an empty project list — which reads as "these projects" and grants nothing.
#[cfg(test)]
pub fn valid_grants(grants: &[Grant]) -> Result<Vec<Grant>> {
    valid_grants_with_catalogue(
        grants,
        &admin_permissions::with_wildcards(admin_permissions::built_in_catalogue()),
    )
}

pub fn valid_grants_with_catalogue(
    grants: &[Grant],
    catalogue: &[admin_permissions::Declaration],
) -> Result<Vec<Grant>> {
    if grants.len() > MAX_GRANTS {
        bail!("a role holds at most {MAX_GRANTS} permissions");
    }
    let mut checked: Vec<Grant> = Vec::with_capacity(grants.len());
    for grant in grants {
        let permission = grant.permission.trim();
        if !catalogue.iter().any(|entry| entry.id == permission) {
            if admin_permissions::is_withheld(permission) {
                bail!(
                    "{permission:?} cannot be granted here: this deployment withholds conversation \
                     content from the console ([project] withhold_conversations), so no role or \
                     person may hold it"
                );
            }
            bail!("{permission:?} is not a permission this launcher enforces");
        }
        let projects = match &grant.projects {
            None => None,
            Some(named) => {
                if !catalogue.iter().any(|entry| entry.id == permission && entry.scopable) {
                    bail!("{permission:?} cannot be narrowed to projects — it is launcher-wide");
                }
                if named.is_empty() {
                    bail!("{permission:?} names no projects — remove it, or leave it unscoped");
                }
                if named.len() > MAX_PROJECTS_PER_GRANT {
                    bail!("{permission:?} names more than {MAX_PROJECTS_PER_GRANT} projects");
                }
                let mut named: Vec<String> =
                    named.iter().map(|name| name.trim().to_owned()).collect();
                if named.iter().any(String::is_empty) {
                    bail!("{permission:?} names an empty project");
                }
                named.sort();
                named.dedup();
                Some(named)
            }
        };
        if checked.iter().any(|other| other.permission == permission) {
            bail!("{permission:?} is listed twice");
        }
        checked.push(Grant { permission: permission.to_owned(), projects });
    }
    Ok(checked)
}

/// Check and canonicalize a console user's overrides. `granted_by` and `granted_at` are stamped
/// here from the acting principal rather than trusted from the body — an override that lied about
/// who wrote it would make the one audit trail this feature has worthless.
#[cfg(test)]
pub fn valid_overrides(overrides: &[Override], by: &str, at: &str) -> Result<Vec<Override>> {
    valid_overrides_with_catalogue(
        &admin_permissions::with_wildcards(admin_permissions::built_in_catalogue()),
        overrides,
        by,
        at,
    )
}

pub fn valid_overrides_with_catalogue(
    catalogue: &[admin_permissions::Declaration],
    overrides: &[Override],
    granted_by: &str,
    granted_at: &str,
) -> Result<Vec<Override>> {
    if overrides.len() > MAX_OVERRIDES {
        bail!("a console user holds at most {MAX_OVERRIDES} overrides");
    }
    let mut checked: Vec<Override> = Vec::with_capacity(overrides.len());
    for entry in overrides {
        // One grant's worth of checking, reused so an override cannot express what a role cannot.
        let grant = valid_grants_with_catalogue(std::slice::from_ref(&entry.grant()), catalogue)?
            .pop()
            .expect("one grant in, one grant out");
        let expires_at = match &entry.expires_at {
            None => None,
            Some(at) => Some(
                chrono::DateTime::parse_from_rfc3339(at.trim())
                    .with_context(|| format!("{at:?} is not an RFC3339 timestamp"))?
                    .with_timezone(&chrono::Utc)
                    .to_rfc3339_opts(chrono::SecondsFormat::Secs, true),
            ),
        };
        if checked
            .iter()
            .any(|other| other.effect == entry.effect && other.permission == grant.permission)
        {
            bail!("{:?} is {:?}ed twice", grant.permission, entry.effect);
        }
        let note = entry.note.as_ref().map(|note| note.trim().to_owned()).filter(|n| !n.is_empty());
        if note.as_ref().is_some_and(|note| note.len() > MAX_DESCRIPTION_LENGTH) {
            bail!("a note is at most {MAX_DESCRIPTION_LENGTH} characters");
        }
        checked.push(Override {
            effect: entry.effect,
            permission: grant.permission,
            projects: grant.projects,
            expires_at,
            note,
            granted_by: granted_by.to_owned(),
            granted_at: granted_at.to_owned(),
        });
    }
    Ok(checked)
}

/// A role's shown name, defaulting to its id so a role is never nameless in a list.
pub fn valid_display_name(name: &str, id: &str) -> Result<String> {
    let name = name.trim();
    let name = if name.is_empty() { id } else { name };
    if name.len() > MAX_NAME_LENGTH {
        bail!("a role name is at most {MAX_NAME_LENGTH} characters");
    }
    Ok(name.to_owned())
}

/// A role's one-line explanation of itself, bounded so a listing stays a listing.
pub fn valid_description(description: &str) -> Result<String> {
    let description = description.trim();
    if description.len() > MAX_DESCRIPTION_LENGTH {
        bail!("a role description is at most {MAX_DESCRIPTION_LENGTH} characters");
    }
    Ok(description.to_owned())
}

// --- the store -----------------------------------------------------------------------------------

/// Every role, in id order.
pub fn list_roles(registry: &Registry) -> Result<Vec<RoleRow>> {
    let txn = registry.database().begin_read()?;
    let table = read_table!(txn, ROLES, Vec::new());
    let mut roles = Vec::new();
    for row in table.iter()? {
        let (id, json) = row?;
        roles.push(
            serde_json::from_str::<RoleRow>(json.value())
                .with_context(|| format!("reading console role {:?}", id.value()))?,
        );
    }
    Ok(roles)
}

/// One role, or `None`.
pub fn get_role(registry: &Registry, id: &str) -> Result<Option<RoleRow>> {
    let txn = registry.database().begin_read()?;
    role_in(&txn, id)
}

/// One role read inside a caller's transaction, so a request that also reads an account resolves
/// both from one snapshot.
pub fn role_in(txn: &redb::ReadTransaction, id: &str) -> Result<Option<RoleRow>> {
    let table = read_table!(txn, ROLES, None);
    table
        .get(id)?
        .map(|json| {
            serde_json::from_str(json.value())
                .with_context(|| format!("reading console role {id:?}"))
        })
        .transpose()
}

/// The same read against a table already open in a write transaction — what the lockout invariant
/// uses, since it must see the roles as this very write leaves them.
pub fn role_from(
    table: &impl ReadableTable<&'static str, &'static str>,
    id: &str,
) -> Result<Option<RoleRow>> {
    table
        .get(id)?
        .map(|json| {
            serde_json::from_str(json.value())
                .with_context(|| format!("reading console role {id:?}"))
        })
        .transpose()
}

/// Open the roles table inside `txn`, creating it if this registry has never held one.
pub fn open_roles(
    txn: &redb::WriteTransaction,
) -> Result<redb::Table<'_, &'static str, &'static str>> {
    Ok(txn.open_table(ROLES)?)
}

/// Seed `viewer` / `manager` / `admin` into an *empty* roles table, carrying exactly the
/// permissions those three tiers granted when they were an enum.
///
/// Seeding rather than migrating is what makes this change free: every stored account row already
/// says `"viewer"`, `"manager"` or `"admin"` — the lower-cased serialization of the retired enum —
/// so those strings resolve as role ids against these rows with no rewrite of the account table
/// and no `SCHEMA_VERSION` bump. The three are ordinary rows afterwards: editable, and deletable
/// once nobody holds them.
pub fn seed_roles_if_empty(registry: &Registry) -> Result<bool> {
    let now = crate::admin_accounts::now_rfc3339();
    let txn = registry.database().begin_write()?;
    let seeded = {
        let mut table = open_roles(&txn)?;
        // Re-checked inside the write transaction, which is what makes it correct against a
        // concurrent writer rather than merely usually right.
        if table.iter()?.next().is_some() {
            false
        } else {
            for role in built_in_roles(&now) {
                table.insert(role.id.as_str(), serde_json::to_string(&role)?.as_str())?;
            }
            true
        }
    };
    txn.commit()?;
    Ok(seeded)
}

/// Extend the seeded roles an operator has never edited with any permission a newer launcher
/// added to the same built-in tier.
///
/// Seeding is empty-table-only, so a launcher upgraded in place would otherwise leave every
/// administrator without, say, `project_scopes.manage` until somebody ticked it on the Roles
/// page — a page the upgrade note has to tell them about. A row still at its seeded shape
/// (`built_in`, never `edited`, timestamps untouched) is the launcher's to keep current; a row an
/// operator has saved is theirs and is left exactly as they saved it. The timestamps are not moved, so a
/// later upgrade recognises the row again. Returns the ids that gained grants.
pub fn extend_untouched_built_in_roles(registry: &Registry) -> Result<Vec<String>> {
    let now = crate::admin_accounts::now_rfc3339();
    let txn = registry.database().begin_write()?;
    let extended = {
        let mut table = open_roles(&txn)?;
        let mut extended = Vec::new();
        for current in built_in_roles(&now) {
            let Some(mut stored) = role_from(&table, &current.id)? else { continue };
            if !stored.built_in || stored.edited || stored.updated_at != stored.created_at {
                continue;
            }
            let missing: Vec<Grant> = current
                .grants
                .into_iter()
                .filter(|grant| {
                    !stored.grants.iter().any(|held| held.permission == grant.permission)
                })
                .collect();
            if missing.is_empty() {
                continue;
            }
            stored.grants.extend(missing);
            table.insert(stored.id.as_str(), serde_json::to_string(&stored)?.as_str())?;
            extended.push(stored.id);
        }
        extended
    };
    txn.commit()?;
    Ok(extended)
}

/// The three seeded roles. Separate from the seeding write so a test can assert the tiers.
pub fn built_in_roles(now: &str) -> Vec<RoleRow> {
    use admin_permissions as p;
    let unscoped = |ids: &[&str]| -> Vec<Grant> {
        ids.iter().map(|id| Grant { permission: (*id).into(), projects: None }).collect()
    };
    let viewer = unscoped(&[
        p::PROJECTS_READ,
        p::LOGS_READ,
        // What users filed for the team, never their conversations: reading what someone said to
        // the agent is granted deliberately, by a role an operator builds (ADR 0231).
        p::REPORTS_READ,
        p::ANALYTICS_READ,
        p::PROJECT_USERS_READ,
        p::PROJECT_SCOPES_READ,
        p::ANNOTATIONS_READ,
        p::FEATURES_READ,
        // A channel's description says whether a credential is set, never what it is (ADR 0181).
        p::CHANNELS_READ,
    ]);
    let mut manager = viewer.clone();
    manager.extend(unscoped(&[
        p::PROJECTS_OPERATE,
        p::PROJECT_USERS_MANAGE,
        p::PROJECT_SCOPES_MANAGE,
        p::ANALYTICS_LAYOUTS_WRITE,
        p::ANNOTATIONS_MANAGE,
        // Switching a flagged extension is operating the project, the same tier as stopping it.
        p::FEATURES_MANAGE,
        // Enabling the agent in a shared location is operating the project's reach (ADR 0198).
        p::CHANNELS_MANAGE,
        // Deciding what the team accepted is a manager's job, not a reader's: a Viewer reads what
        // users filed, a Manager answers it. Seeding reaches new launchers only — the table is
        // written once — so an existing deployment grants it from the Roles page rather than
        // discovering that an upgrade widened somebody's access.
        p::REPORTS_TRIAGE,
    ]));
    let admin = unscoped(&["admin:*"]);
    vec![
        RoleRow {
            id: "viewer".into(),
            display_name: "Viewer".into(),
            description: "Read the console: overview, analytics, reports, project users, logs."
                .into(),
            grants: viewer,
            built_in: true,
            edited: false,
            created_at: now.to_owned(),
            updated_at: now.to_owned(),
        },
        RoleRow {
            id: "manager".into(),
            display_name: "Manager".into(),
            description: "Also operate: start and stop projects, manage project users.".into(),
            grants: manager,
            built_in: true,
            edited: false,
            created_at: now.to_owned(),
            updated_at: now.to_owned(),
        },
        RoleRow {
            id: "admin".into(),
            display_name: "Administrator".into(),
            description: "Also govern: register and delete projects, manage console users and \
                          roles."
                .into(),
            grants: admin,
            built_in: true,
            edited: false,
            created_at: now.to_owned(),
            updated_at: now.to_owned(),
        },
    ]
}

/// Create a role. `Exists` when the id is taken.
pub fn create_role(registry: &Registry, role: &RoleRow) -> Result<RoleOutcome> {
    let txn = registry.database().begin_write()?;
    let outcome = {
        let mut table = open_roles(&txn)?;
        if table.get(role.id.as_str())?.is_some() {
            RoleOutcome::Exists
        } else {
            table.insert(role.id.as_str(), serde_json::to_string(role)?.as_str())?;
            RoleOutcome::Done(role.clone())
        }
    };
    txn.commit()?;
    Ok(outcome)
}

/// What a `PATCH` may change. Every field optional, so an edit that touches only the grants does
/// not have to resend the name.
#[derive(Debug, Default, serde::Deserialize)]
pub struct RoleUpdate {
    pub display_name: Option<String>,
    pub description: Option<String>,
    pub grants: Option<Vec<Grant>>,
}

/// Edit a role, refusing the edit that would leave nobody able to govern the launcher.
///
/// This refusal is new with configurable roles and is the one that matters: under the old enum,
/// governance was a property of the *account* and only an account write could remove it. Now
/// dropping `console.users.manage` from the `admin` role takes it from everyone holding that role
/// at once — a way to lock every operator out of the console that no account-level check would
/// ever see.
pub fn update_role(registry: &Registry, id: &str, update: RoleUpdate) -> Result<RoleOutcome> {
    let now = crate::admin_accounts::now_rfc3339();
    let txn = registry.database().begin_write()?;
    let outcome = {
        let mut roles = open_roles(&txn)?;
        let accounts = crate::admin_accounts::open_accounts(&txn)?;
        let governable_before =
            crate::admin_accounts::someone_can_still_govern(&accounts, &roles, None)?;
        let existing = role_from(&roles, id)?;
        match existing {
            None => RoleOutcome::Missing,
            Some(mut role) => {
                if let Some(display_name) = update.display_name {
                    role.display_name = display_name;
                }
                if let Some(description) = update.description {
                    role.description = description;
                }
                if let Some(grants) = update.grants {
                    role.grants = grants;
                }
                role.updated_at = now.clone();
                role.edited = true;
                roles.insert(id, serde_json::to_string(&role)?.as_str())?;
                // Asked *after* the write, against the tables this transaction would commit, so
                // the answer is about the launcher as it would be — not as it is.
                if crate::admin_accounts::guarded(
                    governable_before,
                    crate::admin_accounts::someone_can_still_govern(&accounts, &roles, None)?,
                ) {
                    RoleOutcome::Done(role)
                } else {
                    RoleOutcome::WouldStrand
                }
            }
        }
    };
    // A refused arm is not committed: unlike the account writes, whose refusals write nothing, the
    // check here runs after the insert and the abort is what undoes it.
    match outcome {
        RoleOutcome::WouldStrand => drop(txn),
        _ => txn.commit()?,
    }
    Ok(outcome)
}

/// Delete a role. `InUse` while any console user holds it, naming them.
///
/// Refusing rather than cascading keeps [`resolve`]'s "a missing role grants nothing" an edge
/// nobody reaches by ordinary use: the alternative — deleting the role and leaving its holders
/// pointing at nothing — silently strips access from people the operator was not thinking about.
pub fn delete_role(registry: &Registry, id: &str) -> Result<RoleOutcome> {
    let txn = registry.database().begin_write()?;
    let outcome = {
        let mut roles = open_roles(&txn)?;
        let accounts = crate::admin_accounts::open_accounts(&txn)?;
        let governable_before =
            crate::admin_accounts::someone_can_still_govern(&accounts, &roles, None)?;
        if roles.get(id)?.is_none() {
            RoleOutcome::Missing
        } else {
            let holders = crate::admin_accounts::subjects_holding(&accounts, id)?;
            if !holders.is_empty() {
                RoleOutcome::InUse(holders)
            } else {
                roles.remove(id)?;
                if crate::admin_accounts::guarded(
                    governable_before,
                    crate::admin_accounts::someone_can_still_govern(&accounts, &roles, None)?,
                ) {
                    RoleOutcome::Deleted
                } else {
                    RoleOutcome::WouldStrand
                }
            }
        }
    };
    match outcome {
        RoleOutcome::WouldStrand => drop(txn),
        _ => txn.commit()?,
    }
    Ok(outcome)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::admin_permissions as p;

    fn now() -> chrono::DateTime<chrono::Utc> {
        chrono::Utc::now()
    }

    fn grant(permission: &str, projects: Option<&[&str]>) -> Grant {
        Grant {
            permission: permission.into(),
            projects: projects.map(|list| list.iter().map(|s| (*s).to_string()).collect()),
        }
    }

    fn role(grants: Vec<Grant>) -> RoleRow {
        RoleRow {
            id: "custom".into(),
            display_name: "Custom".into(),
            description: String::new(),
            grants,
            built_in: false,
            edited: false,
            created_at: "2026-09-04T00:00:00Z".into(),
            updated_at: "2026-09-04T00:00:00Z".into(),
        }
    }

    fn over(effect: Effect, permission: &str, projects: Option<&[&str]>) -> Override {
        Override {
            effect,
            permission: permission.into(),
            projects: projects.map(|list| list.iter().map(|s| (*s).to_string()).collect()),
            expires_at: None,
            note: None,
            granted_by: "root@corp".into(),
            granted_at: "2026-09-04T00:00:00Z".into(),
        }
    }

    /// The gate fails closed on an account whose role was deleted out from under it — the state
    /// `delete_role` refuses to create, but which a hand-edited registry or a future bug could.
    #[test]
    fn a_missing_role_grants_nothing() {
        let resolved = resolve(None, &[], now());
        assert!(!resolved.allows(p::PROJECTS_READ, Some("travel")));
        assert!(!resolved.allows_anywhere(p::PROJECTS_READ));
    }

    /// The scope rule, both directions: a grant narrowed to `travel` reaches `travel` and reaches
    /// nothing launcher-wide, because authority over one project is not authority over the
    /// launcher.
    #[test]
    fn a_scoped_grant_reaches_its_projects_and_nothing_else() {
        let resolved =
            resolve(Some(&role(vec![grant(p::LOGS_READ, Some(&["travel"]))])), &[], now());
        assert!(resolved.allows(p::LOGS_READ, Some("travel")));
        assert!(!resolved.allows(p::LOGS_READ, Some("trip-concierge")));
        assert!(!resolved.allows(p::LOGS_READ, None));
        assert!(resolved.allows_anywhere(p::LOGS_READ));
    }

    /// An unscoped grant is every project *and* launcher-wide — the shape every seeded role uses,
    /// so the tiers keep behaving as they did under the enum.
    #[test]
    fn an_unscoped_grant_reaches_everywhere() {
        let resolved = resolve(Some(&role(vec![grant(p::LOGS_READ, None)])), &[], now());
        assert!(resolved.allows(p::LOGS_READ, Some("anything")));
        assert!(resolved.allows(p::LOGS_READ, None));
    }

    /// The "for one week, also let them do X" case.
    #[test]
    fn an_allow_override_adds_to_the_role() {
        let resolved = resolve(
            Some(&role(vec![grant(p::PROJECTS_READ, None)])),
            &[over(Effect::Allow, p::PROJECT_USERS_MANAGE, Some(&["travel"]))],
            now(),
        );
        assert!(resolved.allows(p::PROJECT_USERS_MANAGE, Some("travel")));
        assert!(!resolved.allows(p::PROJECT_USERS_MANAGE, Some("trip-concierge")));
    }

    /// The other half: take one thing away from someone whose role grants it, without building a
    /// near-duplicate role for one person.
    #[test]
    fn a_deny_override_removes_what_the_role_grants() {
        let resolved = resolve(
            Some(&role(vec![grant(p::PROJECT_USERS_MANAGE, None)])),
            &[over(Effect::Deny, p::PROJECT_USERS_MANAGE, Some(&["travel"]))],
            now(),
        );
        assert!(!resolved.allows(p::PROJECT_USERS_MANAGE, Some("travel")));
        assert!(resolved.allows(p::PROJECT_USERS_MANAGE, Some("trip-concierge")));
    }

    /// The property that makes a revocation trustworthy: overrides are not applied as a sequence,
    /// so an operator cannot re-add a permission after a deny by putting the allow later.
    #[test]
    fn a_deny_wins_whatever_the_order() {
        let entries = [
            over(Effect::Deny, p::PROJECTS_OPERATE, None),
            over(Effect::Allow, p::PROJECTS_OPERATE, None),
        ];
        let forwards = resolve(Some(&role(vec![])), &entries, now());
        let mut backwards_entries = entries.clone();
        backwards_entries.reverse();
        let backwards = resolve(Some(&role(vec![])), &backwards_entries, now());
        assert!(!forwards.allows(p::PROJECTS_OPERATE, Some("travel")));
        assert!(!backwards.allows(p::PROJECTS_OPERATE, Some("travel")));
    }

    /// Expiry is evaluated at resolution, which runs on every request — so the week ends without a
    /// sweeper having run and without the holder signing out.
    #[test]
    fn an_expired_override_grants_nothing_and_denies_nothing() {
        let now = now();
        let past =
            (now - chrono::Duration::seconds(1)).to_rfc3339_opts(chrono::SecondsFormat::Secs, true);
        let future =
            (now + chrono::Duration::hours(1)).to_rfc3339_opts(chrono::SecondsFormat::Secs, true);

        let mut lapsed = over(Effect::Allow, p::PROJECTS_OPERATE, None);
        lapsed.expires_at = Some(past.clone());
        assert!(!resolve(Some(&role(vec![])), &[lapsed], now).allows(p::PROJECTS_OPERATE, None));

        let mut standing = over(Effect::Allow, p::PROJECTS_OPERATE, None);
        standing.expires_at = Some(future);
        assert!(resolve(Some(&role(vec![])), &[standing], now).allows(p::PROJECTS_OPERATE, None));

        // A lapsed *deny* stops denying, or a temporary revocation would be permanent.
        let mut lapsed_deny = over(Effect::Deny, p::PROJECTS_OPERATE, None);
        lapsed_deny.expires_at = Some(past);
        let resolved =
            resolve(Some(&role(vec![grant(p::PROJECTS_OPERATE, None)])), &[lapsed_deny], now);
        assert!(resolved.allows(p::PROJECTS_OPERATE, None));
    }

    /// A timestamp the launcher cannot read is treated as past. Fail closed for an allow; a deny
    /// in this shape could not have been written through the API, which canonicalizes on the way
    /// in.
    #[test]
    fn an_unreadable_expiry_counts_as_expired() {
        let mut entry = over(Effect::Allow, p::PROJECTS_OPERATE, None);
        entry.expires_at = Some("next tuesday".into());
        assert!(!resolve(Some(&role(vec![])), &[entry], now()).allows(p::PROJECTS_OPERATE, None));
    }

    /// The collection-route question. Someone scoped to one project must still be able to load the
    /// console; the handler then filters the list down to what they may read.
    #[test]
    fn allows_anywhere_admits_a_scoped_holder_and_refuses_a_fully_denied_one() {
        let scoped =
            resolve(Some(&role(vec![grant(p::PROJECTS_READ, Some(&["travel"]))])), &[], now());
        assert!(scoped.allows_anywhere(p::PROJECTS_READ));

        let cancelled = resolve(
            Some(&role(vec![grant(p::PROJECTS_READ, Some(&["travel"]))])),
            &[over(Effect::Deny, p::PROJECTS_READ, Some(&["travel"]))],
            now(),
        );
        assert!(!cancelled.allows_anywhere(p::PROJECTS_READ));

        let denied_outright = resolve(
            Some(&role(vec![grant(p::PROJECTS_READ, None)])),
            &[over(Effect::Deny, p::PROJECTS_READ, None)],
            now(),
        );
        assert!(!denied_outright.allows_anywhere(p::PROJECTS_READ));
    }

    /// The synthetic principals — the edge-asserted administrator and loopback break-glass — are
    /// judged by the same `allows`, so "everything" has to actually satisfy every gate.
    #[test]
    fn the_all_permissions_set_satisfies_every_declared_gate() {
        let all = Permissions::all();
        for entry in p::CATALOGUE {
            assert!(all.allows(entry.id, None), "{} is not granted by Permissions::all", entry.id);
            assert!(all.allows(entry.id, Some("travel")));
            assert!(all.allows_anywhere(entry.id));
        }
    }

    /// A stored permission nothing gates would render in the console as access somebody has, and
    /// grant nothing. Refused at the boundary rather than stored.
    #[test]
    fn a_permission_the_launcher_does_not_gate_is_refused() {
        assert!(valid_grants(&[grant("projects.deploy", None)]).is_err());
    }

    /// Narrowing a launcher-wide permission cannot mean anything, and storing it would leave a
    /// role whose ticked box grants nothing.
    #[test]
    fn a_launcher_wide_permission_cannot_be_scoped() {
        assert!(valid_grants(&[grant(p::CONSOLE_USERS_MANAGE, Some(&["travel"]))]).is_err());
        assert!(valid_grants(&[grant(p::CONSOLE_USERS_MANAGE, None)]).is_ok());
    }

    /// `Some([])` reads as "these projects" and reaches none of them — always a mistake in the
    /// form, never an intent.
    #[test]
    fn an_empty_project_list_is_refused() {
        assert!(valid_grants(&[grant(p::LOGS_READ, Some(&[]))]).is_err());
    }

    #[test]
    fn grants_are_deduplicated_and_sorted_within_a_permission() {
        let checked = valid_grants(&[grant(p::LOGS_READ, Some(&["b", "a", "b"]))]).unwrap();
        assert_eq!(checked[0].projects.as_deref(), Some(&["a".to_string(), "b".to_string()][..]));
        assert!(valid_grants(&[grant(p::LOGS_READ, None), grant(p::LOGS_READ, None)]).is_err());
    }

    #[test]
    fn a_role_id_is_a_slug() {
        assert_eq!(valid_id("  Log-Reader ").unwrap(), "log-reader");
        assert!(valid_id("").is_err());
        assert!(valid_id("9lives").is_err());
        assert!(valid_id("log reader").is_err());
        assert!(valid_id("log/reader").is_err());
        assert!(valid_id(&"a".repeat(MAX_ID_LENGTH + 1)).is_err());
    }

    /// `granted_by` is stamped by the launcher. A body claiming someone else wrote the override
    /// would make the only record of who granted it a lie.
    #[test]
    fn an_override_records_who_wrote_it_not_who_the_body_claimed() {
        let mut claimed = over(Effect::Allow, p::LOGS_READ, None);
        claimed.granted_by = "someone-else@corp".into();
        let checked = valid_overrides(&[claimed], "root@corp", "2026-09-04T12:00:00Z").unwrap();
        assert_eq!(checked[0].granted_by, "root@corp");
        assert_eq!(checked[0].granted_at, "2026-09-04T12:00:00Z");
    }

    /// Stored in one shape, so `live_at`'s comparison never has to reason about offsets.
    #[test]
    fn an_expiry_is_canonicalized_to_utc() {
        let mut entry = over(Effect::Allow, p::LOGS_READ, None);
        entry.expires_at = Some("2026-09-11T14:30:00+02:00".into());
        let checked = valid_overrides(&[entry], "root@corp", "now").unwrap();
        assert_eq!(checked[0].expires_at.as_deref(), Some("2026-09-11T12:30:00Z"));

        let mut bad = over(Effect::Allow, p::LOGS_READ, None);
        bad.expires_at = Some("whenever".into());
        assert!(valid_overrides(&[bad], "root@corp", "now").is_err());
    }

    /// The seeded tiers must reproduce the retired enum exactly, or an existing account silently
    /// gains or loses access on the upgrade that introduced this module.
    #[test]
    fn the_seeded_tiers_reproduce_the_retired_enum() {
        let roles = built_in_roles("2026-09-04T00:00:00Z");
        let by_id = |id: &str| roles.iter().find(|role| role.id == id).unwrap().clone();
        let viewer = resolve(Some(&by_id("viewer")), &[], now());
        let manager = resolve(Some(&by_id("manager")), &[], now());
        let admin = resolve(Some(&by_id("admin")), &[], now());

        // Viewer reads and does nothing else.
        assert!(viewer.allows(p::PROJECTS_READ, None) && viewer.allows(p::LOGS_READ, None));
        assert!(!viewer.allows(p::PROJECTS_OPERATE, None));
        assert!(!viewer.allows(p::CONSOLE_USERS_READ, None));
        // Manager also operates, and does not govern.
        assert!(manager.allows(p::PROJECTS_OPERATE, None));
        assert!(manager.allows(p::PROJECT_USERS_MANAGE, None));
        assert!(!manager.allows(p::CONSOLE_USERS_MANAGE, None));
        // Admin also governs.
        for id in p::GOVERNING {
            assert!(admin.allows(id, None));
        }
        // Simulations spend a project's model budget, so like workflows they start at admin.
        assert!(admin.allows(p::SIMULATIONS_READ, None) && admin.allows(p::SIMULATIONS_RUN, None));
        assert!(!manager.allows(p::SIMULATIONS_READ, None));
        assert!(!manager.allows(p::SIMULATIONS_RUN, None));
        // A tool call can send, write or spend for real, so tools also start at admin.
        assert!(admin.allows(p::TOOLS_READ, None) && admin.allows(p::TOOLS_RUN, None));
        assert!(!manager.allows(p::TOOLS_READ, None));
        // Reading a channel's description is reading the console: no credential is in it.
        assert!(viewer.allows(p::CHANNELS_READ, None));
        // Reports and analytics are a reader's; what users said is not (ADR 0231).
        assert!(viewer.allows(p::REPORTS_READ, None) && viewer.allows(p::ANALYTICS_READ, None));
        assert!(!viewer.allows(p::CONVERSATIONS_READ, None));
        assert!(!manager.allows(p::CONVERSATIONS_READ, None));
        // Every tier contains the one below it, which is what the old `>=` meant.
        for entry in p::CATALOGUE {
            if viewer.allows(entry.id, None) {
                assert!(manager.allows(entry.id, None), "manager lost {}", entry.id);
            }
            if manager.allows(entry.id, None) {
                assert!(admin.allows(entry.id, None), "admin lost {}", entry.id);
            }
        }
    }

    /// Reading a project's feature flags is a viewer's, switching one a manager's: it is operating
    /// the project, the tier that may already stop it.
    #[test]
    fn feature_flags_are_read_by_viewers_and_switched_by_managers() {
        let roles = built_in_roles("2026-09-04T00:00:00Z");
        let by_id = |id: &str| roles.iter().find(|role| role.id == id).unwrap().clone();
        let viewer = resolve(Some(&by_id("viewer")), &[], now());
        let manager = resolve(Some(&by_id("manager")), &[], now());
        assert!(viewer.allows(p::FEATURES_READ, None) && !viewer.allows(p::FEATURES_MANAGE, None));
        assert!(manager.allows(p::FEATURES_MANAGE, None));
    }

    // --- the store -------------------------------------------------------------------------------

    fn store() -> (tempfile::TempDir, Registry) {
        let dir = tempfile::tempdir().unwrap();
        let registry = Registry::open_at(dir.path().join("registry.redb")).unwrap();
        (dir, registry)
    }

    fn account(registry: &Registry, subject: &str, role: &str) {
        let now = crate::admin_accounts::now_rfc3339();
        let account = crate::admin_accounts::Account {
            subject: subject.into(),
            display_name: subject.into(),
            role: role.into(),
            role_source: None,
            identities: Vec::new(),
            claimed_at: None,
            overrides: Vec::new(),
            disabled: false,
            created_at: now.clone(),
            updated_at: now,
        };
        assert!(crate::admin_accounts::create_account(registry, &account, None).unwrap());
    }

    /// Seeding is empty-table-only, so a launcher whose operator has edited or deleted the three
    /// does not have them silently restored on the next boot.
    #[test]
    fn seeding_happens_once_and_leaves_an_edited_table_alone() {
        let (_dir, registry) = store();
        assert!(seed_roles_if_empty(&registry).unwrap());
        let update = RoleUpdate { grants: Some(Vec::new()), ..Default::default() };
        assert!(matches!(update_role(&registry, "viewer", update).unwrap(), RoleOutcome::Done(_)));

        assert!(!seed_roles_if_empty(&registry).unwrap());
        assert!(get_role(&registry, "viewer").unwrap().unwrap().grants.is_empty());
    }

    /// A launcher upgraded in place: the seeded rows predate a permission the catalogue gained.
    /// Untouched rows pick it up; a row an operator edited keeps exactly what they saved.
    #[test]
    fn an_upgrade_extends_only_the_seeded_roles_nobody_edited() {
        let (_dir, registry) = store();
        seed_roles_if_empty(&registry).unwrap();
        // Age the viewer row to the shape an older launcher seeded: same timestamps, fewer grants.
        let mut viewer = get_role(&registry, "viewer").unwrap().unwrap();
        viewer.grants.retain(|g| g.permission != p::PROJECT_SCOPES_READ);
        {
            let txn = registry.database().begin_write().unwrap();
            {
                let mut table = open_roles(&txn).unwrap();
                table.insert("viewer", serde_json::to_string(&viewer).unwrap().as_str()).unwrap();
            }
            txn.commit().unwrap();
        }
        // The manager row was edited by an operator, and happens to lack the same permission.
        let mut manager_grants = get_role(&registry, "manager").unwrap().unwrap().grants;
        manager_grants.retain(|g| g.permission != p::PROJECT_SCOPES_MANAGE);
        let update = RoleUpdate { grants: Some(manager_grants.clone()), ..Default::default() };
        assert!(matches!(update_role(&registry, "manager", update).unwrap(), RoleOutcome::Done(_)));

        assert_eq!(extend_untouched_built_in_roles(&registry).unwrap(), vec!["viewer".to_string()]);
        let viewer = get_role(&registry, "viewer").unwrap().unwrap();
        assert!(viewer.grants.iter().any(|g| g.permission == p::PROJECT_SCOPES_READ));
        assert_eq!(viewer.created_at, viewer.updated_at, "the row still counts as untouched");
        assert_eq!(get_role(&registry, "manager").unwrap().unwrap().grants, manager_grants);
        // Idempotent: a second boot finds nothing to add.
        assert!(extend_untouched_built_in_roles(&registry).unwrap().is_empty());
    }

    /// The reads have to survive a registry that has never held this table — the property that
    /// makes it additive, and the reason `SCHEMA_VERSION` does not move.
    #[test]
    fn a_registry_with_no_roles_table_reads_as_empty_rather_than_erroring() {
        let (_dir, registry) = store();
        assert!(list_roles(&registry).unwrap().is_empty());
        assert!(get_role(&registry, "viewer").unwrap().is_none());
    }

    #[test]
    fn a_role_is_created_once_and_edited_thereafter() {
        let (_dir, registry) = store();
        seed_roles_if_empty(&registry).unwrap();
        let now = crate::admin_accounts::now_rfc3339();
        let role = RoleRow {
            id: "log-reader".into(),
            display_name: "Log reader".into(),
            description: String::new(),
            grants: vec![grant(p::LOGS_READ, Some(&["travel"]))],
            built_in: false,
            edited: false,
            created_at: now.clone(),
            updated_at: now,
        };
        assert!(matches!(create_role(&registry, &role).unwrap(), RoleOutcome::Done(_)));
        assert!(matches!(create_role(&registry, &role).unwrap(), RoleOutcome::Exists));

        let update = RoleUpdate {
            grants: Some(vec![grant(p::LOGS_READ, Some(&["travel", "trip-concierge"]))]),
            ..Default::default()
        };
        assert!(matches!(
            update_role(&registry, "log-reader", update).unwrap(),
            RoleOutcome::Done(_)
        ));
        let stored = get_role(&registry, "log-reader").unwrap().unwrap();
        assert_eq!(stored.grants[0].projects.as_ref().unwrap().len(), 2);
        assert_eq!(stored.display_name, "Log reader", "an edit that omits a field leaves it");

        assert!(matches!(
            update_role(&registry, "nobody", RoleUpdate::default()).unwrap(),
            RoleOutcome::Missing
        ));
        assert!(matches!(delete_role(&registry, "nobody").unwrap(), RoleOutcome::Missing));
        assert!(matches!(delete_role(&registry, "log-reader").unwrap(), RoleOutcome::Deleted));
    }

    /// Deleting a role out from under its holders would silently strip access from people the
    /// operator was not thinking about, so it is refused and names them instead.
    #[test]
    fn a_role_someone_holds_cannot_be_deleted() {
        let (_dir, registry) = store();
        seed_roles_if_empty(&registry).unwrap();
        account(&registry, "root@corp", "admin");
        account(&registry, "val@corp", "manager");

        match delete_role(&registry, "manager").unwrap() {
            RoleOutcome::InUse(holders) => assert_eq!(holders, vec!["val@corp".to_string()]),
            other => panic!("expected InUse, got {other:?}"),
        }
        assert!(get_role(&registry, "manager").unwrap().is_some());
        // Nobody holds `viewer`, so it goes.
        assert!(matches!(delete_role(&registry, "viewer").unwrap(), RoleOutcome::Deleted));
    }

    /// The refusal configurable roles made necessary: under the retired enum, governance was a
    /// property of an account row and only an account write could take it away. Editing the role
    /// takes it from everyone holding that role at once.
    #[test]
    fn a_role_edit_that_would_strand_the_launcher_is_refused_and_writes_nothing() {
        let (_dir, registry) = store();
        seed_roles_if_empty(&registry).unwrap();
        account(&registry, "root@corp", "admin");

        let strip = RoleUpdate {
            grants: Some(vec![grant(p::PROJECTS_READ, None)]),
            display_name: Some("Nearly an administrator".into()),
            ..Default::default()
        };
        assert!(matches!(
            update_role(&registry, "admin", strip).unwrap(),
            RoleOutcome::WouldStrand
        ));
        // The refusal is a rollback, not a partial write: neither half of the edit survives.
        let stored = get_role(&registry, "admin").unwrap().unwrap();
        assert_eq!(stored.display_name, "Administrator");
        for id in p::GOVERNING {
            assert!(resolve(Some(&stored), &[], now()).allows(id, None));
        }
    }

    /// The same edit is allowed the moment somebody else can still govern — the invariant is
    /// "somebody can", not "this role must".
    #[test]
    fn the_same_edit_is_allowed_once_another_role_can_govern() {
        let (_dir, registry) = store();
        seed_roles_if_empty(&registry).unwrap();
        account(&registry, "root@corp", "admin");
        account(&registry, "val@corp", "manager");

        let promote = RoleUpdate {
            grants: Some(vec![
                grant(p::CONSOLE_USERS_MANAGE, None),
                grant(p::CONSOLE_ROLES_MANAGE, None),
            ]),
            ..Default::default()
        };
        assert!(matches!(
            update_role(&registry, "manager", promote).unwrap(),
            RoleOutcome::Done(_)
        ));
        let strip =
            RoleUpdate { grants: Some(vec![grant(p::PROJECTS_READ, None)]), ..Default::default() };
        assert!(matches!(update_role(&registry, "admin", strip).unwrap(), RoleOutcome::Done(_)));
    }

    /// A disabled account is not a way out: it cannot sign in, so it cannot restore anyone.
    #[test]
    fn a_disabled_account_does_not_count_as_someone_who_can_govern() {
        let (_dir, registry) = store();
        seed_roles_if_empty(&registry).unwrap();
        account(&registry, "root@corp", "admin");
        let disable =
            crate::admin_accounts::AccountUpdate { disabled: Some(true), ..Default::default() };
        assert!(matches!(
            crate::admin_accounts::update_account(&registry, "root@corp", disable).unwrap(),
            crate::admin_accounts::WriteOutcome::LastAdmin
        ));
    }

    /// An override can carry governance on its own — so the invariant has to resolve overrides,
    /// not just roles, or it would refuse a legitimate edit.
    #[test]
    fn an_override_can_be_what_keeps_the_launcher_governable() {
        let (_dir, registry) = store();
        seed_roles_if_empty(&registry).unwrap();
        account(&registry, "root@corp", "admin");
        account(&registry, "val@corp", "manager");

        let lend = crate::admin_accounts::AccountUpdate {
            overrides: Some(vec![
                over(Effect::Allow, p::CONSOLE_USERS_MANAGE, None),
                over(Effect::Allow, p::CONSOLE_ROLES_MANAGE, None),
            ]),
            ..Default::default()
        };
        assert!(matches!(
            crate::admin_accounts::update_account(&registry, "val@corp", lend).unwrap(),
            crate::admin_accounts::WriteOutcome::Done(_)
        ));
        // With val holding both by override, root may now be demoted.
        let demote = crate::admin_accounts::AccountUpdate {
            role: Some("viewer".into()),
            ..Default::default()
        };
        assert!(matches!(
            crate::admin_accounts::update_account(&registry, "root@corp", demote).unwrap(),
            crate::admin_accounts::WriteOutcome::Done(_)
        ));
    }

    /// And an *expired* override is not: a launcher whose only governing grant lapsed at midnight
    /// is a launcher nobody can govern, so the invariant must not count it.
    #[test]
    fn an_expired_override_does_not_keep_the_launcher_governable() {
        expiring_override_cannot_replace_the_last_governor(-1);
    }

    #[test]
    fn a_future_expiring_override_cannot_replace_the_last_governor() {
        expiring_override_cannot_replace_the_last_governor(3600);
    }

    fn expiring_override_cannot_replace_the_last_governor(seconds: i64) {
        let (_dir, registry) = store();
        seed_roles_if_empty(&registry).unwrap();
        account(&registry, "root@corp", "admin");
        account(&registry, "val@corp", "manager");

        let past = (chrono::Utc::now() + chrono::Duration::seconds(seconds))
            .to_rfc3339_opts(chrono::SecondsFormat::Secs, true);
        let lend = crate::admin_accounts::AccountUpdate {
            overrides: Some(
                [p::CONSOLE_USERS_MANAGE, p::CONSOLE_ROLES_MANAGE]
                    .into_iter()
                    .map(|permission| {
                        let mut entry = over(Effect::Allow, permission, None);
                        entry.expires_at = Some(past.clone());
                        entry
                    })
                    .collect(),
            ),
            ..Default::default()
        };
        assert!(matches!(
            crate::admin_accounts::update_account(&registry, "val@corp", lend).unwrap(),
            crate::admin_accounts::WriteOutcome::Done(_)
        ));
        let demote = crate::admin_accounts::AccountUpdate {
            role: Some("viewer".into()),
            ..Default::default()
        };
        assert!(matches!(
            crate::admin_accounts::update_account(&registry, "root@corp", demote).unwrap(),
            crate::admin_accounts::WriteOutcome::LastAdmin
        ));
    }

    /// A launcher that never had a governing console user is not made worse by a role edit, and
    /// refusing one there would wedge two legitimate deployments: a fresh registry, and an
    /// edge-authenticated launcher (ADR 0024) whose operators sign in through the edge.
    #[test]
    fn a_launcher_with_no_governing_console_user_may_still_edit_its_roles() {
        let (_dir, registry) = store();
        seed_roles_if_empty(&registry).unwrap();
        let strip = RoleUpdate { grants: Some(Vec::new()), ..Default::default() };
        assert!(matches!(update_role(&registry, "admin", strip).unwrap(), RoleOutcome::Done(_)));

        // Still true with console users who simply never could govern — the edge deployment.
        let (_dir, registry) = store();
        seed_roles_if_empty(&registry).unwrap();
        account(&registry, "eve@corp", "viewer");
        let strip = RoleUpdate { grants: Some(Vec::new()), ..Default::default() };
        assert!(matches!(update_role(&registry, "admin", strip).unwrap(), RoleOutcome::Done(_)));
    }

    /// An account may not be moved onto a role that does not exist: it would grant nothing, while
    /// reading to the operator as the role they picked.
    #[test]
    fn an_account_cannot_be_moved_onto_a_role_that_does_not_exist() {
        let (_dir, registry) = store();
        seed_roles_if_empty(&registry).unwrap();
        account(&registry, "root@corp", "admin");
        let update = crate::admin_accounts::AccountUpdate {
            role: Some("auditor".into()),
            ..Default::default()
        };
        match crate::admin_accounts::update_account(&registry, "root@corp", update).unwrap() {
            crate::admin_accounts::WriteOutcome::NoSuchRole(role) => assert_eq!(role, "auditor"),
            other => panic!("expected NoSuchRole, got {other:?}"),
        }
    }

    /// Everything the seeds name has to be in the catalogue, or a seeded role would carry a grant
    /// the API would refuse on the operator's first edit of it.
    #[test]
    fn the_seeded_roles_validate() {
        for role in built_in_roles("2026-09-04T00:00:00Z") {
            valid_grants(&role.grants).unwrap_or_else(|err| panic!("{}: {err:#}", role.id));
        }
    }
}

#[cfg(test)]
mod hierarchy_tests {
    use super::*;

    #[test]
    fn wildcard_denies_win_and_project_filtering_does_not_leak_other_projects() {
        let permissions: Permissions = serde_json::from_value(serde_json::json!({
            "allow": [
                {"permission": "admin:analytics:*", "projects": ["travel"]},
                {"permission": "admin:tools:run", "projects": ["other"]}
            ],
            "deny": [{"permission": "admin:analytics:layouts:*", "projects": ["travel"]}]
        }))
        .unwrap();
        assert!(permissions.allows("admin:analytics:read", Some("travel")));
        assert!(permissions.allows_anywhere("admin:analytics:read"));
        assert!(!permissions.allows("admin:analytics:layouts:write", Some("travel")));
        assert!(!permissions.allows_anywhere("admin:analytics:layouts:write"));
        assert!(!permissions.allows("admin:analytics_extra:read", Some("travel")));
        let forwarded = permissions.for_project("travel");
        assert!(forwarded.allows("admin:analytics:read", None));
        assert!(!forwarded.allows("admin:analytics:layouts:write", None));
        assert!(!forwarded.allows("admin:tools:run", None));
    }

    #[test]
    fn old_roles_and_overrides_are_canonicalized_without_losing_reach() {
        let grant: Grant = serde_json::from_value(serde_json::json!({
            "permission": "project_users.read", "projects": ["travel"]
        }))
        .unwrap();
        assert_eq!(grant.permission, "admin:auth:users:read");
        assert_eq!(grant.projects, Some(vec!["travel".into()]));
        let permissions: Permissions = serde_json::from_value(serde_json::json!({
            "allow": [{"permission": "analytics.read"}, {"permission": "project_scopes.manage"}],
            "deny": [{"permission": "console.users.manage"}]
        }))
        .unwrap();
        assert!(permissions.allows("admin:analytics:read", None));
        assert!(permissions.allows("admin:permissions:manage", None));
        assert!(!permissions.allows("admin:console:users:manage", None));
    }

    #[test]
    fn branch_grants_are_validated_against_declared_descendants() {
        assert!(valid_grants(&[Grant {
            permission: "admin:analytics:*".into(),
            projects: Some(vec!["travel".into()])
        }])
        .is_ok());
        assert!(valid_grants(&[Grant {
            permission: "admin:*".into(),
            projects: Some(vec!["travel".into()])
        }])
        .is_err());
        assert!(valid_grants(&[Grant { permission: "admin:unknown:*".into(), projects: None }])
            .is_err());
        assert!(
            valid_grants(&[Grant { permission: "admin:*:read".into(), projects: None }]).is_err()
        );
        assert!(Permissions::all().allows("admin:future_extension:read", None));
        assert!(built_in_roles("now")
            .iter()
            .find(|role| role.id == "admin")
            .unwrap()
            .grants
            .iter()
            .any(|grant| grant.permission == "admin:*"));
    }
}
