//! Explicit account links. A browser proves both its current session and the new OIDC identity.
use crate::{
    admin, admin_accounts, admin_auth::AdminPrincipal, identity::Scope, server::AppState,
    shared_auth,
};
use anyhow::{bail, Result};
use axum::{
    extract::{ConnectInfo, Extension, Path, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    Json,
};
use serde::Deserialize;

#[derive(Debug)]
pub struct PartialLink;
impl std::fmt::Display for PartialLink {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "the application linked the identity but the console link could not finish")
    }
}
impl std::error::Error for PartialLink {}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct IdentityRef {
    pub provider: String,
    pub subject: String,
}

fn session_id(headers: &HeaderMap) -> Option<String> {
    match admin_accounts::cookie_value(headers, shared_auth::COOKIE) {
        admin_accounts::CookieLookup::One(id) => Some(id),
        admin_accounts::CookieLookup::Absent => {
            match admin_accounts::cookie_value(headers, admin_accounts::SESSION_COOKIE) {
                admin_accounts::CookieLookup::One(id) => Some(id),
                _ => None,
            }
        }
        _ => None,
    }
}

fn current(
    state: &AppState,
    headers: &HeaderMap,
) -> Result<(String, String, shared_auth::ApplicationIdentity)> {
    let profile =
        shared_auth::current(state, headers)?.ok_or_else(|| anyhow::anyhow!("sign in required"))?;
    let admin_accounts::SessionOutcome::Resolved(session) =
        admin_accounts::resolve_cookie(&state.registry, headers)?
    else {
        bail!("sign in required")
    };
    Ok((
        session_id(headers).ok_or_else(|| anyhow::anyhow!("sign in required"))?,
        session.account.subject,
        profile,
    ))
}

pub async fn mine(State(state): State<AppState>, headers: HeaderMap) -> Response {
    let Ok((_, account, _)) = current(&state, &headers) else {
        return StatusCode::UNAUTHORIZED.into_response();
    };
    match admin_accounts::account_identities(&state.registry, &account) {
        Ok(identities) => {
            let providers: Vec<_> = state
                .console_providers
                .describe()
                .into_iter()
                // Every redirect provider links: an issuer, or GitHub (ADR 0276). The developer
                // sign-in describes a person rather than verifying one, so it never does.
                .filter(|p| p["kind"] != "developer" && p["configured"] == true)
                .collect();
            let mut response =
                Json(serde_json::json!({"identities": identities, "providers": providers}))
                    .into_response();
            response.headers_mut().insert("cache-control", "no-store".parse().unwrap());
            response
        }
        Err(_) => StatusCode::SERVICE_UNAVAILABLE.into_response(),
    }
}

pub async fn start(
    State(state): State<AppState>,
    ConnectInfo(peer): ConnectInfo<std::net::SocketAddr>,
    Path(name): Path<String>,
    headers: HeaderMap,
) -> Response {
    let Ok((session, _, _)) = current(&state, &headers) else {
        return StatusCode::UNAUTHORIZED.into_response();
    };
    let Some(provider) = state.console_providers.by_name(&name).filter(|p| !p.is_developer())
    else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let public = state.config.read().await.server.public_url.clone();
    let address =
        crate::admin_auth::throttled_address(&headers, peer.ip(), state.admin_auth.as_ref());
    match provider
        .start(
            crate::console_oidc::issuer_client(),
            &state.console_providers.pending,
            public.as_deref(),
            state.server_port,
            address,
        )
        .await
    {
        Ok(authorization) => {
            state.console_providers.pending.for_link(&authorization.state, session);
            let mut response =
                Json(serde_json::json!({"authorize_url": authorization.url})).into_response();
            let secure = if admin::cookies_secure(&state).await { "; Secure" } else { "" };
            let cookie = format!(
                "{}={}; HttpOnly; SameSite=Lax; Path=/api/auth/callback; Max-Age=600{secure}",
                admin_accounts::OIDC_STATE_COOKIE,
                authorization.state
            );
            response.headers_mut().append("set-cookie", cookie.parse().unwrap());
            response.headers_mut().insert("cache-control", "no-store".parse().unwrap());
            response
        }
        Err(crate::console_oidc::StartError::Full(_)) => {
            StatusCode::TOO_MANY_REQUESTS.into_response()
        }
        Err(_) => StatusCode::SERVICE_UNAVAILABLE.into_response(),
    }
}

pub async fn complete(
    state: &AppState,
    headers: &HeaderMap,
    expected: &str,
    provider: &str,
    identity: &crate::console_oidc::ExternalIdentity,
) -> Result<()> {
    let (session, account, profile) = current(state, headers)?;
    anyhow::ensure!(
        session == expected && identity.email_verified,
        "link session changed or identity unverified"
    );
    // Check the console plane before the project can write. Never move another person's identity.
    if admin_accounts::identity_owner(&state.registry, provider, &identity.subject)?
        .is_some_and(|owner| owner != account)
    {
        bail!("identity belongs to another account");
    }
    if !profile.session_id.is_empty() {
        let project = state
            .config
            .read()
            .await
            .project_name()
            .map(str::to_owned)
            .ok_or_else(|| anyhow::anyhow!("project unavailable"))?;
        let mut payload = shared_auth::hook_payload(provider, identity);
        payload["session_id"] = serde_json::json!(profile.session_id);
        let response = admin::relay_raw(
            state,
            admin::RelayTarget { project: &project, instance: None },
            axum::http::Method::POST,
            "/api/launcher/auth/link",
            Some(payload),
            Scope::AuthenticationHook,
            std::time::Duration::from_secs(20),
        )
        .await
        .map_err(|_| anyhow::anyhow!("application unavailable"))?;
        anyhow::ensure!(response.status.is_success(), "application refused the link");
    }
    let (now, _, _) = current(state, headers).map_err(|error| {
        if profile.session_id.is_empty() {
            error
        } else {
            anyhow::anyhow!(PartialLink)
        }
    })?;
    anyhow::ensure!(now == expected, "link session ended");
    admin_accounts::link_identity(
        &state.registry,
        &account,
        provider,
        &identity.subject,
        &account,
        Some(&session),
    )
    .map_err(
        |error| {
            if profile.session_id.is_empty() {
                error
            } else {
                anyhow::anyhow!(PartialLink)
            }
        },
    )
}

pub async fn list(State(state): State<AppState>, Path(account): Path<String>) -> Response {
    match admin_accounts::account_identities(&state.registry, &account) {
        Ok(identities) => Json(serde_json::json!({"identities": identities})).into_response(),
        Err(_) => StatusCode::SERVICE_UNAVAILABLE.into_response(),
    }
}

pub async fn link(
    State(state): State<AppState>,
    Path(account): Path<String>,
    Extension(actor): Extension<AdminPrincipal>,
    Json(identity): Json<IdentityRef>,
) -> Response {
    if state.console_providers.by_name(&identity.provider).is_none_or(|p| p.is_developer()) {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    match admin_accounts::link_identity(
        &state.registry,
        &account,
        &identity.provider,
        &identity.subject,
        &actor.subject,
        None,
    ) {
        Ok(()) => StatusCode::NO_CONTENT.into_response(),
        Err(error) => (StatusCode::CONFLICT, error.to_string()).into_response(),
    }
}

pub async fn unlink(
    State(state): State<AppState>,
    Path(account): Path<String>,
    Json(identity): Json<IdentityRef>,
) -> Response {
    match admin_accounts::unlink_identity(
        &state.registry,
        &account,
        &identity.provider,
        &identity.subject,
    ) {
        Ok(()) => StatusCode::NO_CONTENT.into_response(),
        Err(error) => (StatusCode::CONFLICT, error.to_string()).into_response(),
    }
}

pub async fn project_list(
    State(state): State<AppState>,
    Path((project, user)): Path<(String, String)>,
) -> Response {
    if !admin::is_relayable_user_id(&user) {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    relay(
        &state,
        &project,
        axum::http::Method::GET,
        &format!("/api/auth/admin/users/{user}/identities"),
        None,
    )
    .await
}

pub async fn project_write(
    State(state): State<AppState>,
    Path((project, user, operation)): Path<(String, String, String)>,
    Extension(actor): Extension<AdminPrincipal>,
    Json(mut body): Json<serde_json::Value>,
) -> Response {
    if !admin::is_relayable_user_id(&user) || !body.is_object() {
        return StatusCode::UNPROCESSABLE_ENTITY.into_response();
    }
    let suffix = match operation.as_str() {
        "link" => {
            body["linked_by"] = serde_json::json!(actor.subject);
            "identities"
        }
        "unlink" => "identities/unlink",
        "grant" => {
            body["created_by"] = serde_json::json!(actor.subject);
            "link-grants"
        }
        "withdraw" => "link-grants/withdraw",
        _ => return StatusCode::NOT_FOUND.into_response(),
    };
    relay(
        &state,
        &project,
        axum::http::Method::POST,
        &format!("/api/auth/admin/users/{user}/{suffix}"),
        Some(body),
    )
    .await
}

async fn relay(
    state: &AppState,
    project: &str,
    method: axum::http::Method,
    path: &str,
    body: Option<serde_json::Value>,
) -> Response {
    match admin::relay_raw(
        state,
        admin::RelayTarget { project, instance: None },
        method,
        path,
        body,
        Scope::Admin,
        admin::DIRECTORY_TIMEOUT,
    )
    .await
    {
        Ok(result) => {
            (result.status, [("content-type", "application/json")], result.bytes).into_response()
        }
        Err(response) => *response,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::console_oidc::ExternalIdentity;

    fn account(state: &AppState, name: &str) -> String {
        let record: admin_accounts::Account = serde_json::from_value(serde_json::json!({
            "subject": name, "display_name": name, "role": "", "disabled": false,
            "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z"
        }))
        .unwrap();
        admin_accounts::create_account(&state.registry, &record, None).unwrap();
        admin_accounts::new_session(
            &state.registry,
            name,
            admin_accounts::SessionOrigin::Redirect,
            crate::config::DEFAULT_SESSION_TTL,
        )
        .unwrap()
    }
    fn headers(session: &str) -> HeaderMap {
        let mut headers = HeaderMap::new();
        headers.insert("cookie", format!("{}={session}", shared_auth::COOKIE).parse().unwrap());
        headers
    }
    fn identity() -> ExternalIdentity {
        ExternalIdentity {
            subject: "new-subject".into(),
            email: "new@example.com".into(),
            email_verified: true,
            access_token: None,
            refresh_token: None,
            expires_in: None,
            developer: None,
            issuer: Some("https://issuer.example".into()),
            forwarded_claims: Default::default(),
            previous_subject: None,
        }
    }

    #[tokio::test]
    async fn a_link_binds_to_the_initiating_session_and_never_moves_an_identity() {
        let state = crate::admin_auth::test_state();
        let ada = account(&state, "ada@example.com");
        let bob = account(&state, "bob@example.com");
        assert!(complete(&state, &headers(&bob), &ada, "google", &identity()).await.is_err());
        assert!(admin_accounts::account_identities(&state.registry, "bob@example.com")
            .unwrap()
            .is_empty());
        complete(&state, &headers(&ada), &ada, "google", &identity()).await.unwrap();
        assert!(complete(&state, &headers(&bob), &bob, "google", &identity()).await.is_err());
        assert_eq!(
            admin_accounts::account_identities(&state.registry, "ada@example.com").unwrap().len(),
            1
        );
        assert!(
            matches!(admin_accounts::account_for_claim(&state.registry, "google", "new-subject", "renamed@example.com", true), Ok(Ok(ref found)) if found.subject == "ada@example.com")
        );
    }

    #[tokio::test]
    async fn revoked_or_unverified_consent_cannot_write_a_link() {
        let state = crate::admin_auth::test_state();
        let session = account(&state, "ada@example.com");
        let mut unverified = identity();
        unverified.email_verified = false;
        assert!(complete(&state, &headers(&session), &session, "google", &unverified)
            .await
            .is_err());
        admin_accounts::delete_session(&state.registry, &session).unwrap();
        assert!(complete(&state, &headers(&session), &session, "google", &identity())
            .await
            .is_err());
        assert!(admin_accounts::account_identities(&state.registry, "ada@example.com")
            .unwrap()
            .is_empty());
    }

    #[test]
    fn unlinking_keeps_a_way_in_and_revokes_existing_sessions() {
        let state = crate::admin_auth::test_state();
        let session = account(&state, "ada@example.com");
        admin_accounts::link_identity(
            &state.registry,
            "ada@example.com",
            "google",
            "one",
            "operator",
            None,
        )
        .unwrap();
        assert!(admin_accounts::unlink_identity(
            &state.registry,
            "ada@example.com",
            "google",
            "one"
        )
        .is_err());
        admin_accounts::link_identity(
            &state.registry,
            "ada@example.com",
            "entra",
            "two",
            "operator",
            None,
        )
        .unwrap();
        admin_accounts::unlink_identity(&state.registry, "ada@example.com", "google", "one")
            .unwrap();
        assert!(matches!(
            admin_accounts::resolve_cookie(&state.registry, &headers(&session)),
            Ok(admin_accounts::SessionOutcome::Absent)
        ));
        assert_eq!(
            admin_accounts::account_identities(&state.registry, "ada@example.com").unwrap()[0]
                ["subject"],
            "two"
        );
    }
    #[tokio::test]
    async fn the_application_hook_gets_the_bound_session_and_its_refusal_cannot_link_the_console() {
        use axum::{
            routing::{get, post},
            Router,
        };
        for outcome in ["accepted", "refused", "session_ended"] {
            let state = crate::admin_auth::test_state();
            let session = account(&state, "ada@example.com");
            shared_auth::save(
                &state,
                &session,
                Some(shared_auth::ApplicationIdentity {
                    user_id: "auth-ada".into(),
                    account_id: Some("application-ada".into()),
                    tenant_key: None,
                    session_id: "bound-application-session".into(),
                    email: "ada@example.com".into(),
                    email_verified: true,
                    full_name: "Ada".into(),
                    console_role: None,
                    permissions: Default::default(),
                }),
            )
            .await
            .unwrap();
            let registry = state.registry.clone();
            let revoke = session.clone();
            let app = Router::new().route("/health", get(|| async { "ok" })).route(
                "/api/launcher/auth/link",
                post(move |headers: HeaderMap, Json(body): Json<serde_json::Value>| {
                    let registry = registry.clone();
                    let revoke = revoke.clone();
                    async move {
                        assert!(headers.contains_key(crate::brand::LAUNCHER_TOKEN_HEADER));
                        assert_eq!(body["session_id"], "bound-application-session");
                        assert_eq!(body["subject"], "new-subject");
                        assert_eq!(body["provider"], "google");
                        if outcome == "session_ended" {
                            admin_accounts::delete_session(&registry, &revoke).unwrap();
                        }
                        if outcome == "refused" {
                            StatusCode::CONFLICT
                        } else {
                            StatusCode::OK
                        }
                    }
                }),
            );
            let listener = tokio::net::TcpListener::bind(("127.0.0.1", 0)).await.unwrap();
            let port = listener.local_addr().unwrap().port();
            let task = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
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
            let result =
                complete(&state, &headers(&session), &session, "google", &identity()).await;
            assert_eq!(result.is_ok(), outcome == "accepted");
            if outcome == "session_ended" {
                assert!(result.unwrap_err().is::<PartialLink>());
            }
            assert_eq!(
                admin_accounts::account_identities(&state.registry, "ada@example.com")
                    .unwrap()
                    .len(),
                usize::from(outcome == "accepted")
            );
            task.abort();
        }
    }
}
