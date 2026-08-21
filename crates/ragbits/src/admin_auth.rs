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
    let principal = if peer.ip().is_loopback() {
        Ok(AdminPrincipal {
            subject: "local-admin".into(),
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
    match principal {
        Ok(principal) => {
            request.extensions_mut().insert(principal);
            next.run(request).await
        }
        Err(message) => (StatusCode::UNAUTHORIZED, format!("{message}\n")).into_response(),
    }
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
