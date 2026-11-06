//! Access: one person, one row, across the launcher's accounts and a project's (ADR 0222).
//!
//! The console's Users and Service accounts pages read and write here. Two stores stay behind it,
//! each the authority for what it evaluates: `admin/accounts` for console permissions, and the
//! project's own record for its roles and scopes, which is the only one a Slack message or an MCP
//! call can read. What this module adds is the join, and one write that reaches both planes and
//! says what happened on each, because there is no transaction across them.
//!
//! **The join reads recorded facts.** A project account is a launcher account when a sign-in linked
//! them, or, with no link yet, when exactly one project person holds the launcher account's address
//! verified. A pending grant joins on its address too: the operator typed the one address into both
//! planes and nobody has signed in. A service account never joins. Kind comes from the project's
//! inventory. Nothing is read off the shape of an id or a name.
//!
//! **Gates are per plane.** Holding only one plane's permission shows that plane, and a write to the
//! other is refused for that plane rather than failing the half the caller may do.

use std::collections::{BTreeMap, HashMap};

use axum::extract::{Path, Query, State};
use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use axum::{Extension, Json};
use hyper::Method;
use serde::Deserialize;
use serde_json::{json, Value};

use crate::admin::{
    is_relayable_user_id, join_directory_to_usage, permissions_path, refuse_self_lockout,
    relay_raw, user_usage, write_off_runtime, RelayTarget, DIRECTORY_PROVIDERS_HEADER,
    DIRECTORY_ROLES_HEADER, DIRECTORY_TIMEOUT, DIRECTORY_TRUNCATED_HEADER, PERMISSIONS_TIMEOUT,
};
use crate::admin_accounts::{self, AccountUpdate, WriteOutcome};
use crate::admin_auth::AdminPrincipal;
use crate::admin_permissions as perm;
use crate::admin_roles;
use crate::identity::Scope;
use crate::server::AppState;

/// Either plane's read opens the page; each answer then shows only what its caller may read.
pub const ACCESS_READ: &[&str] = &[perm::CONSOLE_USERS_READ, perm::PROJECT_USERS_READ];
pub const ACCESS_MANAGE: &[&str] = &[perm::CONSOLE_USERS_MANAGE, perm::PROJECT_USERS_MANAGE];
/// One bulk action's ceiling: more than this is a script's job, not a selection.
const MAX_BULK: usize = 500;

#[derive(Debug, Default, Deserialize)]
pub struct AccessQuery {
    tenant: Option<String>,
    instance: Option<String>,
}

/// A query value, percent-encoded: everything but RFC 3986's unreserved characters.
fn encoded(value: &str) -> String {
    value.bytes().fold(String::new(), |mut out, byte| {
        if byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'.' | b'_' | b'~') {
            out.push(char::from(byte));
        } else {
            out.push_str(&format!("%{byte:02X}"));
        }
        out
    })
}

fn tenant_query(tenant: Option<&str>) -> Option<String> {
    tenant.map(|tenant| format!("tenant={}", encoded(tenant)))
}

/// One launcher account as the join reads it: the row, with whether a password exists beside it.
fn console_rows(state: &AppState) -> anyhow::Result<Vec<Value>> {
    let accounts = admin_accounts::list_accounts(&state.registry)?;
    let subjects: Vec<String> = accounts.iter().map(|account| account.subject.clone()).collect();
    let flags = admin_accounts::have_passwords(&state.registry, &subjects)?;
    Ok(accounts
        .into_iter()
        .zip(flags)
        .map(|(account, has_password)| {
            let mut row = serde_json::to_value(&account).unwrap_or_default();
            row["has_password"] = Value::Bool(has_password);
            row
        })
        .collect())
}

fn text<'a>(row: &'a Value, key: &str) -> Option<&'a str> {
    row.get(key).and_then(Value::as_str).filter(|value| !value.is_empty())
}

fn flag(row: &Value, key: &str) -> bool {
    row.get(key).and_then(Value::as_bool).unwrap_or(false)
}

/// Which launcher account a project row is, if any, and on what evidence.
fn console_match(
    row: &Value,
    links: &HashMap<String, String>,
    addresses: &HashMap<String, String>,
    verified_holders: &HashMap<String, usize>,
) -> Option<(String, &'static str)> {
    if text(row, "kind") == Some("service_account") {
        return None;
    }
    if let Some(subject) = text(row, "user_id").and_then(|id| links.get(id)) {
        return Some((subject.clone(), "sign-in"));
    }
    let address = text(row, "email").map(admin_accounts::normalize_address)?;
    let subject = addresses.get(&address)?;
    let verified = flag(row, "email_verified");
    let one_holder = verified_holders.get(&address).copied().unwrap_or(0) == 1;
    if (verified && one_holder) || flag(row, "pending") {
        Some((subject.clone(), if verified { "address" } else { "pending" }))
    } else {
        None
    }
}

/// The one list: every project account, joined to its launcher account, then every launcher account
/// no project row claimed. Pure, so the rules above are tested without a project behind them.
pub fn join_accounts(
    console: Vec<Value>,
    project: Vec<Value>,
    links: &HashMap<String, String>,
    addresses: &HashMap<String, String>,
) -> Vec<Value> {
    let mut verified_holders: HashMap<String, usize> = HashMap::new();
    for row in &project {
        if text(row, "kind") != Some("service_account") && flag(row, "email_verified") {
            if let Some(address) = text(row, "email").map(admin_accounts::normalize_address) {
                *verified_holders.entry(address).or_default() += 1;
            }
        }
    }
    let mut unclaimed: BTreeMap<String, Value> = console
        .into_iter()
        .filter_map(|row| Some((text(&row, "subject")?.to_owned(), row)))
        .collect();
    let mut joined = Vec::with_capacity(project.len() + unclaimed.len());
    for row in project {
        let matched = console_match(&row, links, addresses, &verified_holders);
        let account = matched.as_ref().and_then(|(subject, _)| unclaimed.remove(subject));
        joined.push(person_row(account, Some(row), matched.map(|(_, how)| how)));
    }
    // An application signing people straight in from the assertion keeps no directory row for
    // them. A sign-in still recorded which id they go by, and that is the id scopes are held under.
    for (subject, row) in unclaimed {
        let mut held: Vec<&String> =
            links.iter().filter(|(_, s)| **s == subject).map(|(id, _)| id).collect();
        held.dedup();
        let mut person = person_row(Some(row), None, None);
        if let [only] = held.as_slice() {
            person["user_id"] = json!(only);
            person["linked_by"] = json!("sign-in");
        }
        joined.push(person);
    }
    joined
        .sort_by_cached_key(|row| row["display_name"].as_str().unwrap_or_default().to_lowercase());
    joined
}

fn person_row(console: Option<Value>, project: Option<Value>, linked_by: Option<&str>) -> Value {
    let side = |key: &str| project.as_ref().and_then(|row| text(row, key)).map(str::to_owned);
    // A row analytics saw and the directory did not: nothing says what it is, so nothing here does.
    let in_directory =
        project.as_ref().is_none_or(|row| row.get("in_directory") != Some(&json!(false)));
    let kind = match side("kind") {
        Some(kind) => kind,
        None if in_directory => "person".to_owned(),
        None => "unknown".to_owned(),
    };
    let subject = console.as_ref().and_then(|row| text(row, "subject")).map(str::to_owned);
    let email = side("email").or_else(|| subject.clone().filter(|value| value.contains('@')));
    let display_name = side("name")
        .or_else(|| console.as_ref().and_then(|row| text(row, "display_name")).map(str::to_owned))
        .or_else(|| email.clone())
        .or_else(|| side("user_id"))
        .unwrap_or_default();
    let disabled = console.as_ref().is_some_and(|row| flag(row, "disabled"))
        || project.as_ref().is_some_and(|row| flag(row, "disabled"));
    json!({
        "id": subject.clone().or_else(|| side("user_id").map(|id| format!("project:{id}"))),
        "kind": kind,
        "origin": project.as_ref().and_then(|row| row.get("origin")).cloned().unwrap_or(Value::Null),
        "origin_source": project.as_ref().and_then(|row| row.get("origin_source")).cloned().unwrap_or(Value::Null),
        "display_name": display_name,
        "email": email,
        "subject": subject,
        "user_id": side("user_id"),
        "disabled": disabled,
        "linked_by": linked_by,
        "console": console,
        "project": project,
    })
}

/// What the project says about its accounts, whichever seam it offers.
struct ProjectListing {
    rows: Vec<Value>,
    tenant: Option<String>,
    inventory: bool,
    truncated: bool,
    instance: Option<String>,
    roles: Vec<String>,
    providers: Vec<String>,
    available: bool,
    reason: Option<String>,
}

fn unavailable(reason: Option<String>) -> ProjectListing {
    ProjectListing {
        rows: Vec::new(),
        tenant: None,
        inventory: false,
        truncated: false,
        instance: None,
        roles: Vec::new(),
        providers: Vec::new(),
        available: false,
        reason,
    }
}

async fn project_listing(
    state: &AppState,
    project: &str,
    tenant: Option<&str>,
    instance: Option<&str>,
) -> ProjectListing {
    let target = RelayTarget { project, instance };
    let directory = relay_raw(
        state,
        target,
        Method::GET,
        "/api/auth/admin/users",
        None,
        Scope::Admin,
        DIRECTORY_TIMEOUT,
    )
    .await;
    let mut listing = match directory {
        Ok(relayed) if relayed.status.is_success() => ProjectListing {
            rows: serde_json::from_slice(&relayed.bytes).unwrap_or_default(),
            truncated: crate::admin::header_flag(&relayed.headers, DIRECTORY_TRUNCATED_HEADER),
            instance: Some(relayed.instance),
            roles: crate::admin::header_list(&relayed.headers, DIRECTORY_ROLES_HEADER),
            providers: crate::admin::header_list(&relayed.headers, DIRECTORY_PROVIDERS_HEADER),
            available: true,
            ..unavailable(None)
        },
        Ok(relayed) if relayed.status == StatusCode::NOT_FOUND => {
            ProjectListing { instance: Some(relayed.instance), ..unavailable(None) }
        }
        Ok(relayed) => unavailable(Some(format!("the project answered {}", relayed.status))),
        Err(_) => return unavailable(Some("the project is not reachable".to_owned())),
    };
    let accounts = relay_raw(
        state,
        target,
        Method::GET,
        &permissions_path("accounts", tenant_query(tenant)),
        None,
        Scope::PermissionsRead,
        PERMISSIONS_TIMEOUT,
    )
    .await;
    if let Ok(relayed) = accounts {
        if relayed.status.is_success() {
            let body: Value = serde_json::from_slice(&relayed.bytes).unwrap_or_default();
            listing.tenant = text(&body, "tenant").map(str::to_owned);
            for role in body["known_roles"].as_array().map(Vec::as_slice).unwrap_or_default() {
                if let Some(role) =
                    role.as_str().filter(|role| !listing.roles.iter().any(|r| r == role))
                {
                    listing.roles.push(role.to_owned());
                }
            }
            if body["inventory"] == json!(true) {
                listing.rows = body["accounts"].as_array().cloned().unwrap_or_default();
                listing.inventory = true;
                listing.truncated = flag(&body, "truncated");
                listing.available = true;
            }
        }
    }
    listing
}

/// 404 for a path naming a project this launcher does not run (ADR 0240). The permission gates no
/// longer look at the project in the path, so the handlers that do not relay say so themselves.
async fn not_this_project(state: &AppState, name: &str) -> Option<Response> {
    (!state.config.read().await.serves(name))
        .then(|| (StatusCode::NOT_FOUND, "no such project\n").into_response())
}

/// `GET /api/agents/{name}/access/accounts` — the one list behind Users and Service accounts.
pub async fn list_accounts(
    State(state): State<AppState>,
    Path(name): Path<String>,
    Extension(principal): Extension<AdminPrincipal>,
    Query(query): Query<AccessQuery>,
) -> Response {
    if let Some(missing) = not_this_project(&state, &name).await {
        return missing;
    }
    let sees_console = principal.permissions.allows(perm::CONSOLE_USERS_READ);
    let sees_project = principal.permissions.allows(perm::PROJECT_USERS_READ);
    let listing = if sees_project {
        project_listing(&state, &name, query.tenant.as_deref(), query.instance.as_deref()).await
    } else {
        unavailable(None)
    };
    let usage = if sees_project { Some(user_usage(&state, &name).await) } else { None };
    let console = if sees_console {
        match console_rows(&state) {
            Ok(rows) => rows,
            Err(err) => {
                return (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response()
            }
        }
    } else {
        Vec::new()
    };
    let (links, addresses) = match (
        admin_accounts::project_links(&state.registry),
        admin_accounts::current_addresses(&state.registry),
    ) {
        (Ok(links), Ok(addresses)) => (links, addresses),
        (Err(err), _) | (_, Err(err)) => {
            return (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response()
        }
    };
    let project_rows = join_directory_to_usage(
        listing.rows,
        usage.as_ref().and_then(|usage| usage.payload.as_ref()),
    );
    let default_password_stands =
        sees_console && admin_accounts::seeded_default_stands(&state.registry).unwrap_or(false);
    let usage_meta = usage.as_ref();
    Json(json!({
        "accounts": join_accounts(console, project_rows, &links, &addresses),
        "sections": { "console": sees_console, "project": sees_project },
        "default_password_stands": default_password_stands,
        "tenant": listing.tenant,
        "directory": {
            "available": listing.available,
            "inventory": listing.inventory,
            "truncated": listing.truncated,
            "instance": listing.instance,
            "roles": listing.roles,
            "providers": listing.providers,
            "reason": listing.reason,
        },
        "usage": {
            "available": usage_meta.is_some_and(|usage| usage.payload.is_some()),
            "reason": usage_meta.and_then(|usage| usage.reason.clone()),
            "source": usage_meta.and_then(|usage| usage.payload.as_ref()?.get("source").cloned()),
            "exact": usage_meta.and_then(|usage| usage.payload.as_ref()?.get("exact").cloned()),
            "window": usage_meta.and_then(|usage| usage.payload.as_ref()?.get("window").cloned()),
            "unattributed": usage_meta.and_then(|usage| usage.payload.as_ref()?.get("unattributed").cloned()),
        },
    }))
    .into_response()
}

#[derive(Clone, Debug, Default, Deserialize)]
pub struct Target {
    #[serde(default)]
    subject: Option<String>,
    #[serde(default)]
    user_id: Option<String>,
}

/// `Some(None)` for an explicit `null`, which clears an expiry; absent stays `None`.
fn explicit<'de, D: serde::Deserializer<'de>>(de: D) -> Result<Option<Option<String>>, D::Error> {
    Ok(Some(Option::deserialize(de)?))
}

#[derive(Clone, Debug, Default, Deserialize)]
pub struct Edit {
    /// The console role; empty means none.
    #[serde(default)]
    console_role: Option<String>,
    #[serde(default)]
    project_roles: Option<Vec<String>>,
    #[serde(default)]
    disabled: Option<bool>,
    #[serde(default, deserialize_with = "explicit")]
    expires_at: Option<Option<String>>,
}

#[derive(Deserialize)]
pub struct EditBody {
    #[serde(flatten)]
    target: Target,
    #[serde(flatten)]
    edit: Edit,
    #[serde(default)]
    tenant: Option<String>,
}

/// What one plane did. `None` beside it in a response means this write did not concern that plane.
#[derive(Debug)]
struct Outcome {
    status: StatusCode,
    detail: Option<String>,
    account: Option<Value>,
}

impl Outcome {
    fn refused(status: StatusCode, detail: impl Into<String>) -> Self {
        Self { status, detail: Some(detail.into()), account: None }
    }

    fn json(&self) -> Value {
        json!({ "status": self.status.as_u16(), "detail": self.detail, "account": self.account })
    }
}

/// Fill in the half of a target the caller left out, from the links: a write to one person must
/// reach both planes whether or not the client thought to name both.
fn complete(state: &AppState, target: Target) -> anyhow::Result<Target> {
    let links = admin_accounts::project_links(&state.registry)?;
    let subject = match target.subject {
        Some(subject) => Some(admin_accounts::valid_subject(&subject)?),
        None => target.user_id.as_ref().and_then(|id| links.get(id)).cloned(),
    };
    // Only an unambiguous link: an application that changed which id it signs people in under
    // leaves two, and the client's row names the live one.
    let user_id = target.user_id.or_else(|| {
        let subject = subject.as_ref()?;
        match links.iter().filter(|(_, linked)| *linked == subject).collect::<Vec<_>>().as_slice() {
            [(id, _)] => Some((*id).clone()),
            _ => None,
        }
    });
    Ok(Target { subject, user_id })
}

async fn write_console(
    state: &AppState,
    principal: &AdminPrincipal,
    subject: &str,
    edit: &Edit,
) -> Outcome {
    if edit.disabled == Some(true) {
        if let Some(refused) = refuse_self_lockout(principal, subject, "disable") {
            return Outcome::refused(
                refused.status(),
                "you cannot disable your own account — it would end your session",
            );
        }
    }
    let registry = state.registry.clone();
    let owned = subject.to_owned();
    let update = AccountUpdate {
        role: edit.console_role.clone(),
        disabled: edit.disabled,
        ..Default::default()
    };
    match write_off_runtime(move || admin_accounts::update_account(&registry, &owned, update)).await
    {
        Ok(WriteOutcome::Done(account)) => Outcome {
            status: StatusCode::OK,
            detail: None,
            account: serde_json::to_value(&account).ok(),
        },
        Ok(WriteOutcome::Missing) => {
            Outcome::refused(StatusCode::NOT_FOUND, "no console account for that subject")
        }
        Ok(WriteOutcome::LastAdmin) => Outcome::refused(
            StatusCode::CONFLICT,
            "refused: that would leave this launcher with nobody able to manage its console users \
             and roles",
        ),
        Ok(WriteOutcome::NoSuchRole(role)) => Outcome::refused(
            StatusCode::UNPROCESSABLE_ENTITY,
            format!("no console role {role:?} — create it first"),
        ),
        Err(err) => Outcome::refused(StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}")),
    }
}

fn relay_detail_of(status: StatusCode, bytes: &[u8]) -> Option<String> {
    (!status.is_success()).then(|| {
        let text = String::from_utf8_lossy(bytes);
        serde_json::from_str::<Value>(&text)
            .ok()
            .and_then(|value| value.get("detail")?.as_str().map(str::to_owned))
            .unwrap_or_else(|| text.trim().to_owned())
    })
}

/// A project without `rb2-permissions` has no `account_access` route, and its directory row is
/// still the record. Told from "unknown account" by FastAPI's own text for an unrouted path.
fn route_absent(status: StatusCode, bytes: &[u8]) -> bool {
    status == StatusCode::NOT_FOUND
        && relay_detail_of(status, bytes).as_deref() == Some("Not Found")
}

async fn write_directory(
    state: &AppState,
    target: RelayTarget<'_>,
    user_id: &str,
    edit: &Edit,
) -> Outcome {
    if !is_relayable_user_id(user_id) {
        return Outcome::refused(StatusCode::UNPROCESSABLE_ENTITY, "invalid user id");
    }
    let listed = relay_raw(
        state,
        target,
        Method::GET,
        "/api/auth/admin/users",
        None,
        Scope::Admin,
        DIRECTORY_TIMEOUT,
    )
    .await;
    let rows: Vec<Value> = match listed {
        Ok(relayed) if relayed.status.is_success() => {
            serde_json::from_slice(&relayed.bytes).unwrap_or_default()
        }
        Ok(relayed) => return Outcome::refused(relayed.status, "the project refused the read"),
        Err(response) => {
            return Outcome::refused(response.status(), "the project could not be reached")
        }
    };
    let Some(row) = rows.iter().find(|row| text(row, "user_id") == Some(user_id)) else {
        return Outcome::refused(StatusCode::NOT_FOUND, "unknown account");
    };
    let body = json!({
        "roles": edit.project_roles.clone().map_or_else(|| row["roles"].clone(), |roles| json!(roles)),
        "disabled": edit.disabled.unwrap_or_else(|| flag(row, "disabled")),
    });
    let path = format!("/api/auth/admin/users/{user_id}");
    match relay_raw(
        state,
        target,
        Method::PATCH,
        &path,
        Some(body),
        Scope::Admin,
        DIRECTORY_TIMEOUT,
    )
    .await
    {
        Ok(relayed) => Outcome {
            status: relayed.status,
            detail: relay_detail_of(relayed.status, &relayed.bytes),
            account: serde_json::from_slice(&relayed.bytes).ok(),
        },
        Err(response) => Outcome::refused(response.status(), "the project could not be reached"),
    }
}

/// The project half of a write: its one record, or its directory where it keeps no record.
pub(crate) async fn write_project(
    state: &AppState,
    target: RelayTarget<'_>,
    tenant: Option<&str>,
    user_id: &str,
    edit: &Edit,
    by: &str,
    linked: bool,
) -> Response {
    let outcome = project_outcome(state, target, tenant, user_id, edit, by, linked).await;
    (outcome.status, Json(outcome.account.unwrap_or_else(|| json!({"detail": outcome.detail}))))
        .into_response()
}

async fn project_outcome(
    state: &AppState,
    target: RelayTarget<'_>,
    tenant: Option<&str>,
    user_id: &str,
    edit: &Edit,
    by: &str,
    linked: bool,
) -> Outcome {
    let mut body = json!({ "user_id": user_id, "by": by, "linked": linked });
    if let Some(roles) = &edit.project_roles {
        body["roles"] = json!(roles);
        // Roles the identity contributor declares beside the catalog's: offered to the operator on
        // the same list, so they have to be acceptable from it.
        if let Ok(relayed) = relay_raw(
            state,
            target,
            Method::GET,
            "/api/auth/admin/users",
            None,
            Scope::Admin,
            DIRECTORY_TIMEOUT,
        )
        .await
        {
            body["offered_roles"] =
                json!(crate::admin::header_list(&relayed.headers, DIRECTORY_ROLES_HEADER));
        }
    }
    if let Some(disabled) = edit.disabled {
        body["disabled"] = json!(disabled);
    }
    if let Some(expires_at) = &edit.expires_at {
        body["expires_at"] = json!(expires_at);
    }
    let relayed = relay_raw(
        state,
        target,
        Method::PUT,
        &permissions_path("accounts", tenant_query(tenant)),
        Some(body),
        Scope::PermissionsManage,
        PERMISSIONS_TIMEOUT,
    )
    .await;
    match relayed {
        Ok(relayed) if route_absent(relayed.status, &relayed.bytes) => {
            write_directory(state, target, user_id, edit).await
        }
        Ok(relayed) => Outcome {
            status: relayed.status,
            detail: relay_detail_of(relayed.status, &relayed.bytes),
            account: serde_json::from_slice(&relayed.bytes)
                .ok()
                .filter(|_: &Value| relayed.status.is_success()),
        },
        Err(response) => Outcome::refused(response.status(), "the project could not be reached"),
    }
}

/// Both planes' outcomes as one answer: 200 when everything asked for happened, 207 when part did,
/// and the first refusal's status when nothing did.
fn answer(console: Option<Outcome>, project: Option<Outcome>) -> (StatusCode, Value) {
    let done = |outcome: &Option<Outcome>| outcome.as_ref().is_some_and(|o| o.status.is_success());
    let failed =
        |outcome: &Option<Outcome>| outcome.as_ref().is_some_and(|o| !o.status.is_success());
    let status = if !failed(&console) && !failed(&project) {
        StatusCode::OK
    } else if done(&console) || done(&project) {
        StatusCode::MULTI_STATUS
    } else {
        console
            .iter()
            .chain(project.iter())
            .map(|outcome| outcome.status)
            .find(|status| !status.is_success())
            .unwrap_or(StatusCode::BAD_REQUEST)
    };
    (
        status,
        json!({
            "console": console.as_ref().map(Outcome::json),
            "project": project.as_ref().map(Outcome::json),
        }),
    )
}

/// One person's edit, on the planes it concerns.
///
/// The console half goes first because it carries the refusals that must stop the whole write: the
/// last-owner guard and the self-lockout. A refused person keeps their project access too, rather
/// than ending up half disabled by a write the operator was told did not happen.
async fn apply(
    state: &AppState,
    principal: &AdminPrincipal,
    project: &str,
    tenant: Option<&str>,
    target: Target,
    edit: &Edit,
) -> (StatusCode, Value) {
    let target = match complete(state, target) {
        Ok(target) => target,
        Err(err) => {
            return (StatusCode::UNPROCESSABLE_ENTITY, json!({ "detail": format!("{err:#}") }))
        }
    };
    if target.subject.is_none() && target.user_id.is_none() {
        return (StatusCode::UNPROCESSABLE_ENTITY, json!({ "detail": "name an account" }));
    }
    // A change for a plane this account is not on is refused rather than quietly dropped: a 200
    // would tell the operator a role was set that nothing holds.
    if (edit.console_role.is_some() && target.subject.is_none())
        || ((edit.project_roles.is_some() || edit.expires_at.is_some()) && target.user_id.is_none())
    {
        return (
            StatusCode::CONFLICT,
            json!({ "detail": "this account is not on the plane that change is for" }),
        );
    }
    let wants_console =
        target.subject.is_some() && (edit.console_role.is_some() || edit.disabled.is_some());
    let wants_project = target.user_id.is_some()
        && (edit.project_roles.is_some() || edit.expires_at.is_some() || edit.disabled.is_some());
    let may_console = principal.permissions.allows(perm::CONSOLE_USERS_MANAGE);
    let may_project = principal.permissions.allows(perm::PROJECT_USERS_MANAGE);
    if (edit.console_role.is_some() && !may_console)
        || ((edit.project_roles.is_some() || edit.expires_at.is_some()) && !may_project)
    {
        return (
            StatusCode::FORBIDDEN,
            json!({ "detail": "that change needs a permission you do not hold" }),
        );
    }
    let console = if !wants_console {
        None
    } else if !may_console {
        Some(Outcome::refused(StatusCode::FORBIDDEN, "needs Manage console users"))
    } else {
        Some(
            write_console(state, principal, target.subject.as_deref().unwrap_or_default(), edit)
                .await,
        )
    };
    if console.as_ref().is_some_and(|o| {
        matches!(o.status, StatusCode::CONFLICT | StatusCode::UNPROCESSABLE_ENTITY)
    }) {
        return answer(console, None);
    }
    let project_outcome_ = if !wants_project {
        None
    } else if !may_project {
        Some(Outcome::refused(StatusCode::FORBIDDEN, "needs Manage project users"))
    } else {
        Some(
            project_outcome(
                state,
                RelayTarget { project, instance: None },
                tenant,
                target.user_id.as_deref().unwrap_or_default(),
                edit,
                &principal.subject,
                target.subject.is_some(),
            )
            .await,
        )
    };
    answer(console, project_outcome_)
}

/// `PATCH /api/agents/{name}/access/accounts` — one person's edit across both planes.
pub async fn edit_account(
    State(state): State<AppState>,
    Path(name): Path<String>,
    Extension(principal): Extension<AdminPrincipal>,
    Json(body): Json<EditBody>,
) -> Response {
    if let Some(missing) = not_this_project(&state, &name).await {
        return missing;
    }
    let (status, value) =
        apply(&state, &principal, &name, body.tenant.as_deref(), body.target, &body.edit).await;
    (status, Json(value)).into_response()
}

#[derive(Deserialize)]
pub struct BulkBody {
    /// The accounts selected, by name: never a filter, so what runs is what the operator saw ticked.
    accounts: Vec<Target>,
    disabled: bool,
    #[serde(default)]
    tenant: Option<String>,
}

/// `POST /api/agents/{name}/access/bulk` — enable or disable a named selection, per account.
pub async fn bulk_accounts(
    State(state): State<AppState>,
    Path(name): Path<String>,
    Extension(principal): Extension<AdminPrincipal>,
    Json(body): Json<BulkBody>,
) -> Response {
    if let Some(missing) = not_this_project(&state, &name).await {
        return missing;
    }
    if body.accounts.is_empty() || body.accounts.len() > MAX_BULK {
        return (
            StatusCode::UNPROCESSABLE_ENTITY,
            format!("a bulk action names between 1 and {MAX_BULK} accounts\n"),
        )
            .into_response();
    }
    let edit = Edit { disabled: Some(body.disabled), ..Default::default() };
    let mut results = Vec::with_capacity(body.accounts.len());
    for target in body.accounts {
        let named = json!({ "subject": target.subject, "user_id": target.user_id });
        let (status, value) =
            apply(&state, &principal, &name, body.tenant.as_deref(), target, &edit).await;
        results.push(json!({ "account": named, "status": status.as_u16(), "outcome": value }));
    }
    let failed = results.iter().filter(|row| row["status"] != json!(200)).count();
    Json(json!({ "results": results, "failed": failed })).into_response()
}

/// `DELETE /api/agents/{name}/access/accounts` — remove a person from the planes named. Their
/// history is not touched (ADR 0147); erasing it is a separate operation.
pub async fn remove_account(
    State(state): State<AppState>,
    Path(name): Path<String>,
    Extension(principal): Extension<AdminPrincipal>,
    Json(body): Json<EditBody>,
) -> Response {
    if let Some(missing) = not_this_project(&state, &name).await {
        return missing;
    }
    let target = match complete(&state, body.target) {
        Ok(target) => target,
        Err(err) => {
            return (StatusCode::UNPROCESSABLE_ENTITY, format!("{err:#}\n")).into_response()
        }
    };
    let console = match &target.subject {
        None => None,
        Some(_) if !principal.permissions.allows(perm::CONSOLE_USERS_MANAGE) => {
            Some(Outcome::refused(StatusCode::FORBIDDEN, "needs Manage console users"))
        }
        Some(subject) => {
            if refuse_self_lockout(&principal, subject, "delete").is_some() {
                Some(Outcome::refused(StatusCode::CONFLICT, "you cannot delete your own account"))
            } else {
                let registry = state.registry.clone();
                let owned = subject.clone();
                Some(match write_off_runtime(move || admin_accounts::delete_account(&registry, &owned)).await {
                    Ok(WriteOutcome::Done(())) => Outcome { status: StatusCode::OK, detail: None, account: None },
                    Ok(WriteOutcome::Missing) => Outcome::refused(StatusCode::NOT_FOUND, "no such account"),
                    Ok(_) => Outcome::refused(
                        StatusCode::CONFLICT,
                        "refused: that would leave this launcher with nobody able to manage its \
                         console users and roles",
                    ),
                    Err(err) => Outcome::refused(StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}")),
                })
            }
        }
    };
    if console.as_ref().is_some_and(|o| o.status == StatusCode::CONFLICT) {
        let (status, value) = answer(console, None);
        return (status, Json(value)).into_response();
    }
    let project = match &target.user_id {
        None => None,
        Some(_) if !principal.permissions.allows(perm::PROJECT_USERS_MANAGE) => {
            Some(Outcome::refused(StatusCode::FORBIDDEN, "needs Manage project users"))
        }
        Some(user_id) if !is_relayable_user_id(user_id) => {
            Some(Outcome::refused(StatusCode::UNPROCESSABLE_ENTITY, "invalid user id"))
        }
        Some(user_id) => {
            let relay = RelayTarget { project: &name, instance: None };
            let mut query = format!("user_id={}", encoded(user_id));
            if let Some(tenant) = tenant_query(body.tenant.as_deref()) {
                query = format!("{query}&{tenant}");
            }
            // Forgetting the record is idempotent, and a project with no such route has none.
            let forgotten = relay_raw(
                &state,
                relay,
                Method::DELETE,
                &permissions_path("accounts", Some(query)),
                None,
                Scope::PermissionsManage,
                PERMISSIONS_TIMEOUT,
            )
            .await;
            let path = format!("/api/auth/admin/users/{user_id}");
            let removed = relay_raw(
                &state,
                relay,
                Method::DELETE,
                &path,
                None,
                Scope::Admin,
                DIRECTORY_TIMEOUT,
            )
            .await;
            Some(match (removed, forgotten) {
                (Ok(relayed), _) if relayed.status.is_success() => {
                    Outcome { status: StatusCode::OK, detail: None, account: None }
                }
                // The contributor keeps its own directory: its record here is what was removed.
                (Ok(relayed), Ok(forgotten))
                    if relayed.status == StatusCode::NOT_FOUND && forgotten.status.is_success() =>
                {
                    Outcome { status: StatusCode::OK, detail: None, account: None }
                }
                (Ok(relayed), _) => Outcome {
                    status: relayed.status,
                    detail: relay_detail_of(relayed.status, &relayed.bytes),
                    account: None,
                },
                (Err(response), _) => {
                    Outcome::refused(response.status(), "the project could not be reached")
                }
            })
        }
    };
    let (status, value) = answer(console, project);
    (status, Json(value)).into_response()
}

#[derive(Deserialize)]
pub struct EffectiveQuery {
    #[serde(default)]
    subject: Option<String>,
    #[serde(default)]
    user_id: Option<String>,
    #[serde(default)]
    tenant: Option<String>,
}

/// `GET /api/agents/{name}/access/effective` — what one person holds right now, on each plane, as
/// that plane's own evaluator answers. Read: each half needs its own read permission.
pub async fn effective(
    State(state): State<AppState>,
    Path(name): Path<String>,
    Extension(principal): Extension<AdminPrincipal>,
    Query(query): Query<EffectiveQuery>,
) -> Response {
    if let Some(missing) = not_this_project(&state, &name).await {
        return missing;
    }
    let target = match complete(&state, Target { subject: query.subject, user_id: query.user_id }) {
        Ok(target) => target,
        Err(err) => {
            return (StatusCode::UNPROCESSABLE_ENTITY, format!("{err:#}\n")).into_response()
        }
    };
    let console = match (&target.subject, principal.permissions.allows(perm::CONSOLE_USERS_READ)) {
        (Some(subject), true) => match admin_accounts::get_account(&state.registry, subject) {
            Ok(Some(account)) => {
                let role = admin_roles::get_role(&state.registry, &account.role).ok().flatten();
                Some(admin_roles::resolve(role.as_ref(), &account.overrides, chrono::Utc::now()))
            }
            Ok(None) => None,
            Err(err) => {
                return (StatusCode::INTERNAL_SERVER_ERROR, format!("{err:#}\n")).into_response()
            }
        },
        _ => None,
    };
    let project = match &target.user_id {
        Some(user_id) if principal.permissions.allows(perm::PROJECT_SCOPES_READ) => {
            let mut parts = vec![format!("user_id={}", encoded(user_id))];
            parts.extend(tenant_query(query.tenant.as_deref()));
            if target.subject.is_some() {
                parts.push("linked=true".to_owned());
            }
            relay_raw(
                &state,
                RelayTarget { project: &name, instance: None },
                Method::GET,
                &permissions_path("accounts/effective", Some(parts.join("&"))),
                None,
                Scope::PermissionsRead,
                PERMISSIONS_TIMEOUT,
            )
            .await
            .ok()
            .filter(|relayed| relayed.status.is_success())
            .and_then(|relayed| serde_json::from_slice::<Value>(&relayed.bytes).ok())
        }
        _ => None,
    };
    Json(json!({ "console": console, "project": project })).into_response()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn links(pairs: &[(&str, &str)]) -> HashMap<String, String> {
        pairs.iter().map(|(a, b)| ((*a).to_owned(), (*b).to_owned())).collect()
    }

    fn console(subject: &str) -> Value {
        json!({ "subject": subject, "display_name": subject, "role": "viewer", "disabled": false })
    }

    fn person(user_id: &str, email: &str, verified: bool) -> Value {
        json!({ "user_id": user_id, "email": email, "email_verified": verified, "kind": "person",
                "roles": [], "disabled": false, "in_directory": true })
    }

    #[test]
    fn a_sign_in_link_joins_a_person_into_one_row() {
        let rows = join_accounts(
            vec![console("ada@corp.example")],
            vec![person("google_1", "other@corp.example", false)],
            &links(&[("google_1", "ada@corp.example")]),
            &HashMap::new(),
        );
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0]["subject"], "ada@corp.example");
        assert_eq!(rows[0]["user_id"], "google_1");
        assert_eq!(rows[0]["linked_by"], "sign-in");
    }

    #[test]
    fn a_person_with_no_directory_row_keeps_the_id_a_sign_in_recorded() {
        let rows = join_accounts(
            vec![console("ada@corp.example")],
            vec![],
            &links(&[("ada@corp.example", "ada@corp.example")]),
            &HashMap::new(),
        );
        assert_eq!(rows[0]["user_id"], "ada@corp.example");
        assert!(rows[0]["project"].is_null());
    }

    #[test]
    fn exactly_one_verified_address_joins_and_two_do_not() {
        let addresses = links(&[("ada@corp.example", "ada@corp.example")]);
        let joined = join_accounts(
            vec![console("ada@corp.example")],
            vec![person("acct_1", "Ada@corp.example", true)],
            &HashMap::new(),
            &addresses,
        );
        assert_eq!(joined.len(), 1);
        assert_eq!(joined[0]["linked_by"], "address");

        let ambiguous = join_accounts(
            vec![console("ada@corp.example")],
            vec![
                person("acct_1", "ada@corp.example", true),
                person("acct_2", "ada@corp.example", true),
            ],
            &HashMap::new(),
            &addresses,
        );
        assert_eq!(ambiguous.len(), 3, "an address two accounts verified names neither");
    }

    #[test]
    fn an_unverified_address_does_not_join_but_a_pending_grant_does() {
        let addresses = links(&[("ada@corp.example", "ada@corp.example")]);
        let unverified = join_accounts(
            vec![console("ada@corp.example")],
            vec![person("acct_1", "ada@corp.example", false)],
            &HashMap::new(),
            &addresses,
        );
        assert_eq!(unverified.len(), 2);
        let mut grant = person("acct_1", "ada@corp.example", false);
        grant["pending"] = json!(true);
        let pending = join_accounts(
            vec![console("ada@corp.example")],
            vec![grant],
            &HashMap::new(),
            &addresses,
        );
        assert_eq!(pending.len(), 1);
        assert_eq!(pending[0]["linked_by"], "pending");
    }

    #[test]
    fn a_service_account_never_joins_whatever_it_claims() {
        let mut service = person("service-account_1", "ada@corp.example", true);
        service["kind"] = json!("service_account");
        service["origin"] = json!("automatic");
        let rows = join_accounts(
            vec![console("ada@corp.example")],
            vec![service],
            &links(&[("service-account_1", "ada@corp.example")]),
            &links(&[("ada@corp.example", "ada@corp.example")]),
        );
        assert_eq!(rows.len(), 2);
        let found = rows.iter().find(|row| row["kind"] == "service_account").unwrap();
        assert!(found["console"].is_null());
        assert_eq!(found["origin"], "automatic");
    }

    #[test]
    fn kind_is_never_read_off_an_id_or_a_name() {
        let mut row = person("service-account_1", "x@corp.example", true);
        row["name"] = json!("slack-auto-bot");
        let rows = join_accounts(vec![], vec![row], &HashMap::new(), &HashMap::new());
        assert_eq!(rows[0]["kind"], "person");
        assert!(rows[0]["origin"].is_null());
    }

    #[test]
    fn a_usage_only_row_says_nothing_about_its_kind() {
        let row =
            json!({ "user_id": "ghost", "roles": [], "disabled": false, "in_directory": false });
        let rows = join_accounts(vec![], vec![row], &HashMap::new(), &HashMap::new());
        assert_eq!(rows[0]["kind"], "unknown");
    }

    #[test]
    fn a_disabled_plane_disables_the_row() {
        let mut row = person("acct_1", "ada@corp.example", true);
        row["disabled"] = json!(true);
        let rows = join_accounts(
            vec![console("ada@corp.example")],
            vec![row],
            &links(&[("acct_1", "ada@corp.example")]),
            &HashMap::new(),
        );
        assert_eq!(rows[0]["disabled"], true);
    }

    #[test]
    fn partial_writes_are_told_apart_from_refusals() {
        let ok = || Some(Outcome { status: StatusCode::OK, detail: None, account: None });
        let down = || Some(Outcome::refused(StatusCode::SERVICE_UNAVAILABLE, "down"));
        assert_eq!(answer(ok(), ok()).0, StatusCode::OK);
        assert_eq!(answer(ok(), down()).0, StatusCode::MULTI_STATUS);
        assert_eq!(answer(down(), None).0, StatusCode::SERVICE_UNAVAILABLE);
        assert_eq!(answer(None, ok()).0, StatusCode::OK);
    }
}
