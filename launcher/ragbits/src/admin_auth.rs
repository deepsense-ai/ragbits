//! Authentication boundary for the launcher's remotely reachable operator surface.
//!
//! Providers implement [`AdminAuthPlugin`]. The first built-in provider trusts identity headers
//! injected by an authenticating reverse proxy (Kubernetes ingress/oauth2-proxy, Auth0 sidecar,
//! etc.). Header identity is accepted only from an explicitly trusted proxy address.

use std::net::IpAddr;

use axum::body::Body;
use axum::extract::{ConnectInfo, State};
use axum::http::{HeaderMap, Request, StatusCode};
use axum::middleware::Next;
use axum::response::{IntoResponse, Response};

use crate::config::AdminAuthConfig;
use crate::server::AppState;

/// The subject [`require_admin`] gives a loopback caller. A *display* name only — never a
/// permission. `AdminPrincipal.subject` is whatever the edge put in `user_header`, so any host
/// inside `trusted_proxies` can assert this exact string; anything that grants privilege by
/// comparing against it is comparing against attacker-supplied text. Use [`LoopbackPeer`].
pub const LOCAL_ADMIN: &str = "local-admin";

/// Proof that a request arrived over loopback, stamped from the peer address by [`require_admin`].
///
/// Unforgeable by construction: it is placed in the request's extensions from the connection
/// itself, and no header can put it there. This is what the revocation routes gate on
/// (`crate::revocation`).
#[derive(Clone, Copy, Debug)]
pub struct LoopbackPeer;

#[derive(Clone, Debug, serde::Serialize)]
pub struct AdminPrincipal {
    pub subject: String,
    pub display_name: String,
    pub roles: Vec<String>,
}

pub trait AdminAuthPlugin: Send + Sync {
    fn authenticate(
        &self,
        headers: &HeaderMap,
        peer: IpAddr,
    ) -> Result<AdminPrincipal, &'static str>;
}

struct ProxyHeadersPlugin<'a> {
    config: &'a AdminAuthConfig,
}

impl AdminAuthPlugin for ProxyHeadersPlugin<'_> {
    fn authenticate(
        &self,
        headers: &HeaderMap,
        peer: IpAddr,
    ) -> Result<AdminPrincipal, &'static str> {
        if !self.config.trusted_proxies.iter().any(|network| network.contains(&peer)) {
            return Err("identity headers came from an untrusted peer");
        }
        let value = |name: &str| {
            headers
                .get(name)
                .and_then(|value| value.to_str().ok())
                .map(str::trim)
                .filter(|value| !value.is_empty())
        };
        let subject = value(&self.config.user_header).ok_or("identity header is missing")?;
        let roles: Vec<String> = value(&self.config.roles_header)
            .unwrap_or_default()
            .split(',')
            .map(str::trim)
            .filter(|role| !role.is_empty())
            .map(str::to_owned)
            .collect();
        if !roles.iter().any(|role| role == &self.config.admin_role) {
            return Err("the authenticated user does not have the launcher admin role");
        }
        Ok(AdminPrincipal {
            subject: subject.to_owned(),
            display_name: value(&self.config.name_header).unwrap_or(subject).to_owned(),
            roles,
        })
    }
}

/// Protect the launcher UI and every `/ragbits/api/*` route. With no provider configured, only a
/// direct loopback caller is admitted, preserving the local-development behavior without making
/// that fallback usable through a remote bind.
pub async fn require_admin(
    State(state): State<AppState>,
    mut request: Request<Body>,
    next: Next,
) -> Response {
    let Some(ConnectInfo(peer)) =
        request.extensions().get::<ConnectInfo<std::net::SocketAddr>>().copied()
    else {
        return (StatusCode::UNAUTHORIZED, "cannot establish request peer\n").into_response();
    };
    // Keep the CLI usable on a remotely configured launcher: its control calls are direct
    // loopback requests and never traverse the authenticating edge. This does not widen remote
    // access — only a process already running in the launcher's own network namespace qualifies.
    let loopback = peer.ip().is_loopback();
    let principal = if loopback {
        Ok(AdminPrincipal {
            subject: LOCAL_ADMIN.into(),
            display_name: "Local administrator".into(),
            roles: vec!["admin".into()],
        })
    } else {
        match &state.admin_auth {
            Some(config) => {
                ProxyHeadersPlugin { config }.authenticate(request.headers(), peer.ip())
            }
            None => Err("remote launcher administration requires an auth plugin"),
        }
    };
    let principal = match principal {
        Ok(principal) => principal,
        Err(message) => return (StatusCode::UNAUTHORIZED, format!("{message}\n")).into_response(),
    };
    if loopback {
        // A caller on the launcher's own host is the one who undoes revocations, so the list is
        // not consulted for them — and this is decided by the peer address, not by the subject
        // being the string `local-admin`, which the edge can assert freely.
        request.extensions_mut().insert(LoopbackPeer);
        request.extensions_mut().insert(principal);
        return next.run(request).await;
    }
    // Last gate, after the edge has had its say: an operator locked out here stays locked out
    // whatever the identity provider still believes about their token (`crate::revocation`). No
    // subject is exempt — an edge asserting `local-admin` is an edge identity like any other.
    // Fails closed — a registry we cannot read is not permission to let an administrator in.
    match crate::revocation::is_denied(&state.registry, &principal.subject) {
        Ok(false) => {}
        Ok(true) => {
            return (
                StatusCode::FORBIDDEN,
                format!(
                    "{} is revoked on this launcher — an administrator on its host can restore \
                     access with `{} revoke --undo {}`\n",
                    principal.subject,
                    crate::brand::BRAND,
                    principal.subject
                ),
            )
                .into_response()
        }
        Err(err) => {
            tracing::error!("cannot read the admin revocation list: {err:#}");
            return (StatusCode::SERVICE_UNAVAILABLE, "revocation list unreadable\n")
                .into_response();
        }
    }
    request.extensions_mut().insert(principal);
    next.run(request).await
}

#[cfg(test)]
mod tests {
    use super::*;

    fn config() -> AdminAuthConfig {
        AdminAuthConfig {
            plugin: "proxy_headers".into(),
            user_header: "x-user".into(),
            name_header: "x-name".into(),
            roles_header: "x-roles".into(),
            admin_role: "ragbits-admin".into(),
            trusted_proxies: vec!["10.0.0.0/8".parse().unwrap()],
            cli: None,
        }
    }

    #[test]
    fn proxy_identity_requires_both_a_trusted_peer_and_admin_role() {
        let mut headers = HeaderMap::new();
        headers.insert("x-user", "ada@example.com".parse().unwrap());
        headers.insert("x-name", "Ada".parse().unwrap());
        headers.insert("x-roles", "viewer,ragbits-admin".parse().unwrap());
        let config = config();
        let plugin = ProxyHeadersPlugin { config: &config };

        let principal = plugin.authenticate(&headers, "10.2.3.4".parse().unwrap()).unwrap();
        assert_eq!(principal.subject, "ada@example.com");
        assert!(plugin.authenticate(&headers, "192.0.2.4".parse().unwrap()).is_err());

        headers.insert("x-roles", "viewer".parse().unwrap());
        assert!(plugin.authenticate(&headers, "10.2.3.4".parse().unwrap()).is_err());
    }
}

#[cfg(test)]
mod revocation_gate {
    use std::sync::Arc;

    use axum::body::Body;
    use axum::extract::ConnectInfo;
    use axum::http::{Request, StatusCode};
    use axum::routing::get;
    use axum::Router;
    use tower::ServiceExt;

    use crate::config::{AdminAuthConfig, Config};
    use crate::server::AppState;

    fn state() -> AppState {
        let registry = Arc::new(
            crate::registry::Registry::open_at(
                tempfile::tempdir().unwrap().keep().join("registry.redb"),
            )
            .unwrap(),
        );
        let identity =
            Arc::new(crate::identity::LauncherIdentity::load_or_create(&registry).unwrap());
        let client = crate::proxy::http_client();
        AppState {
            registry,
            config: Arc::new(tokio::sync::RwLock::new(Config::default())),
            server_port: 8000,
            provider: Arc::new(crate::provider::Provider::local(
                crate::provider::local::LocalProvider::new(
                    client.clone(),
                    8000,
                    identity.clone(),
                    None,
                    None,
                ),
            )),
            instances: crate::provider::InstanceView::default(),
            client,
            started: std::time::Instant::now(),
            admin_auth: Some(AdminAuthConfig {
                plugin: "proxy_headers".into(),
                user_header: "x-user".into(),
                name_header: "x-name".into(),
                roles_header: "x-roles".into(),
                admin_role: "admin".into(),
                trusted_proxies: vec!["10.0.0.0/8".parse().unwrap()],
                cli: None,
            }),
            identity,
            aggregate: None,
            aggregate_blobs: None,
            // Per-test file: these tests never read layouts back, but a shared path would let
            // two tests running in the same process scribble over each other.
            analytics_layouts: Arc::new(crate::analytics_layout::Store::new(
                tempfile::tempdir().unwrap().keep().join("analytics-layouts.json"),
            )),
        }
    }

    /// One protected route behind the real middleware, called as the edge would call it.
    async fn call_as(state: AppState, subject: &str) -> StatusCode {
        let app = Router::new()
            .route("/ragbits/api/me", get(|| async { "ok" }))
            .layer(axum::middleware::from_fn_with_state(state.clone(), super::require_admin))
            .with_state(state);
        let mut request = Request::builder()
            .uri("/ragbits/api/me")
            .header("x-user", subject)
            .header("x-roles", "admin")
            .body(Body::empty())
            .unwrap();
        // A peer inside the trusted proxy network — not loopback, or the plugin is bypassed and
        // the test would prove nothing about an edge-asserted identity.
        request
            .extensions_mut()
            .insert(ConnectInfo(std::net::SocketAddr::from(([10, 0, 0, 7], 4444))));
        app.oneshot(request).await.unwrap().status()
    }

    #[tokio::test]
    async fn an_edge_authenticated_admin_is_admitted() {
        assert_eq!(call_as(state(), "alice@example.com").await, StatusCode::OK);
    }

    /// The point of the whole module: the edge still vouches for this token — the IdP has not
    /// expired it and may not for hours — and the launcher refuses it anyway.
    #[tokio::test]
    async fn a_revoked_subject_is_refused_even_though_the_edge_vouched_for_them() {
        let state = state();
        crate::revocation::revoke(&state.registry, "alice@example.com").unwrap();

        assert_eq!(call_as(state.clone(), "alice@example.com").await, StatusCode::FORBIDDEN);
        // Revoking one operator must not lock out the rest.
        assert_eq!(call_as(state, "bob@example.com").await, StatusCode::OK);
    }

    #[tokio::test]
    async fn restoring_lets_them_back_in() {
        let state = state();
        crate::revocation::revoke(&state.registry, "alice@example.com").unwrap();
        crate::revocation::restore(&state.registry, "alice@example.com").unwrap();

        assert_eq!(call_as(state, "alice@example.com").await, StatusCode::OK);
    }

    /// The real revocation route behind the real middleware, called from `peer`.
    async fn call_revocations(
        state: AppState,
        peer: [u8; 4],
        headers: &[(&str, &str)],
    ) -> StatusCode {
        let app = Router::new()
            .route("/ragbits/api/revocations", get(crate::admin::revocations))
            .layer(axum::middleware::from_fn_with_state(state.clone(), super::require_admin))
            .with_state(state);
        let mut builder = Request::builder().uri("/ragbits/api/revocations");
        for (name, value) in headers {
            builder = builder.header(*name, *value);
        }
        let mut request = builder.body(Body::empty()).unwrap();
        request.extensions_mut().insert(ConnectInfo(std::net::SocketAddr::from((peer, 4444))));
        app.oneshot(request).await.unwrap().status()
    }

    /// The break-glass control must not be reachable by *claiming* to be local.
    ///
    /// `AdminPrincipal.subject` is whatever the edge put in `user_header`, and `trusted_proxies`
    /// is a range where any host can mint operator identities — so gating on the subject being
    /// `local-admin` gated on attacker-supplied text. A caller who could pass that gate could
    /// un-revoke themselves the moment they were cut off.
    #[tokio::test]
    async fn an_edge_claiming_to_be_local_admin_cannot_reach_revocation() {
        let status = call_revocations(
            state(),
            [10, 0, 0, 7],
            &[("x-user", super::LOCAL_ADMIN), ("x-roles", "admin")],
        )
        .await;

        assert_eq!(status, StatusCode::FORBIDDEN);
    }

    /// ...while the genuine article, over loopback, is admitted.
    #[tokio::test]
    async fn a_loopback_caller_reaches_revocation() {
        let status = call_revocations(state(), [127, 0, 0, 1], &[]).await;

        assert_eq!(status, StatusCode::OK);
    }

    /// And an edge-asserted `local-admin` is revocable like anyone else — the string buys nothing.
    #[tokio::test]
    async fn an_edge_asserted_local_admin_can_still_be_revoked() {
        let state = state();
        crate::revocation::revoke(&state.registry, super::LOCAL_ADMIN).unwrap();

        assert_eq!(call_as(state.clone(), super::LOCAL_ADMIN).await, StatusCode::FORBIDDEN);
        // The real loopback administrator is untouched: it is spared by the peer address, not by
        // the name, so the two cannot be confused.
        assert_eq!(call_revocations(state, [127, 0, 0, 1], &[]).await, StatusCode::OK);
    }

    /// Fail closed: a list we cannot parse must not read as "nobody is revoked".
    #[tokio::test]
    async fn an_unreadable_revocation_list_refuses_rather_than_admits() {
        let state = state();
        state
            .registry
            .update_meta("revoked_admin_subjects", |_| Ok(Some("not json".into())))
            .unwrap();

        assert_eq!(call_as(state, "alice@example.com").await, StatusCode::SERVICE_UNAVAILABLE);
    }
}
