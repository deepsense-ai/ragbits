//! The developer sign-in (ADR 0167): a console sign-in provider with no issuer, for a launcher
//! only this machine can reach.
//!
//! There is still one sign-in (ADR 0144). The developer provider is an entry in
//! `[[server.console_auth.providers]]` with `kind = "developer"`, refused at boot unless the
//! launcher is bound to loopback and serves no other host (`config::refuse_remote_developer_sign_in`).
//! Choosing it lands on the launcher's own sign-in page, which offers the **remembered developer
//! users** and a form to describe a new one. Signing in runs the same steps a redirect callback runs
//! after the issuer answered (`admin::establish_session`): the application's login hook with
//! `provider` set to this entry's name, `email_verified: true` and the [`DeveloperRecord`] beside
//! it, then a launcher session and its application identity.
//!
//! Remembered users live in `auth/developer_users`, keyed by address. They are a convenience of
//! this page and nothing else: no session, account or grant is derived from a row here — only from
//! a sign-in the person asked for.

use std::collections::{BTreeMap, BTreeSet};

use crate::store::{ReadableTable, TableDefinition};
use anyhow::Result;
use axum::{
    extract::{Query, State},
    http::{HeaderMap, StatusCode},
    middleware,
    response::{IntoResponse, Response},
    routing::{delete, get, post},
    Json, Router,
};
use serde::{Deserialize, Serialize};

use crate::server::AppState;

const USERS: TableDefinition<&str, &str> = TableDefinition::new("auth/developer_users");

/// The console page that renders the developer sign-in (`launcher/console`'s `SignInGate`).
const CONSOLE_PAGE: &str = "/admin/?developer=console";
/// The same page, finishing at the application rather than the console.
const APPLICATION_PAGE: &str = "/admin/?developer=application";

/// Bounds on one record, so a remembered row stays a small thing to store and relay.
const MAX_ENTRIES: usize = 64;
const MAX_TEXT_CHARS: usize = 256;

/// Who the developer says they are — what the application's login hook receives as `developer`.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct DeveloperRecord {
    pub email: String,
    #[serde(default)]
    pub full_name: String,
    /// What an identity provider would have said about this person.
    #[serde(default)]
    pub groups: Vec<String>,
    /// The application roles this person holds.
    #[serde(default)]
    pub roles: Vec<String>,
    /// Scopes granted to this person directly, through the application's scope source.
    #[serde(default)]
    pub scopes: Vec<String>,
    /// Free-form key/value attributes the application may read off the user.
    #[serde(default)]
    pub attributes: BTreeMap<String, String>,
}

impl DeveloperRecord {
    /// The record as it is stored and sent: the address normalized and shaped like one, every list
    /// trimmed, de-duplicated and sorted, empty entries dropped, everything bounded.
    pub fn normalized(self) -> Result<Self, String> {
        let email = crate::admin_accounts::normalize_address(&self.email);
        if !crate::admin_accounts::address_shaped(&email) {
            return Err(format!("{:?} is not an email address", self.email));
        }
        let clean = |values: Vec<String>| -> Vec<String> {
            values
                .into_iter()
                .map(|value| value.trim().to_owned())
                .filter(|value| !value.is_empty())
                .collect::<BTreeSet<_>>()
                .into_iter()
                .collect()
        };
        let record = Self {
            email,
            full_name: self.full_name.trim().to_owned(),
            groups: clean(self.groups),
            roles: clean(self.roles),
            scopes: clean(self.scopes),
            attributes: self
                .attributes
                .into_iter()
                .map(|(key, value)| (key.trim().to_owned(), value))
                .filter(|(key, _)| !key.is_empty())
                .collect(),
        };
        let too_long = |text: &str| text.chars().count() > MAX_TEXT_CHARS;
        let lists = [&record.groups, &record.roles, &record.scopes];
        if lists.iter().any(|list| list.len() > MAX_ENTRIES)
            || record.attributes.len() > MAX_ENTRIES
        {
            return Err(format!("at most {MAX_ENTRIES} groups, roles, scopes or attributes"));
        }
        if too_long(&record.full_name)
            || lists.iter().flat_map(|list| list.iter()).any(|value| too_long(value))
            || record.attributes.iter().any(|(key, value)| too_long(key) || too_long(value))
        {
            return Err(format!("every value is at most {MAX_TEXT_CHARS} characters"));
        }
        Ok(record)
    }

    fn identity(&self) -> crate::console_oidc::ExternalIdentity {
        crate::console_oidc::ExternalIdentity {
            access_token: None,
            refresh_token: None,
            expires_in: None,
            // The address is the subject: there is no issuer whose opaque id could outlive it.
            subject: self.email.clone(),
            email: self.email.clone(),
            email_verified: true,
            developer: Some(self.clone()),
            issuer: None,
            forwarded_claims: Default::default(),
            previous_subject: None,
        }
    }
}

/// Where `/api/auth/login/{developer}` sends the browser. An application sign-in carries its
/// `return_to` on to the page, which hands it back to `POST /api/auth/developer/sign-in`; one that
/// is not a same-origin relative path is dropped.
pub fn page_path(application: bool, return_to: Option<&str>) -> String {
    if !application {
        return CONSOLE_PAGE.to_owned();
    }
    match return_to.and_then(crate::console_oidc::safe_return_to) {
        Some(return_to) => {
            format!("{APPLICATION_PAGE}&return_to={}", crate::console_oidc::urlencode(return_to))
        }
        None => APPLICATION_PAGE.to_owned(),
    }
}

/// The page's routes, mounted outside the console gate — they are how a caller becomes signed in —
/// and answering 404 unless this launcher declares a developer sign-in. The writes refuse a
/// cross-site browser, as the password login does.
pub fn routes(state: &AppState) -> Router<AppState> {
    if state.console_providers.developer().is_none() {
        return Router::new();
    }
    Router::new().route("/api/auth/developer/users", get(list)).merge(
        Router::new()
            .route("/api/auth/developer/users", delete(forget))
            .route("/api/auth/developer/sign-in", post(sign_in))
            .route_layer(middleware::from_fn_with_state(
                state.clone(),
                crate::admin_auth::refuse_cross_site,
            )),
    )
}

/// `GET /api/auth/developer/users` — the remembered users, and the project's scope and role names
/// to offer in the form.
async fn list(State(state): State<AppState>) -> Response {
    let registry = state.registry.clone();
    let users = match tokio::task::spawn_blocking(move || remembered(&registry)).await {
        Ok(Ok(users)) => users,
        _ => {
            return (StatusCode::SERVICE_UNAVAILABLE, "developer users unreadable\n")
                .into_response()
        }
    };
    let catalog = crate::admin::developer_catalog(&state).await;
    let mut response = Json(serde_json::json!({
        "users": users,
        "scopes": catalog["scopes"],
        "roles": catalog["roles"],
    }))
    .into_response();
    response.headers_mut().insert(hyper::header::CACHE_CONTROL, "no-store".parse().unwrap());
    response
}

#[derive(Deserialize)]
struct Forget {
    email: String,
}

/// `DELETE /api/auth/developer/users?email=` — forget one remembered user. The account and
/// anything it did stay; this page simply stops offering it.
async fn forget(State(state): State<AppState>, Query(query): Query<Forget>) -> Response {
    let registry = state.registry.clone();
    let email = crate::admin_accounts::normalize_address(&query.email);
    match tokio::task::spawn_blocking(move || remove(&registry, &email)).await {
        Ok(Ok(true)) => StatusCode::NO_CONTENT.into_response(),
        Ok(Ok(false)) => StatusCode::NOT_FOUND.into_response(),
        _ => (StatusCode::SERVICE_UNAVAILABLE, "developer users unwritable\n").into_response(),
    }
}

#[derive(Deserialize)]
struct SignIn {
    #[serde(flatten)]
    record: DeveloperRecord,
    /// Finish at the application (`/`) rather than the console.
    #[serde(default)]
    application: bool,
    /// Where an application sign-in finishes instead of `/`, when it is a same-origin relative
    /// path (`console_oidc::safe_return_to`); ignored otherwise.
    #[serde(default)]
    return_to: Option<String>,
}

/// `POST /api/auth/developer/sign-in` — sign in as the described person and remember them.
///
/// Answers `{"redirect": ...}` with the session cookies, or `{"signin": <refusal>}` with the same
/// refusal codes a redirect callback lands on the console with.
async fn sign_in(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(body): Json<SignIn>,
) -> Response {
    let Some(provider) = state.console_providers.developer() else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let record = match body.record.normalized() {
        Ok(record) => record,
        Err(message) => {
            return (StatusCode::UNPROCESSABLE_ENTITY, Json(serde_json::json!({"detail": message})))
                .into_response()
        }
    };
    let secure = crate::admin::cookies_secure(&state).await;
    let session = match crate::admin::establish_session(
        &state,
        provider.name(),
        &record.identity(),
        &headers,
    )
    .await
    {
        Ok(session) => session,
        Err(refusal) => {
            let status = if refusal == "unavailable" {
                StatusCode::SERVICE_UNAVAILABLE
            } else {
                StatusCode::FORBIDDEN
            };
            return (status, Json(serde_json::json!({"signin": refusal}))).into_response();
        }
    };
    let registry = state.registry.clone();
    let remembered = record.clone();
    if let Err(err) = tokio::task::spawn_blocking(move || remember(&registry, &remembered))
        .await
        .map_err(anyhow::Error::from)
        .and_then(|result| result)
    {
        // The person is signed in either way; the page only loses its shortcut.
        tracing::warn!("cannot remember developer user {}: {err:#}", record.email);
    }
    let landing = if body.application {
        body.return_to.as_deref().and_then(crate::console_oidc::safe_return_to).unwrap_or("/")
    } else {
        "/admin/"
    };
    crate::admin::with_session_cookies(
        &state,
        Json(serde_json::json!({"redirect": landing})).into_response(),
        &session,
        secure,
    )
    .await
}

fn remembered(registry: &crate::registry::Registry) -> Result<Vec<DeveloperRecord>> {
    let txn = registry.database().begin_read()?;
    let table = match txn.open_table(USERS) {
        Ok(table) => table,
        Err(crate::store::TableError::TableDoesNotExist(_)) => return Ok(Vec::new()),
        Err(error) => return Err(error.into()),
    };
    let mut users = Vec::new();
    for row in table.iter()? {
        let (_, value) = row?;
        users.push(serde_json::from_str(value.value())?);
    }
    Ok(users)
}

fn remember(registry: &crate::registry::Registry, record: &DeveloperRecord) -> Result<()> {
    let txn = registry.database().begin_write()?;
    txn.open_table(USERS)?
        .insert(record.email.as_str(), serde_json::to_string(record)?.as_str())?;
    txn.commit()?;
    Ok(())
}

fn remove(registry: &crate::registry::Registry, email: &str) -> Result<bool> {
    let txn = registry.database().begin_write()?;
    let removed = txn.open_table(USERS)?.remove(email)?.is_some();
    txn.commit()?;
    Ok(removed)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::{ConsoleProviderConfig, ConsoleProviderKind};
    use axum::{body::Body, http::Request};
    use http_body_util::BodyExt;
    use std::sync::Arc;
    use tower::ServiceExt;

    fn developer() -> ConsoleProviderConfig {
        toml::from_str("name = 'developer'\nkind = 'developer'\ndisplay_name = 'Developer'")
            .unwrap()
    }

    async fn state(_shared: bool) -> AppState {
        let mut state = crate::admin_auth::test_state();
        state.console_providers =
            Arc::new(crate::console_oidc::ConsoleProviders::build(&[developer()]).unwrap());
        let config: crate::config::Config =
            toml::from_str("[project]\nname = 'test'\npath = '.'\n").unwrap();
        state.config.write().await.project = config.project;
        state.config.write().await.server.console_auth = Some(crate::config::ConsoleAuthConfig {
            allowed_domains: vec![],
            providers: vec![developer()],
            session_ttl_hours: None,
        });
        state
    }

    fn record(email: &str) -> serde_json::Value {
        serde_json::json!({
            "email": email, "full_name": "Ada Lovelace", "groups": ["eng", " eng "],
            "roles": ["admin"], "scopes": ["reports:read"], "attributes": {"team": "core"},
            "application": true,
        })
    }

    async fn call(
        state: &AppState,
        method: &str,
        uri: &str,
        body: Option<serde_json::Value>,
    ) -> Response {
        routes(state)
            .with_state(state.clone())
            .oneshot(
                Request::builder()
                    .method(method)
                    .uri(uri)
                    .header("content-type", "application/json")
                    .body(body.map_or_else(Body::empty, |body| Body::from(body.to_string())))
                    .unwrap(),
            )
            .await
            .unwrap()
    }

    async fn json(response: Response) -> serde_json::Value {
        serde_json::from_slice(&response.into_body().collect().await.unwrap().to_bytes()).unwrap()
    }

    #[test]
    fn a_record_is_normalized_and_bounded() {
        let record = DeveloperRecord {
            email: " Ada@Example.com ".into(),
            groups: vec!["b".into(), " a ".into(), "b".into(), "".into()],
            ..Default::default()
        }
        .normalized()
        .unwrap();
        assert_eq!(record.email, "ada@example.com");
        assert_eq!(record.groups, vec!["a", "b"]);
        assert!(DeveloperRecord { email: "admin".into(), ..Default::default() }
            .normalized()
            .is_err());
        assert!(DeveloperRecord {
            email: "ada@example.com".into(),
            scopes: (0..=MAX_ENTRIES).map(|n| format!("s{n}")).collect(),
            ..Default::default()
        }
        .normalized()
        .is_err());
    }

    #[test]
    fn the_hook_identity_is_verified_and_carries_the_record() {
        let record = DeveloperRecord { email: "ada@example.com".into(), ..Default::default() };
        let identity = record.identity();
        assert!(identity.email_verified);
        assert_eq!(identity.subject, "ada@example.com");
        assert_eq!(identity.developer, Some(record));
    }

    #[tokio::test]
    async fn the_routes_exist_only_with_a_developer_provider() {
        let mut state = state(true).await;
        state.console_providers =
            Arc::new(crate::console_oidc::ConsoleProviders::build(&[]).unwrap());
        let response = call(&state, "GET", "/api/auth/developer/users", None).await;
        assert_eq!(response.status(), StatusCode::NOT_FOUND);
    }

    #[tokio::test]
    async fn a_sign_in_creates_an_account_session_and_remembers_the_user() {
        let state = state(true).await;
        // An owner exists, so a new address becomes an ordinary account, as with Google.
        let owner: crate::admin_accounts::Account = serde_json::from_value(serde_json::json!({
            "subject": "owner@example.com", "display_name": "Owner", "role": "admin",
            "disabled": false, "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z"
        }))
        .unwrap();
        crate::admin_accounts::create_account(&state.registry, &owner, None).unwrap();

        let response =
            call(&state, "POST", "/api/auth/developer/sign-in", Some(record("Ada@Example.com")))
                .await;
        assert_eq!(response.status(), StatusCode::OK);
        let cookies: Vec<_> = response
            .headers()
            .get_all(hyper::header::SET_COOKIE)
            .iter()
            .filter_map(|value| value.to_str().ok().map(str::to_owned))
            .collect();
        assert!(cookies
            .iter()
            .any(|cookie| cookie.starts_with(&format!("{}=", crate::shared_auth::COOKIE))));
        assert_eq!(json(response).await["redirect"], "/");

        let listed = json(call(&state, "GET", "/api/auth/developer/users", None).await).await;
        assert_eq!(listed["users"][0]["email"], "ada@example.com");
        assert_eq!(listed["users"][0]["groups"], serde_json::json!(["eng"]));

        let forgotten =
            call(&state, "DELETE", "/api/auth/developer/users?email=ada@example.com", None).await;
        assert_eq!(forgotten.status(), StatusCode::NO_CONTENT);
        let listed = json(call(&state, "GET", "/api/auth/developer/users", None).await).await;
        assert_eq!(listed["users"], serde_json::json!([]));
    }

    #[tokio::test]
    async fn an_application_sign_in_finishes_at_a_safe_return_to_only() {
        let state = state(true).await;
        let owner: crate::admin_accounts::Account = serde_json::from_value(serde_json::json!({
            "subject": "owner@example.com", "display_name": "Owner", "role": "admin",
            "disabled": false, "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z"
        }))
        .unwrap();
        crate::admin_accounts::create_account(&state.registry, &owner, None).unwrap();
        for (return_to, landing) in [
            ("/oauth/authorize?request=abc", "/oauth/authorize?request=abc"),
            ("https://evil.example/", "/"),
            ("//evil.example/", "/"),
        ] {
            let mut body = record("ada@example.com");
            body["return_to"] = return_to.into();
            let response = call(&state, "POST", "/api/auth/developer/sign-in", Some(body)).await;
            assert_eq!(response.status(), StatusCode::OK);
            assert_eq!(json(response).await["redirect"], landing, "{return_to}");
        }
    }

    #[tokio::test]
    async fn a_malformed_record_is_refused_before_anything_is_written() {
        let state = state(true).await;
        let response =
            call(&state, "POST", "/api/auth/developer/sign-in", Some(record("admin"))).await;
        assert_eq!(response.status(), StatusCode::UNPROCESSABLE_ENTITY);
        assert!(remembered(&state.registry).unwrap().is_empty());
    }

    #[tokio::test]
    async fn an_application_refusal_is_reported_and_nobody_is_remembered() {
        let state = state(true).await;
        state.config.write().await.server.console_auth.as_mut().unwrap().allowed_domains =
            vec!["blocked.example".into()];
        // No project instance answers, so the hook cannot admit anyone.
        let response =
            call(&state, "POST", "/api/auth/developer/sign-in", Some(record("ada@example.com")))
                .await;
        assert_eq!(response.status(), StatusCode::FORBIDDEN);
        assert_eq!(json(response).await["signin"], "application_refused");
        assert!(remembered(&state.registry).unwrap().is_empty());
    }

    #[test]
    fn the_login_route_sends_a_developer_to_the_launchers_page() {
        let provider = crate::console_oidc::ConsoleProviders::build(&[developer()]).unwrap();
        assert!(provider.developer().is_some_and(|developer| developer.configured()));
        assert_eq!(page_path(true, None), APPLICATION_PAGE);
        assert_eq!(page_path(false, Some("/x")), CONSOLE_PAGE);
        assert_eq!(
            page_path(true, Some("/oauth/authorize?request=abc")),
            "/admin/?developer=application&return_to=%2Foauth%2Fauthorize%3Frequest%3Dabc"
        );
        assert_eq!(page_path(true, Some("//evil.example/")), APPLICATION_PAGE);
        assert_eq!(developer().kind, ConsoleProviderKind::Developer);
    }
}
