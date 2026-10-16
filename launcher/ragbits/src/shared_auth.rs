//! Shared browser authentication. The launcher retains session authority; Python hooks only
//! admit application identities and store integration credentials.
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
use redb::TableDefinition;
use serde::{Deserialize, Serialize};

pub const COOKIE: &str = "ragbits_session";
pub const ASSERTION: &str = "x-ragbits-user-token";
const APPLICATIONS: TableDefinition<&str, &str> = TableDefinition::new("auth/application_sessions");

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct Config {
    /// Invoke the project's signed /api/launcher/auth/login hook before accepting sign-in.
    #[serde(default)]
    pub python_hook: bool,
    #[serde(default)]
    pub allowed_domains: Vec<String>,
    /// Console roles come from the application's login hook (ADR 0151): the `console_role` it
    /// returns is applied to the account at every shared sign-in, and the first account is created
    /// from it too. No owner setup link is offered — administrators are expected to arrive through
    /// the hook. Requires `python_hook`.
    #[serde(default)]
    pub roles_from_hook: bool,
}

#[derive(Clone, Serialize, Deserialize)]
pub struct ApplicationIdentity {
    pub user_id: String,
    pub session_id: String,
    pub email: String,
    pub full_name: String,
    /// The console role the application asserts for this sign-in (ADR 0151), read only under
    /// `roles_from_hook`. Absent, the application has no opinion and the account's role stands;
    /// empty, the person holds no console role.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub console_role: Option<String>,
}

pub async fn enabled(state: &AppState) -> bool {
    state.config.read().await.server.console_auth.as_ref().is_some_and(|auth| auth.shared.is_some())
}

/// The hook is fixed to the owned project's host, not a browser-selected URL. OAuth tokens
/// appear only in this private request and are never written into launcher session records.
pub async fn prepare(
    state: &AppState,
    provider: &str,
    identity: &crate::console_oidc::ExternalIdentity,
) -> Result<Option<ApplicationIdentity>> {
    let config = state.config.read().await;
    let Some(shared) = config.server.console_auth.as_ref().and_then(|auth| auth.shared.clone())
    else {
        return Ok(None);
    };
    let (project, record) = config.projects.iter().next().context("no project")?;
    let (project, record) = (project.clone(), record.clone());
    drop(config);
    if provider != "password" && !identity.email_verified {
        bail!("verified email required");
    }
    let domain = identity.email.rsplit_once('@').map(|(_, domain)| domain).unwrap_or("");
    if !shared.allowed_domains.is_empty()
        && !shared.allowed_domains.iter().any(|allowed| allowed.eq_ignore_ascii_case(domain))
    {
        bail!("email domain is not admitted");
    }
    let profile = if shared.python_hook {
        let instance = state
            .provider
            .healthy_upstream(&project, &record)
            .await
            .context("authentication hook unavailable")?;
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
            session_id: String::new(),
            email: identity.email.clone(),
            full_name: identity.email.clone(),
            console_role: None,
        }
    };
    if profile.user_id.is_empty()
        || profile.email != identity.email
        || (shared.python_hook && profile.session_id.is_empty())
    {
        bail!("invalid application identity");
    }
    Ok(Some(profile))
}

/// The hook's body. The developer record (ADR 0167) rides along only on that sign-in, so every
/// other provider's payload is byte-for-byte what it was.
fn hook_payload(
    provider: &str,
    identity: &crate::console_oidc::ExternalIdentity,
) -> serde_json::Value {
    let mut payload = serde_json::json!({
        "version": 1, "provider": provider, "subject": identity.subject,
        "email": identity.email, "email_verified": identity.email_verified,
        "access_token": identity.access_token, "refresh_token": identity.refresh_token,
        "expires_in": identity.expires_in,
    });
    if let Some(record) = &identity.developer {
        payload["developer"] = serde_json::json!(record);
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
    let session = session.to_owned();
    tokio::task::spawn_blocking(move || {
        let txn = registry.database().begin_write()?;
        txn.open_table(APPLICATIONS)?
            .insert(session.as_str(), serde_json::to_string(&profile)?.as_str())?;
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
    let admin_accounts::CookieLookup::One(id) = admin_accounts::cookie_value(headers, COOKIE)
    else {
        return Ok(None);
    };
    let txn = state.registry.database().begin_read()?;
    let table = match txn.open_table(APPLICATIONS) {
        Ok(table) => table,
        Err(redb::TableError::TableDoesNotExist(_)) => return Ok(None),
        Err(error) => return Err(error.into()),
    };
    let profile =
        table.get(id.as_str())?.map(|row| serde_json::from_str(row.value())).transpose()?;
    Ok(profile)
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
    let mut response = match current(&state, &headers) {
        Ok(Some(profile)) => Json(serde_json::json!({"user_id": profile.user_id, "username": profile.email, "email": profile.email, "full_name": profile.full_name})).into_response(),
        Ok(None) => StatusCode::UNAUTHORIZED.into_response(),
        Err(_) => StatusCode::SERVICE_UNAVAILABLE.into_response(),
    };
    response.headers_mut().insert(hyper::header::CACHE_CONTROL, "no-store".parse().unwrap());
    response
}

pub async fn authorize(State(state): State<AppState>, Path(provider): Path<String>) -> Response {
    if state.console_providers.by_name(&provider).is_none() {
        return StatusCode::NOT_FOUND.into_response();
    }
    Json(serde_json::json!({"authorize_url": format!("/api/auth/login/{provider}?application=true")})).into_response()
}

pub fn forget_in(txn: &redb::WriteTransaction, session: &str) -> Result<()> {
    txn.open_table(APPLICATIONS)?.remove(session)?;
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
        state.config.write().await.projects = config.projects;
        state.config.write().await.server.console_auth = Some(crate::config::ConsoleAuthConfig {
            shared: Some(Config::default()),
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
        let admin_accounts::SessionOutcome::Resolved(session) =
            admin_accounts::resolve_cookie(&state.registry, &request_headers).unwrap()
        else {
            panic!("no console session")
        };
        assert!(session.permissions.allows(crate::admin_permissions::CONSOLE_USERS_MANAGE, None));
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
                session_id: "python-session".into(),
                email: account.subject.clone(),
                full_name: "Member".into(),
                console_role: None,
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
        assert!(!resolved.permissions.allows(crate::admin_permissions::CONSOLE_USERS_MANAGE, None));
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
        state
            .config
            .write()
            .await
            .server
            .console_auth
            .as_mut()
            .unwrap()
            .shared
            .as_mut()
            .unwrap()
            .python_hook = true;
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
