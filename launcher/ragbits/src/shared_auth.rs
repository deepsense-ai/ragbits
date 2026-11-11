//! Shared browser authentication. The launcher retains session authority; Python hooks only
//! admit application identities and store integration credentials.
use crate::store::{ReadableTable, TableDefinition};
use crate::{admin_accounts, server::AppState};
use anyhow::{bail, Context, Result};
use axum::{
    body::Body,
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    Json,
};
use http_body_util::BodyExt;
use serde::{Deserialize, Serialize};

pub const COOKIE: &str = "ragbits_session";
pub const ASSERTION: &str = "x-ragbits-user-token";
const HOOK_POLICY: TableDefinition<&str, &str> = TableDefinition::new("auth/hook_policy");
const APPLICATIONS: TableDefinition<&str, &str> = TableDefinition::new("auth/application_sessions");

#[derive(Clone, Serialize, Deserialize)]
pub struct ApplicationIdentity {
    pub user_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tenant_key: Option<String>,
    pub session_id: String,
    pub email: String,
    #[serde(default)]
    pub email_verified: bool,
    pub full_name: String,
    /// The console role the application asserts for this sign-in (ADR 0195).
    /// Absent, the application has no opinion and the account's role stands;
    /// empty, the person holds no console role.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub console_role: Option<String>,
    /// The id this application's own principals carry for this person, where that is not `user_id`
    /// — what the launcher links its account to (ADR 0222).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub account_id: Option<String>,
    /// Resolved fresh from launcher accounts; a hook cannot supply these grants.
    #[serde(default)]
    pub permissions: crate::admin_roles::Permissions,
}

/// The hook is fixed to the owned project's host, not a browser-selected URL. OAuth tokens
/// appear only in this private request and are never written into launcher session records.
pub async fn prepare(
    state: &AppState,
    provider: &str,
    identity: &crate::console_oidc::ExternalIdentity,
) -> Result<Option<ApplicationIdentity>> {
    let config = state.config.read().await;
    let allowed_domains = config
        .server
        .console_auth
        .as_ref()
        .map(|auth| auth.allowed_domains.clone())
        .unwrap_or_default();
    let project = config.project.clone();
    drop(config);
    if provider != "password" && !identity.email_verified {
        bail!("verified email required");
    }
    let domain = identity.email.rsplit_once('@').map(|(_, domain)| domain).unwrap_or("");
    if !allowed_domains.is_empty()
        && !allowed_domains.iter().any(|allowed| allowed.eq_ignore_ascii_case(domain))
    {
        bail!("email domain is not admitted");
    }
    let instance = match project {
        Some(crate::config::Project { name, record }) => {
            state.provider.healthy_upstream(&name, &record).await
        }
        None => None,
    };
    let discovered = if let Some(instance) = &instance {
        let document = crate::admin::fetch_agent_json(
            &state.client,
            &instance.upstream,
            "/api/console/feature-config",
            Some(&state.identity.mint(&instance.id, crate::identity::Scope::FeaturesRead)),
            std::time::Duration::from_secs(5),
        )
        .await
        .context("authentication policy unavailable")?;
        Some(
            document
                .pointer("/features/auth/login_hook")
                .and_then(serde_json::Value::as_bool)
                .unwrap_or(false),
        )
    } else {
        None
    };
    // Keep the last successful policy: a stopped hook must never become permission to bypass it.
    let registry = state.registry.clone();
    let hook = tokio::task::spawn_blocking(move || -> Result<bool> {
        if let Some(hook) = discovered {
            let txn = registry.database().begin_write()?;
            txn.open_table(HOOK_POLICY)?.insert("required", if hook { "true" } else { "false" })?;
            txn.commit()?;
            return Ok(hook);
        }
        let txn = registry.database().begin_read()?;
        let table = match txn.open_table(HOOK_POLICY) {
            Ok(table) => table,
            Err(crate::store::TableError::TableDoesNotExist(_)) => return Ok(false),
            Err(error) => return Err(error.into()),
        };
        let required = table.get("required")?.is_some_and(|value| value.value() == "true");
        Ok(required)
    })
    .await??;
    let mut profile = if hook {
        let instance = instance.context("authentication hook unavailable")?;
        let request = hyper::Request::builder()
            .method(hyper::Method::POST)
            .uri(instance.upstream.uri("/api/launcher/auth/login")?)
            .header(
                crate::brand::LAUNCHER_TOKEN_HEADER,
                state.identity.mint(&instance.id, crate::identity::Scope::AuthenticationHook),
            )
            .header(hyper::header::CONTENT_TYPE, "application/json")
            .body(Body::from(hook_payload(provider, identity).to_string()))?;
        tokio::time::timeout(std::time::Duration::from_secs(20), async {
            let response = state.client.request(request).await?;
            if !response.status().is_success() {
                bail!("application refused sign-in");
            }
            let bytes = http_body_util::Limited::new(response.into_body(), 65536)
                .collect()
                .await
                .map_err(|error| anyhow::anyhow!("invalid hook response: {error}"))?
                .to_bytes();
            Ok::<ApplicationIdentity, anyhow::Error>(serde_json::from_slice(&bytes)?)
        })
        .await
        .context("authentication hook timed out")??
    } else {
        ApplicationIdentity {
            user_id: identity.email.clone(),
            tenant_key: None,
            session_id: String::new(),
            email: identity.email.clone(),
            email_verified: identity.email_verified,
            full_name: identity.email.clone(),
            console_role: None,
            account_id: None,
            permissions: Default::default(),
        }
    };
    // Only the launcher can vouch for the address and permissions in the final assertion.
    profile.email_verified = identity.email_verified;
    profile.permissions = Default::default();
    if profile.user_id.is_empty()
        || profile.email != identity.email
        || (hook && profile.session_id.is_empty())
    {
        bail!("invalid application identity");
    }
    Ok(Some(profile))
}

/// The hook's body. The developer record (ADR 0167) rides along only on that sign-in, so every
/// other provider's payload is byte-for-byte what it was.
pub(crate) fn hook_payload(
    provider: &str,
    identity: &crate::console_oidc::ExternalIdentity,
) -> serde_json::Value {
    let mut payload = serde_json::json!({
        "version": 1, "provider": provider, "subject": identity.subject,
        "email": identity.email, "email_verified": identity.email_verified,
        "access_token": identity.access_token, "refresh_token": identity.refresh_token,
        "expires_in": identity.expires_in,
    });
    if let Some(previous) = &identity.previous_subject {
        payload["previous_subject"] = serde_json::json!(previous);
    }
    if let Some(record) = &identity.developer {
        payload["developer"] = serde_json::json!(record);
    }
    // Additive and optional (ADR 0237): an application that predates them ignores both, and a
    // provider that forwards nothing sends a payload byte-for-byte what it was.
    if let Some(issuer) = &identity.issuer {
        payload["issuer"] = serde_json::json!(issuer);
    }
    if !identity.forwarded_claims.is_empty() {
        payload["forwarded_claims"] = serde_json::Value::Object(identity.forwarded_claims.clone());
    }
    payload
}

pub async fn save(
    state: &AppState,
    session: &str,
    profile: Option<ApplicationIdentity>,
) -> Result<()> {
    let Some(profile) = profile else {
        return Ok(());
    };
    let registry = state.registry.clone();
    // Keyed like the session itself: by digest, never by the cookie's id.
    let key = admin_accounts::session_key(session);
    tokio::task::spawn_blocking(move || {
        let txn = registry.database().begin_write()?;
        txn.open_table(APPLICATIONS)?
            .insert(key.as_str(), serde_json::to_string(&profile)?.as_str())?;
        let account = profile.account_id.as_deref().unwrap_or(&profile.user_id);
        admin_accounts::link_session_in(&txn, &key, account)?;
        txn.commit()?;
        Ok::<(), anyhow::Error>(())
    })
    .await??;
    Ok(())
}

pub fn current(state: &AppState, headers: &HeaderMap) -> Result<Option<ApplicationIdentity>> {
    let admin_accounts::SessionOutcome::Resolved(session) =
        admin_accounts::resolve_cookie(&state.registry, headers)?
    else {
        return Ok(None);
    };
    if session.must_change_password
        || crate::revocation::denied(&state.registry)?.contains(&session.account.subject)
    {
        return Ok(None);
    }
    // resolve_cookie has already refused conflicts. Either cookie names the same shared session,
    // including console sessions issued before shared authentication became unconditional.
    let selected = match admin_accounts::cookie_value(headers, COOKIE) {
        admin_accounts::CookieLookup::Absent => {
            admin_accounts::cookie_value(headers, admin_accounts::SESSION_COOKIE)
        }
        selected => selected,
    };
    let admin_accounts::CookieLookup::One(id) = selected else {
        return Ok(None);
    };
    let txn = state.registry.database().begin_read()?;
    let table = match txn.open_table(APPLICATIONS) {
        Ok(table) => Some(table),
        Err(crate::store::TableError::TableDoesNotExist(_)) => None,
        Err(error) => return Err(error.into()),
    };
    let profile: Option<ApplicationIdentity> = match table {
        Some(table) => table
            .get(admin_accounts::session_key(&id).as_str())?
            .map(|row| serde_json::from_str(row.value()))
            .transpose()?,
        None => None,
    };
    let mut profile = profile.unwrap_or_else(|| ApplicationIdentity {
        user_id: session.account.subject.clone(),
        tenant_key: None,
        session_id: String::new(),
        email: session.account.subject.clone(),
        email_verified: session.account.subject.contains('@'),
        full_name: session.account.display_name.clone(),
        console_role: None,
        account_id: None,
        permissions: Default::default(),
    });
    if profile.session_id.is_empty() {
        profile.user_id = session.account.subject.clone();
    }
    profile.console_role = Some(session.account.role);
    profile.permissions = session.permissions;
    Ok(Some(profile))
}

/// `ragbits_session`, beside the console cookie and with the same `Max-Age` — the lifetime the session
/// was minted with — or cleared when `session` is empty.
pub fn cookie(response: &mut Response, session: &str, max_age_secs: i64, secure: bool) {
    let value = format!(
        "{COOKIE}={session}; HttpOnly; SameSite=Lax; Path=/; Max-Age={}{}",
        if session.is_empty() { 0 } else { max_age_secs },
        if secure { "; Secure" } else { "" }
    );
    response
        .headers_mut()
        .append(hyper::header::SET_COOKIE, value.parse().expect("opaque session cookie"));
}

pub async fn user(State(state): State<AppState>, headers: HeaderMap) -> Response {
    match admin_accounts::resolve_cookie(&state.registry, &headers) {
        Ok(admin_accounts::SessionOutcome::Disabled) => {
            return StatusCode::FORBIDDEN.into_response()
        }
        Ok(admin_accounts::SessionOutcome::Resolved(session))
            if session.must_change_password
                && crate::revocation::denied(&state.registry)
                    .is_ok_and(|denied| !denied.contains(&session.account.subject)) =>
        {
            let mut response = Json(serde_json::json!({
                "user_id": session.account.subject, "username": session.account.subject,
                "must_change_password": true,
            }))
            .into_response();
            response
                .headers_mut()
                .insert(hyper::header::CACHE_CONTROL, "no-store".parse().unwrap());
            return response;
        }
        _ => {}
    }
    let mut identity = current(&state, &headers);
    if let Ok(Some(profile)) = &mut identity {
        state.withhold(&mut profile.permissions).await;
    }
    let mut response = match identity {
        Ok(Some(profile)) => Json(serde_json::json!({"user_id": profile.user_id, "username": profile.email,
            "email": profile.email, "email_verified": profile.email_verified, "full_name": profile.full_name,
            "console_role": profile.console_role, "permissions": profile.permissions})).into_response(),
        Ok(None) => StatusCode::UNAUTHORIZED.into_response(),
        Err(_) => StatusCode::SERVICE_UNAVAILABLE.into_response(),
    };
    response.headers_mut().insert(hyper::header::CACHE_CONTROL, "no-store".parse().unwrap());
    response
}

#[derive(Default, Deserialize)]
pub struct AuthorizeQuery {
    /// Where the sign-in lands once it succeeds; kept only when it is a same-origin relative path
    /// (`console_oidc::safe_return_to`), dropped otherwise.
    #[serde(default)]
    return_to: Option<String>,
}

/// `GET /api/auth/authorize/{provider}` — the URL an application's sign-in button navigates to.
pub async fn authorize(
    State(state): State<AppState>,
    Path(provider): Path<String>,
    axum::extract::Query(query): axum::extract::Query<AuthorizeQuery>,
) -> Response {
    if state.console_providers.by_name(&provider).is_none() {
        return StatusCode::NOT_FOUND.into_response();
    }
    Json(serde_json::json!({"authorize_url": authorize_url(&provider, query.return_to.as_deref())}))
        .into_response()
}

fn authorize_url(provider: &str, return_to: Option<&str>) -> String {
    let base = format!("/api/auth/login/{provider}?application=true");
    match return_to.and_then(crate::console_oidc::safe_return_to) {
        Some(return_to) => {
            format!("{base}&return_to={}", crate::console_oidc::urlencode(return_to))
        }
        None => base,
    }
}

/// Every live application session's stored key and the project account it names, for the one-time
/// link backfill.
pub(crate) fn application_accounts_in(
    txn: &crate::store::WriteTransaction,
) -> Result<Vec<(String, String)>> {
    let table = txn.open_table(APPLICATIONS)?;
    let mut sessions = Vec::new();
    for row in table.iter()? {
        let (session, json) = row?;
        let profile: ApplicationIdentity = serde_json::from_str(json.value())?;
        let account = profile.account_id.unwrap_or(profile.user_id);
        sessions.push((session.value().to_owned(), account));
    }
    Ok(sessions)
}

/// Rewrite every row's key through `rekey`, inside the caller's transaction — the one-time move
/// from raw session ids to their digests (`admin_accounts::hash_session_keys`).
pub(crate) fn rekey_in(
    txn: &crate::store::WriteTransaction,
    rekey: impl Fn(&str) -> String,
) -> Result<()> {
    let mut table = txn.open_table(APPLICATIONS)?;
    let rows: Vec<(String, String)> = table
        .iter()?
        .map(|row| row.map(|(key, value)| (key.value().to_owned(), value.value().to_owned())))
        .collect::<Result<_, _>>()?;
    for (key, value) in &rows {
        table.remove(key.as_str())?;
        table.insert(rekey(key).as_str(), value.as_str())?;
    }
    Ok(())
}

/// Forget the application identity stored under `session_key` (see `admin_accounts::session_key`).
pub fn forget_in(txn: &crate::store::WriteTransaction, session_key: &str) -> Result<()> {
    txn.open_table(APPLICATIONS)?.remove(session_key)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::{
        http::{
            header::{COOKIE as COOKIE_HEADER, SET_COOKIE},
            Request,
        },
        routing::post,
        Router,
    };
    use tower::ServiceExt;

    async fn state() -> AppState {
        let state = crate::admin_auth::test_state();
        let config: crate::config::Config =
            toml::from_str("[project]\nname = 'test'\npath = '.'\n").unwrap();
        state.config.write().await.project = config.project;
        state.config.write().await.server.console_auth = Some(crate::config::ConsoleAuthConfig {
            allowed_domains: vec![],
            providers: vec![],
            session_ttl_hours: None,
        });
        state
    }

    fn headers(id: &str) -> HeaderMap {
        let mut headers = HeaderMap::new();
        headers.insert(COOKIE_HEADER, format!("{COOKIE}={id}").parse().unwrap());
        headers
    }

    #[tokio::test]
    async fn one_session_opens_app_and_console_and_logout_revokes_both() {
        let state = state().await;
        let token = admin_accounts::owner_setup_token(&state.registry).unwrap().unwrap();
        let router = Router::new()
            .route("/setup", post(crate::admin::setup_password))
            .with_state(state.clone());
        let response = router
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/setup")
                    .header("content-type", "application/json")
                    .header(COOKIE_HEADER, format!("{}={token}", admin_accounts::SETUP_COOKIE))
                    .body(Body::from(
                        r#"{"subject":"owner@example.com","password":"a long test password"}"#,
                    ))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::NO_CONTENT);
        let cookie = response
            .headers()
            .get_all(SET_COOKIE)
            .iter()
            .filter_map(|value| value.to_str().ok())
            .find(|value| value.starts_with(&format!("{COOKIE}=")))
            .unwrap();
        let id = cookie.split(';').next().unwrap().split_once('=').unwrap().1;
        let request_headers = headers(id);
        assert!(current(&state, &request_headers).unwrap().is_some());
        let mut console_only = HeaderMap::new();
        console_only.insert(
            COOKIE_HEADER,
            format!("{}={id}", admin_accounts::SESSION_COOKIE).parse().unwrap(),
        );
        assert!(current(&state, &console_only).unwrap().is_some());
        let admin_accounts::SessionOutcome::Resolved(session) =
            admin_accounts::resolve_cookie(&state.registry, &request_headers).unwrap()
        else {
            panic!("no console session")
        };
        assert!(session.permissions.allows(crate::admin_permissions::CONSOLE_USERS_MANAGE));
        let response = crate::admin::logout(State(state.clone()), request_headers.clone()).await;
        assert_eq!(response.status(), StatusCode::NO_CONTENT);
        assert!(current(&state, &request_headers).unwrap().is_none());
        assert!(matches!(
            admin_accounts::resolve_cookie(&state.registry, &request_headers).unwrap(),
            admin_accounts::SessionOutcome::Absent
        ));
        assert!(!admin_accounts::owner_setup_valid(&state.registry, &token).unwrap());
    }

    #[tokio::test]
    async fn ordinary_accounts_have_no_console_permissions_and_revocation_is_immediate() {
        let state = state().await;
        let account: admin_accounts::Account = serde_json::from_value(serde_json::json!({
            "subject": "member@example.com", "display_name": "Member", "role": "",
            "disabled": false, "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z"
        })).unwrap();
        admin_accounts::create_account(&state.registry, &account, None).unwrap();
        let session = admin_accounts::new_session(
            &state.registry,
            &account.subject,
            admin_accounts::SessionOrigin::Redirect,
            crate::config::DEFAULT_SESSION_TTL,
        )
        .unwrap();
        save(
            &state,
            &session,
            Some(ApplicationIdentity {
                user_id: "member".into(),
                tenant_key: None,
                session_id: "python-session".into(),
                email: account.subject.clone(),
                email_verified: true,
                full_name: "Member".into(),
                console_role: None,
                account_id: None,
                permissions: Default::default(),
            }),
        )
        .await
        .unwrap();
        let headers = headers(&session);
        assert!(current(&state, &headers).unwrap().is_some());
        let admin_accounts::SessionOutcome::Resolved(resolved) =
            admin_accounts::resolve_cookie(&state.registry, &headers).unwrap()
        else {
            panic!("no session")
        };
        assert!(!resolved.permissions.allows(crate::admin_permissions::CONSOLE_USERS_MANAGE));
        crate::revocation::revoke(&state.registry, &account.subject).unwrap();
        assert!(current(&state, &headers).unwrap().is_none());
    }

    #[tokio::test]
    async fn conflicting_application_and_console_cookies_are_refused() {
        let state = state().await;
        let mut headers = headers("first");
        headers.append(
            COOKIE_HEADER,
            format!("{}=second", admin_accounts::SESSION_COOKIE).parse().unwrap(),
        );
        assert!(matches!(
            admin_accounts::resolve_cookie(&state.registry, &headers).unwrap(),
            admin_accounts::SessionOutcome::Forced
        ));
    }

    #[tokio::test]
    async fn hook_failure_cannot_create_the_owner() {
        let state = state().await;
        state.config.write().await.server.console_auth.as_mut().unwrap().allowed_domains =
            vec!["blocked.example".into()];
        let token = admin_accounts::owner_setup_token(&state.registry).unwrap().unwrap();
        let router = Router::new()
            .route("/setup", post(crate::admin::setup_password))
            .with_state(state.clone());
        let response = router
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/setup")
                    .header("content-type", "application/json")
                    .header(COOKIE_HEADER, format!("{}={token}", admin_accounts::SETUP_COOKIE))
                    .body(Body::from(
                        r#"{"subject":"owner@example.com","password":"a long test password"}"#,
                    ))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::FORBIDDEN);
        assert!(!admin_accounts::accounts_exist(&state.registry).unwrap());
        assert!(admin_accounts::owner_setup_valid(&state.registry, &token).unwrap());
    }
}

#[cfg(test)]
mod automatic_hook_tests {
    use super::*;
    use axum::{
        routing::{get, post},
        Router,
    };

    #[tokio::test]
    async fn a_discovered_hook_sets_the_first_console_role_and_cannot_be_bypassed_when_stopped() {
        let app = Router::new().route("/health", get(|| async { "ok" })).route(
            "/api/console/feature-config", get(|| async { Json(serde_json::json!({
                "features": {"auth": {"login_hook": true}}
            })) }),
        ).route("/api/launcher/auth/login", post(|Json(body): Json<serde_json::Value>| async move {
            Json(serde_json::json!({"user_id": "application-owner", "session_id": "application-session",
                "email": body["email"], "full_name": "Application Owner", "console_role": "admin"}))
        }));
        let listener = tokio::net::TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let task = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let state = crate::admin_auth::test_state();
        let record: crate::config::ProjectRecord = serde_json::from_value(serde_json::json!({
            "port": port, "path": ".", "framework": "pydantic_ai", "autostart": false
        }))
        .unwrap();
        if let crate::provider::Provider::Local(local) = state.provider.as_ref() {
            for instance in crate::routing::instances("travel", &record) {
                local.attach_test_process(&instance.id).await;
            }
        }
        state.config.write().await.set_project("travel", record.clone());
        let identity = crate::console_oidc::ExternalIdentity {
            subject: "issuer-subject".into(),
            email: "owner@example.com".into(),
            email_verified: true,
            access_token: None,
            refresh_token: None,
            expires_in: None,
            developer: None,
            issuer: None,
            forwarded_claims: Default::default(),
            previous_subject: None,
        };
        let session =
            crate::admin::establish_session(&state, "company", &identity, &HeaderMap::new())
                .await
                .unwrap();
        let mut headers = HeaderMap::new();
        headers.insert(hyper::header::COOKIE, format!("{COOKIE}={session}").parse().unwrap());
        let profile = current(&state, &headers).unwrap().unwrap();
        assert_eq!(profile.console_role.as_deref(), Some("admin"));
        assert_eq!(profile.user_id, "application-owner");
        assert!(profile.permissions.allows("admin:future_extension:read"));
        state.provider.stop("travel", &record).await.unwrap();
        task.abort();
        assert!(prepare(&state, "company", &identity).await.is_err());
    }

    /// A hook that answers a role on every sign-in, as an application driven by its own groups does.
    async fn hook_answering(role: &'static str) -> (AppState, tokio::task::JoinHandle<()>) {
        let app = Router::new()
            .route("/health", get(|| async { "ok" }))
            .route(
                "/api/console/feature-config",
                get(|| async {
                    Json(serde_json::json!({"features": {"auth": {"login_hook": true}}}))
                }),
            )
            .route(
                "/api/launcher/auth/login",
                post(move |Json(body): Json<serde_json::Value>| async move {
                    Json(serde_json::json!({"user_id": "acct_1", "account_id": "google_1",
                        "session_id": "application-session", "email": body["email"],
                        "full_name": "Ada", "console_role": role}))
                }),
            );
        let listener = tokio::net::TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let task = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let state = crate::admin_auth::test_state();
        let record: crate::config::ProjectRecord = serde_json::from_value(serde_json::json!({
            "port": port, "path": ".", "framework": "pydantic_ai", "autostart": false
        }))
        .unwrap();
        if let crate::provider::Provider::Local(local) = state.provider.as_ref() {
            for instance in crate::routing::instances("travel", &record) {
                local.attach_test_process(&instance.id).await;
            }
        }
        state.config.write().await.set_project("travel", record);
        (state, task)
    }

    #[test]
    fn the_hook_payload_carries_the_issuer_and_only_forwarded_claims_when_there_are_some() {
        let plain = hook_payload("google", &ada());
        assert!(plain.get("issuer").is_none() && plain.get("forwarded_claims").is_none());

        assert!(plain.get("previous_subject").is_none());
        let mut identity = ada();
        identity.previous_subject = Some("old-subject".into());
        identity.issuer = Some("https://issuer.example/v2.0".into());
        identity.forwarded_claims.insert("tid".into(), serde_json::json!("tenant-1"));
        identity.forwarded_claims.insert("roles".into(), serde_json::json!(["Reader"]));
        let payload = hook_payload("microsoft", &identity);
        assert_eq!(payload["issuer"], "https://issuer.example/v2.0");
        assert_eq!(
            payload["forwarded_claims"],
            serde_json::json!({"tid": "tenant-1", "roles": ["Reader"]})
        );
        assert_eq!(payload["subject"], identity.subject.as_str());
        assert_eq!(payload["previous_subject"], "old-subject");
    }

    fn ada() -> crate::console_oidc::ExternalIdentity {
        crate::console_oidc::ExternalIdentity {
            subject: "issuer-subject".into(),
            email: "ada@example.com".into(),
            email_verified: true,
            access_token: None,
            refresh_token: None,
            expires_in: None,
            developer: None,
            issuer: None,
            forwarded_claims: Default::default(),
            previous_subject: None,
        }
    }

    fn account(subject: &str, role: &str) -> admin_accounts::Account {
        admin_accounts::Account {
            subject: subject.into(),
            display_name: subject.into(),
            role: role.into(),
            role_source: None,
            identities: Vec::new(),
            claimed_at: None,
            overrides: Vec::new(),
            disabled: false,
            created_at: admin_accounts::now_rfc3339(),
            updated_at: admin_accounts::now_rfc3339(),
        }
    }

    async fn sign_in(state: &AppState) -> String {
        crate::admin::establish_session(state, "company", &ada(), &HeaderMap::new()).await.unwrap()
    }

    /// ADR 0222: the hook provisions once. The console's edit survives every later sign-in.
    #[tokio::test]
    async fn an_operators_edit_survives_the_hook_at_the_next_sign_in() {
        let (state, task) = hook_answering("admin").await;
        admin_accounts::create_account(
            &state.registry,
            &account("owner@example.com", "admin"),
            None,
        )
        .unwrap();

        sign_in(&state).await;
        let seeded =
            admin_accounts::get_account(&state.registry, "ada@example.com").unwrap().unwrap();
        assert_eq!(seeded.role, "admin");
        assert_eq!(seeded.role_source, Some(admin_accounts::RoleSource::Application));

        let demote =
            admin_accounts::AccountUpdate { role: Some("viewer".into()), ..Default::default() };
        admin_accounts::update_account(&state.registry, "ada@example.com", demote).unwrap();

        sign_in(&state).await;
        let kept =
            admin_accounts::get_account(&state.registry, "ada@example.com").unwrap().unwrap();
        assert_eq!(kept.role, "viewer", "the hook said admin and the operator said viewer");
        assert_eq!(kept.role_source, Some(admin_accounts::RoleSource::Operator));
        task.abort();
    }

    /// ADR 0222: an upgraded account is decided. Its role stands and no hook promotes or demotes it.
    #[tokio::test]
    async fn the_migration_keeps_every_role_and_closes_it_to_the_hook() {
        let (state, task) = hook_answering("admin").await;
        for (subject, role) in
            [("owner@example.com", "admin"), ("ada@example.com", ""), ("val@example.com", "viewer")]
        {
            admin_accounts::create_account(&state.registry, &account(subject, role), None).unwrap();
        }
        assert_eq!(admin_accounts::migrate_to_one_account(&state.registry).unwrap(), 3);

        sign_in(&state).await;
        let ada = admin_accounts::get_account(&state.registry, "ada@example.com").unwrap().unwrap();
        assert_eq!(ada.role, "", "signed in is not privileged: no silent promotion");
        assert_eq!(ada.role_source, Some(admin_accounts::RoleSource::Migrated));
        let val = admin_accounts::get_account(&state.registry, "val@example.com").unwrap().unwrap();
        assert_eq!(val.role, "viewer");

        // Once: an account made afterwards stays undecided, and is not stamped as an old one.
        admin_accounts::create_account(&state.registry, &account("new@example.com", ""), None)
            .unwrap();
        assert_eq!(admin_accounts::migrate_to_one_account(&state.registry).unwrap(), 0);
        let fresh =
            admin_accounts::get_account(&state.registry, "new@example.com").unwrap().unwrap();
        assert_eq!(fresh.role_source, None);
        task.abort();
    }

    /// The upgrade links what live sessions already prove, so a person is one row before they next
    /// sign in, and leaves a stale session's id out of it.
    #[tokio::test]
    async fn the_migration_links_the_accounts_live_sessions_prove() {
        let (state, task) = hook_answering("").await;
        admin_accounts::create_account(
            &state.registry,
            &account("ada@example.com", "viewer"),
            None,
        )
        .unwrap();
        let session = admin_accounts::new_session(
            &state.registry,
            "ada@example.com",
            admin_accounts::SessionOrigin::Redirect,
            crate::config::DEFAULT_SESSION_TTL,
        )
        .unwrap();
        let txn = state.registry.database().begin_write().unwrap();
        {
            let profile = ApplicationIdentity {
                user_id: "acct_old".into(),
                tenant_key: None,
                session_id: "application-session".into(),
                email: "ada@example.com".into(),
                email_verified: true,
                full_name: "Ada".into(),
                console_role: None,
                account_id: None,
                permissions: Default::default(),
            };
            txn.open_table(APPLICATIONS)
                .unwrap()
                .insert(
                    admin_accounts::session_key(&session).as_str(),
                    serde_json::to_string(&profile).unwrap().as_str(),
                )
                .unwrap();
            txn.open_table(APPLICATIONS)
                .unwrap()
                .insert("gone", serde_json::to_string(&profile).unwrap().as_str())
                .unwrap();
        }
        txn.commit().unwrap();
        admin_accounts::migrate_to_one_account(&state.registry).unwrap();
        let links = admin_accounts::project_links(&state.registry).unwrap();
        assert_eq!(links.get("acct_old").map(String::as_str), Some("ada@example.com"));
        assert_eq!(links.len(), 1);
        task.abort();
    }

    /// ADR 0222: the sign-in records which project account this launcher account is, by the id the
    /// application's principals carry, and removing the account forgets the link with it.
    #[tokio::test]
    async fn a_sign_in_links_the_project_account_and_a_delete_forgets_it() {
        let (state, task) = hook_answering("").await;
        admin_accounts::create_account(
            &state.registry,
            &account("owner@example.com", "admin"),
            None,
        )
        .unwrap();
        sign_in(&state).await;
        let links = admin_accounts::project_links(&state.registry).unwrap();
        assert_eq!(links.get("google_1").map(String::as_str), Some("ada@example.com"));
        assert!(!links.contains_key("acct_1"), "the application's own key, not the auth store's");

        admin_accounts::delete_account(&state.registry, "ada@example.com").unwrap();
        assert!(admin_accounts::project_links(&state.registry).unwrap().is_empty());
        task.abort();
    }

    #[test]
    fn retired_shared_auth_settings_are_refused_instead_of_ignored() {
        assert!(toml::from_str::<crate::config::Config>(
            "[server.console_auth.shared]\nroles_from_hook = true\npython_hook = true\n"
        )
        .is_err());
        assert!(toml::from_str::<crate::config::Config>(
            "[server.console_auth]\nallowed_domains = ['example.com']\n"
        )
        .is_ok());
    }
}

#[cfg(test)]
mod password_surface_tests {
    use super::*;
    use axum::{extract::ConnectInfo, http::Request};
    use tower::ServiceExt;

    #[test]
    fn the_authorize_url_carries_only_a_safe_return_to() {
        assert_eq!(authorize_url("google", None), "/api/auth/login/google?application=true");
        assert_eq!(
            authorize_url("google", Some("/oauth/authorize?request=abc")),
            "/api/auth/login/google?application=true&return_to=%2Foauth%2Fauthorize%3Frequest%3Dabc"
        );
        for unsafe_ in ["https://evil.example/", "//evil.example", "/\\evil", "/a b"] {
            assert_eq!(
                authorize_url("google", Some(unsafe_)),
                "/api/auth/login/google?application=true",
                "{unsafe_}"
            );
        }
    }

    #[tokio::test]
    async fn the_application_password_surface_completes_a_forced_change() {
        let state = crate::admin_auth::test_state();
        let account: admin_accounts::Account = serde_json::from_value(serde_json::json!({
            "subject": "password-owner@example.com", "display_name": "Owner", "role": "admin",
            "disabled": false, "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z"
        })).unwrap();
        let hash = admin_accounts::hash_password_blocking("temporary test password").unwrap();
        admin_accounts::create_account(&state.registry, &account, Some((&hash, true))).unwrap();
        let session = admin_accounts::new_session(
            &state.registry,
            &account.subject,
            admin_accounts::SessionOrigin::Password,
            crate::config::DEFAULT_SESSION_TTL,
        )
        .unwrap();
        let mut headers = HeaderMap::new();
        headers.insert(hyper::header::COOKIE, format!("{COOKIE}={session}").parse().unwrap());
        assert!(current(&state, &headers).unwrap().is_none());
        let response = user(State(state.clone()), headers.clone()).await;
        assert_eq!(response.status(), StatusCode::OK);
        let body = axum::body::to_bytes(response.into_body(), usize::MAX).await.unwrap();
        assert_eq!(
            serde_json::from_slice::<serde_json::Value>(&body).unwrap()["must_change_password"],
            true
        );
        let mut request = Request::builder().method("POST").uri("/api/auth/password")
            .header(hyper::header::COOKIE, format!("{COOKIE}={session}"))
            .header(hyper::header::CONTENT_TYPE, "application/json")
            .body(Body::from(r#"{"current_password":"temporary test password","new_password":"permanent test password"}"#)).unwrap();
        request
            .extensions_mut()
            .insert(ConnectInfo("127.0.0.1:1234".parse::<std::net::SocketAddr>().unwrap()));
        let response = crate::server::admin_routes(&state)
            .with_state(state.clone())
            .oneshot(request)
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::NO_CONTENT);
        let cookie = response
            .headers()
            .get_all(hyper::header::SET_COOKIE)
            .iter()
            .filter_map(|value| value.to_str().ok())
            .find(|value| value.starts_with(&format!("{COOKIE}=")))
            .unwrap();
        let session = cookie.split(';').next().unwrap().split_once('=').unwrap().1;
        headers.insert(hyper::header::COOKIE, format!("{COOKIE}={session}").parse().unwrap());
        let profile = current(&state, &headers).unwrap().unwrap();
        assert_eq!(profile.user_id, account.subject);
        assert!(profile.permissions.allows("admin:analytics:read"));
    }
}
