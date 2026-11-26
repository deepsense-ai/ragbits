//! Authentication boundary for the launcher's operator surface.
//!
//! Two ways through [`require_admin`], tried in an order that is a security property:
//!
//! 1. **A console session cookie** — the launcher's own accounts (`crate::admin_accounts`,
//!    ADR 0067), resolved fresh on every request.
//! 2. **Edge-injected identity headers** ([`AdminAuthPlugin`], the `proxy_headers` provider of
//!    ADR 0024): an authenticating reverse proxy performs login and asserts subject, name and
//!    roles, trusted only from `trusted_proxies`.
//!
//! **A connection is never a credential.** ADR 0024 admitted any loopback peer as a full
//! administrator; ADR 0067 removed that, because a shell, a container exec or a
//! `kubectl port-forward` is not a statement about who is at the keyboard, and the console let
//! every such caller in with no sign-in screen at all. The launcher seeds one bounded account
//! instead (`admin`/`admin`, forced change on first use) so a fresh install still has a way in.
//!
//! One narrow exception survives, and it is about *host access*, not identity: the break-glass
//! revocation routes still admit a bare loopback caller (ADR 0036). A running launcher holds the
//! registry's exclusive lock, so demanding a password there would make a lost one unrecoverable
//! without killing the launcher mid-incident.
//!
//! Every admitted principal carries a [`crate::admin_accounts::Role`]; [`require_manager`] and
//! [`require_admin_role`] are the per-route gates the router composes with (`crate::server`).
//! The revocation denylist (ADR 0036) applies to console subjects and edge subjects alike.

use std::net::IpAddr;

use axum::body::Body;
use axum::extract::{ConnectInfo, State};
use axum::http::{HeaderMap, Request, StatusCode};
use axum::middleware::Next;
use axum::response::{IntoResponse, Response};

use crate::admin_accounts::SessionOutcome;
use crate::admin_roles::Permissions;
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
/// (`crate::revocation`). Stamped for every loopback request — a console-authenticated local
/// admin included — because it records where the connection came from, not how it authenticated.
#[derive(Clone, Copy, Debug)]
pub struct LoopbackPeer;

#[derive(Clone, Debug, serde::Serialize)]
pub struct AdminPrincipal {
    pub subject: String,
    pub display_name: String,
    /// The id of the role this principal holds — for display, and for the console to preselect it.
    /// Never the thing a gate compares: two people on one role can hold different permissions once
    /// either carries an override.
    pub role: String,
    /// What this principal may actually do, resolved fresh on every request from the role row and
    /// the live overrides (`crate::admin_roles::resolve`). This is what every gate asks.
    pub permissions: Permissions,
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
        let roles: Vec<&str> = value(&self.config.roles_header)
            .unwrap_or_default()
            .split(',')
            .map(str::trim)
            .filter(|role| !role.is_empty())
            .collect();
        if !roles.iter().any(|role| role == &self.config.admin_role) {
            return Err("the authenticated user does not have the launcher admin role");
        }
        Ok(AdminPrincipal {
            subject: subject.to_owned(),
            display_name: value(&self.config.name_header).unwrap_or(subject).to_owned(),
            // An edge-asserted administrator holds everything, as it always did. Deliberately not
            // resolved through the `admin` role row: this principal has no account here, so an
            // operator editing that role would silently narrow an identity the *edge* vouched for
            // — and could lock out the deployment's own administrators, who have no console
            // account to be rescued through. How an edge asserts a finer role stays open
            // (`docs/concepts/where-next.md`, "Finer launcher-side roles").
            role: "edge".into(),
            permissions: Permissions::all(),
        })
    }
}

/// Refuse a browser-originated cross-site call to a state-changing console route.
///
/// The credential is an ambient cookie on an origin every agent shares, so "the cookie was sent"
/// proves nothing about *which page* made the request (ADR 0070). Browsers always stamp
/// `Sec-Fetch-Site` (and usually `Origin`) on scripted requests; a value naming another site is a
/// forgery whatever cookie rides along. **Absent headers pass** — that is what keeps `curl` and
/// `ragbits login --local` working, and it is sound because a browser never omits them.
///
/// What this cannot close: a *same-origin* agent page's fetch, which carries
/// `Sec-Fetch-Site: same-origin` honestly. That residue is the recorded trust assumption on
/// agents (ADR 0067); the full fix is the parked console-origin split.
pub fn cross_site_forgery(headers: &HeaderMap, public_url: Option<&str>) -> bool {
    // A browser's own verdict is authoritative and ends the check either way. The first cut let
    // an honest `same-origin` fall through to the Origin-vs-Host compare below — which fails
    // behind any Host-rewriting edge (nginx's default `proxy_set_header Host $proxy_host`, most
    // ingresses), i.e. exactly the topology a remote bind requires. That 403'd every console
    // write, login included, on the mainline remote deployment — the topology a remote bind
    // requires (ADR 0070).
    if let Some(site) = headers.get("sec-fetch-site").and_then(|value| value.to_str().ok()) {
        return !matches!(site, "same-origin" | "none");
    }
    // No Sec-Fetch (an old browser): fall back to Origin, compared against the origin the
    // deployment says browsers use — `public_url` — never the transport `Host`, which the edge
    // rewrites. Without a public_url the bind is loopback (nothing rewrites), so Host serves.
    if let Some(origin) = headers.get("origin").and_then(|value| value.to_str().ok()) {
        if origin == "null" {
            return true;
        }
        let origin_host = host_of(origin);
        let expected = public_url
            .map(host_of)
            .or_else(|| headers.get("host").and_then(|value| value.to_str().ok()).map(strip_port));
        if let Some(expected) = expected {
            return origin_host != expected;
        }
    }
    false
}

/// The host of a URL-ish string, without scheme or port: `https://a.example:443/x` → `a.example`.
fn host_of(url: &str) -> &str {
    let rest = url.split("://").nth(1).unwrap_or(url);
    strip_port(rest.split(['/', '?', '#']).next().unwrap_or(rest))
}

/// Drop a `:port` suffix, leaving a bracketed IPv6 authority intact.
fn strip_port(authority: &str) -> &str {
    if let Some(inside) = authority.strip_prefix('[') {
        return inside.split(']').next().unwrap_or(authority);
    }
    authority.split(':').next().unwrap_or(authority)
}

/// The address a login attempt is throttled against.
///
/// Behind an edge every request arrives from the proxy's one address, so keying the per-address
/// window on the TCP peer let fifty failed logins — one org-wide password rotation's worth — 429
/// every operator on the deployment, unauthenticated and renewable.
///
/// `X-Forwarded-For` is read **only** when the peer is inside `trusted_proxies`, and only its
/// rightmost hop: that is the value our own edge appended, and everything to its left is the
/// client's to forge. An untrusted peer's header is ignored entirely — an unauthenticated caller
/// who could set it would otherwise both evade their own limit and lock out anyone else's.
pub fn throttled_address(
    headers: &HeaderMap,
    peer: IpAddr,
    admin_auth: Option<&AdminAuthConfig>,
) -> IpAddr {
    let trusted = admin_auth
        .is_some_and(|config| config.trusted_proxies.iter().any(|net| net.contains(&peer)));
    if !trusted {
        return peer;
    }
    headers
        .get("x-forwarded-for")
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.rsplit(',').next())
        .and_then(|hop| hop.trim().parse().ok())
        .unwrap_or(peer)
}

/// The routes a `must_change_password` session may still reach: changing the password, the read
/// the console renders that screen from, and break-glass revocation.
fn open_under_forced_change(path: &str) -> bool {
    // `/revocations` included: the handlers gate on `LoopbackPeer` themselves, and without the
    // exemption a stored must-change CLI session turned `ragbits revoke` into a 409 — the
    // convenience credential disabling the break-glass path it must never outrank (ADR 0036).
    matches!(path, "/api/password" | "/api/auth/password" | "/api/me" | "/api/revocations")
}

/// Refuse a cross-site browser call to the two state-changing routes that sit *outside*
/// [`require_admin`] — `POST /api/login` and `POST /api/logout`.
///
/// They are unauthenticated by necessity (they are how a caller becomes signed in, and stops
/// being), which also put them outside the gate's own cross-site check. Both are still forgeable:
/// a cross-site logout POST signs the operator out at will, and a cross-site login POST plants
/// *the attacker's* session in the operator's browser, so anything they then do lands in an
/// account the attacker can read. Same rule, same helper — absent headers still pass, so
/// `ragbits login --local` and `curl` are untouched.
pub async fn refuse_cross_site(
    State(state): State<AppState>,
    request: Request<Body>,
    next: Next,
) -> Response {
    if cross_site_forgery(request.headers(), state.public_url.as_deref()) {
        return (StatusCode::FORBIDDEN, "cross-site request refused\n").into_response();
    }
    next.run(request).await
}

/// Protect the launcher UI and every `/api/*` route.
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
    // Cross-site browser writes are refused before any credential is consulted: the answer does
    // not depend on who the cookie says this is, and a rejected forgery must not learn whether a
    // session exists. Reads stay open to cross-site navigation (a link to the console is fine).
    if request.method() != axum::http::Method::GET
        && cross_site_forgery(request.headers(), state.public_url.as_deref())
    {
        return (StatusCode::FORBIDDEN, "cross-site request refused\n").into_response();
    }
    let loopback = peer.ip().is_loopback();
    if loopback {
        // A peer-address fact, stamped before any authentication happens: it records where the
        // connection came from, and the break-glass revocation routes gate on it — a local admin
        // signed in with a password must still be able to revoke.
        request.extensions_mut().insert(LoopbackPeer);
    }

    // 1. A console session cookie names an account of the launcher's own. Fails closed: a store
    //    that cannot be read is not permission to fall through to another way in.
    match crate::admin_accounts::resolve_cookie(&state.registry, request.headers()) {
        Ok(SessionOutcome::Resolved(session)) => {
            let crate::admin_accounts::ResolvedSession {
                account,
                must_change_password,
                permissions,
            } = *session;
            if let Some(refused) = deny_revoked(&state, &account.subject) {
                return refused;
            }
            if must_change_password && !open_under_forced_change(request.uri().path()) {
                return (
                    StatusCode::CONFLICT,
                    "this account's password must be changed before anything else — \
                     POST /api/password\n",
                )
                    .into_response();
            }
            request.extensions_mut().insert(AdminPrincipal {
                subject: account.subject,
                display_name: account.display_name,
                role: account.role,
                permissions,
            });
            return next.run(request).await;
        }
        Ok(SessionOutcome::Forced) => {
            return (
                StatusCode::BAD_REQUEST,
                "more than one console session cookie arrived — clear cookies and sign in again\n",
            )
                .into_response()
        }
        Ok(SessionOutcome::Disabled) => {
            return (StatusCode::FORBIDDEN, "this console account is disabled\n").into_response()
        }
        Ok(SessionOutcome::Absent) => {}
        Err(err) => {
            tracing::error!("cannot read console accounts: {err:#}");
            return (StatusCode::SERVICE_UNAVAILABLE, "console accounts unreadable\n")
                .into_response();
        }
    }

    // 2. Break-glass only: the revocation routes admit a bare loopback caller with no identity
    //    (ADR 0036). This is a statement about host access, not about who is asking — it grants
    //    nothing else, and the handlers gate on `LoopbackPeer` themselves.
    // ...and only for a caller that is not a browser. `Sec-Fetch-Site` is stamped by browsers on
    // every scripted request, so its presence means an agent page — same-origin, loopback, and
    // needing no cookie — was about to reach a control ADR 0036 argues from "a shell on the host".
    // curl and the CLI send no such header and are unaffected.
    let from_browser = request.headers().contains_key("sec-fetch-site");
    if loopback && !from_browser && request.uri().path() == "/api/revocations" {
        request.extensions_mut().insert(AdminPrincipal {
            subject: LOCAL_ADMIN.into(),
            display_name: "Local administrator".into(),
            role: LOCAL_ADMIN.into(),
            // Break-glass is a statement about host access, not about a role, so it is not
            // resolved through the role table either — an operator cannot edit their way out of
            // the control that exists for when everything else is wrong.
            permissions: Permissions::all(),
        });
        return next.run(request).await;
    }

    // 3. Edge-injected identity headers, from a trusted proxy only. A loopback peer reaches the
    //    plugin exactly when a deployment configured one — the same-host edge (oauth2-proxy on
    //    the launcher's own box) proxies from 127.0.0.1, and refusing loopback before the plugin
    //    locked that topology out entirely: no seed either, so no way in (ADR 0070).
    //    The plugin still requires the peer inside `trusted_proxies`, so a loopback deployment
    //    that has NOT named the loopback range keeps refusing header assertions from it.
    if loopback && state.admin_auth.is_none() {
        return (
            StatusCode::UNAUTHORIZED,
            "sign in to administer this launcher (POST /api/login)\n",
        )
            .into_response();
    }
    let principal = match &state.admin_auth {
        Some(config) => {
            match (ProxyHeadersPlugin { config }.authenticate(request.headers(), peer.ip())) {
                Ok(principal) => principal,
                Err(message) => {
                    return (StatusCode::UNAUTHORIZED, format!("{message}\n")).into_response()
                }
            }
        }
        None => {
            return (
                StatusCode::UNAUTHORIZED,
                "remote launcher administration requires an auth plugin\n",
            )
                .into_response()
        }
    };
    // Last gate, after the edge has had its say: an operator locked out here stays locked out
    // whatever the identity provider still believes about their token (`crate::revocation`). No
    // subject is exempt — an edge asserting `local-admin` is an edge identity like any other.
    if let Some(refused) = deny_revoked(&state, &principal.subject) {
        return refused;
    }
    request.extensions_mut().insert(principal);
    next.run(request).await
}

/// Route layer just inside [`require_admin`]: whatever principal it admitted — a console account,
/// an edge-asserted administrator, break-glass — leaves here with the deployment's withholdings
/// applied ([`AppState::withhold`], ADR 0231), so every gate, handler and `/api/me` sees them.
pub async fn withhold_from_principal(
    State(state): State<AppState>,
    mut request: Request<Body>,
    next: Next,
) -> Response {
    if let Some(mut principal) = request.extensions_mut().remove::<AdminPrincipal>() {
        state.withhold(&mut principal.permissions).await;
        request.extensions_mut().insert(principal);
    }
    next.run(request).await
}

/// The denylist's answer for `subject`, as a refusal to return — or `None` to proceed. Fails
/// closed: a registry we cannot read is not permission to let an administrator in.
fn deny_revoked(state: &AppState, subject: &str) -> Option<Response> {
    match crate::revocation::is_denied(&state.registry, subject) {
        Ok(false) => None,
        Ok(true) => Some(
            (
                StatusCode::FORBIDDEN,
                format!(
                    "{} is revoked on this launcher — an administrator on its host can restore \
                     access with `{} revoke --undo {}`\n",
                    subject,
                    crate::brand::BRAND,
                    subject
                ),
            )
                .into_response(),
        ),
        Err(err) => {
            tracing::error!("cannot read the admin revocation list: {err:#}");
            Some((StatusCode::SERVICE_UNAVAILABLE, "revocation list unreadable\n").into_response())
        }
    }
}

/// Route layer: refuse a principal who does not hold `permission` here.
///
/// Curried through `middleware::from_fn_with_state(permission, require_permission)` — the state is
/// the permission's own name, which is how one gate serves every route without a layer type per
/// permission. Layered *inside* [`require_admin`] (`route_layer` runs outermost-first), so the
/// principal is always present; a missing one is a wiring bug answered with 500, never an open
/// door.
///
/// The question is whether the principal holds `permission` at all: a launcher runs one project
/// (ADR 0240), so a route naming it in its path asks nothing a route without one does not.
pub async fn require_permission(
    State(permission): State<&'static str>,
    request: Request<Body>,
    next: Next,
) -> Response {
    let refusal = match request.extensions().get::<AdminPrincipal>() {
        None => {
            tracing::error!("a permission gate ran outside require_admin");
            Some(
                (StatusCode::INTERNAL_SERVER_ERROR, "permission gate misordered\n").into_response(),
            )
        }
        Some(principal) => (!principal.permissions.allows(permission)).then(|| {
            (
                StatusCode::FORBIDDEN,
                format!(
                    "this needs the {permission:?} permission, and {} does not hold it\n",
                    principal.subject
                ),
            )
                .into_response()
        }),
    };
    match refusal {
        Some(response) => response,
        None => next.run(request).await,
    }
}

/// Route layer for a route with one gate per plane: refuse a principal holding none of
/// `permissions` here. The handler then answers for each plane by what the caller holds (ADR 0222).
pub async fn require_any_permission(
    State(permissions): State<&'static [&'static str]>,
    request: Request<Body>,
    next: Next,
) -> Response {
    let Some(principal) = request.extensions().get::<AdminPrincipal>() else {
        tracing::error!("a permission gate ran outside require_admin");
        return (StatusCode::INTERNAL_SERVER_ERROR, "permission gate misordered\n").into_response();
    };
    if permissions.iter().any(|permission| principal.permissions.allows(permission)) {
        next.run(request).await
    } else {
        (
            StatusCode::FORBIDDEN,
            format!("this needs one of {permissions:?}, and {} holds none\n", principal.subject),
        )
            .into_response()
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

    /// P1-4: behind an edge every request arrives from the proxy's one address, so the per-address
    /// login window has to key on the forwarded hop — but only one the edge itself appended.
    #[test]
    fn the_login_window_keys_on_a_forwarded_hop_only_from_a_trusted_peer() {
        use super::throttled_address;

        let config = config();
        let mut headers = HeaderMap::new();
        headers.insert("x-forwarded-for", "203.0.113.9".parse().unwrap());
        let edge: IpAddr = "10.2.3.4".parse().unwrap();
        let stranger: IpAddr = "192.0.2.4".parse().unwrap();

        // Our own edge said who this is, so the window is that client's, not the whole deployment's.
        assert_eq!(
            throttled_address(&headers, edge, Some(&config)),
            "203.0.113.9".parse::<IpAddr>().unwrap()
        );
        // An untrusted peer's header is ignored outright: honouring it would let an
        // unauthenticated caller both evade their own limit and 429 anyone they name.
        assert_eq!(throttled_address(&headers, stranger, Some(&config)), stranger);
        // No edge configured at all — nothing may assert a hop.
        assert_eq!(throttled_address(&headers, edge, None), edge);

        // Only the rightmost hop counts; everything left of it is the client's to forge.
        headers.insert("x-forwarded-for", "1.2.3.4, 203.0.113.9".parse().unwrap());
        assert_eq!(
            throttled_address(&headers, edge, Some(&config)),
            "203.0.113.9".parse::<IpAddr>().unwrap()
        );
        // An unparseable hop falls back to the peer rather than to a default address that would
        // pool every malformed request into one window.
        headers.insert("x-forwarded-for", "not-an-address".parse().unwrap());
        assert_eq!(throttled_address(&headers, edge, Some(&config)), edge);
        // And with no header the peer is the answer, edge or not.
        headers.remove("x-forwarded-for");
        assert_eq!(throttled_address(&headers, edge, Some(&config)), edge);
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
        // An edge-asserted administrator holds everything and is deliberately not resolved through
        // a role row — an operator editing `admin` must not narrow an identity the edge vouched
        // for, and could otherwise lock out administrators who have no console account to be
        // rescued through.
        assert_eq!(principal.role, "edge");
        for entry in crate::admin_permissions::CATALOGUE {
            assert!(principal.permissions.allows(entry.id), "edge lost {}", entry.id);
        }
        assert!(plugin.authenticate(&headers, "192.0.2.4".parse().unwrap()).is_err());

        headers.insert("x-roles", "viewer".parse().unwrap());
        assert!(plugin.authenticate(&headers, "10.2.3.4".parse().unwrap()).is_err());
    }
}

/// The `AppState` the launcher's own tests build against: a fresh registry in a temp dir, an
/// edge plugin configured, no OIDC providers. Lives here rather than inside `mod gate` because
/// `admin.rs`'s handler tests need the same one — two copies would drift the moment `AppState`
/// grows a field.
#[cfg(test)]
pub fn test_state() -> crate::server::AppState {
    gate::state()
}

#[cfg(test)]
mod gate {
    use std::sync::Arc;

    use axum::body::Body;
    use axum::extract::ConnectInfo;
    use axum::http::{Request, StatusCode};
    use axum::routing::get;
    use axum::Router;
    use tower::ServiceExt;

    use super::cross_site_forgery;
    use crate::admin_accounts;
    use crate::config::{AdminAuthConfig, Config};
    use crate::server::AppState;
    use axum::http::HeaderMap;

    pub(super) fn state() -> AppState {
        let registry = Arc::new(
            crate::registry::Registry::open_at(
                tempfile::tempdir().unwrap().keep().join("registry.redb"),
            )
            .unwrap(),
        );
        // As `crate::server` seeds a real launcher: without the role rows, every account resolves
        // to no permissions and the gate tests would pass for the wrong reason.
        crate::admin_roles::seed_roles_if_empty(&registry).unwrap();
        let identity =
            Arc::new(crate::identity::LauncherIdentity::load_or_create(&registry).unwrap());
        let client = crate::proxy::http_client();
        AppState {
            scheduler: crate::scheduler::for_tests(registry.clone(), identity.clone()),
            registry: registry.clone(),
            config: Arc::new(tokio::sync::RwLock::new(Config::default())),
            server_port: 8000,
            public_url: None,
            provider: Arc::new(crate::provider::Provider::local(
                crate::provider::local::LocalProvider::new(
                    client.clone(),
                    8000,
                    identity.clone(),
                    crate::project_config::ProjectHandoff::new(
                        "http://127.0.0.1:8000".into(),
                        identity.clone(),
                    ),
                    None,
                    crate::config::StorageConfig::default(),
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
            analytics_layouts: Arc::new(crate::analytics_layout::Store::new(registry.clone())),
            console_throttles: Arc::new(admin_accounts::Throttles::default()),
            console_providers: Arc::new(crate::console_oidc::ConsoleProviders::build(&[]).unwrap()),
        }
    }

    fn account(subject: &str, role: &str) -> admin_accounts::Account {
        let now = chrono::Utc::now().to_rfc3339();
        admin_accounts::Account {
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
        }
    }

    /// A console account whose holder has completed bootstrap (their password is their own).
    fn settled_account(state: &AppState, subject: &str, role: &str) -> String {
        let hash = admin_accounts::hash_password_blocking("a fine password").unwrap();
        admin_accounts::create_account(
            &state.registry,
            &account(subject, role),
            Some((&hash, false)),
        )
        .unwrap();
        admin_accounts::new_session(
            &state.registry,
            subject,
            admin_accounts::SessionOrigin::Password,
            crate::config::DEFAULT_SESSION_TTL,
        )
        .unwrap()
    }

    fn app(state: AppState) -> Router {
        Router::new()
            .route("/api/me", get(|| async { "ok" }))
            .route("/api/password", get(|| async { "ok" }))
            .layer(axum::middleware::from_fn_with_state(state.clone(), super::require_admin))
            .with_state(state)
    }

    async fn call(state: AppState, peer: [u8; 4], headers: &[(&str, &str)]) -> StatusCode {
        call_path(state, peer, headers, "/api/me").await
    }

    async fn call_path(
        state: AppState,
        peer: [u8; 4],
        headers: &[(&str, &str)],
        path: &str,
    ) -> StatusCode {
        let app = app(state);
        let mut builder = Request::builder().uri(path);
        for (name, value) in headers {
            builder = builder.header(*name, *value);
        }
        let mut request = builder.body(Body::empty()).unwrap();
        request.extensions_mut().insert(ConnectInfo(std::net::SocketAddr::from((peer, 4444))));
        app.oneshot(request).await.unwrap().status()
    }

    async fn call_as(state: AppState, subject: &str) -> StatusCode {
        call(state, [10, 0, 0, 7], &[("x-user", subject), ("x-roles", "admin")]).await
    }

    // --- the edge path, unchanged behaviour ----------------------------------------------------

    #[tokio::test]
    async fn an_edge_authenticated_admin_is_admitted() {
        assert_eq!(call_as(state(), "alice@example.com").await, StatusCode::OK);
    }

    /// The point of the revocation module: the edge still vouches for this token — the IdP has
    /// not expired it and may not for hours — and the launcher refuses it anyway.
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

    // --- a connection is never a credential (ADR 0067) -----------------------------------------

    /// The console *shell* is served unauthenticated — it is the sign-in screen, and a browser
    /// with no session must be able to load it (`crate::server`'s `console_router`). What it
    /// renders is not: every `/api/*` byte is behind this gate.
    #[tokio::test]
    async fn the_console_shell_is_reachable_without_a_session_but_its_data_is_not() {
        let state = state();
        let app = Router::new()
            .route("/api/agents", get(|| async { "secret" }))
            .layer(axum::middleware::from_fn_with_state(state.clone(), super::require_admin))
            .merge(Router::new().route("/admin/", get(|| async { "<!doctype html>" })))
            .with_state(state);

        let mut shell = Request::builder().uri("/admin/").body(Body::empty()).unwrap();
        shell.extensions_mut().insert(ConnectInfo(std::net::SocketAddr::from(([127, 0, 0, 1], 1))));
        assert_eq!(app.clone().oneshot(shell).await.unwrap().status(), StatusCode::OK);

        let mut data = Request::builder().uri("/api/agents").body(Body::empty()).unwrap();
        data.extensions_mut().insert(ConnectInfo(std::net::SocketAddr::from(([127, 0, 0, 1], 1))));
        assert_eq!(app.oneshot(data).await.unwrap().status(), StatusCode::UNAUTHORIZED);
    }

    /// The hole this decision closes: the console admitted anyone who could open a socket to the
    /// launcher's own host — a shell, a `kubectl exec`, a `port-forward` — with no sign-in screen
    /// at all. A loopback peer is now refused like any other unauthenticated caller.
    #[tokio::test]
    async fn a_loopback_peer_is_refused_without_a_session() {
        assert_eq!(call(state(), [127, 0, 0, 1], &[]).await, StatusCode::UNAUTHORIZED);
    }

    /// And seeding the bootstrap account does not reopen it: the seeded credential is a way to
    /// *sign in*, never a way to skip signing in.
    #[tokio::test]
    async fn seeding_the_bootstrap_account_does_not_admit_a_loopback_peer() {
        let state = state();
        admin_accounts::seed_if_empty(&state.registry).unwrap();

        assert_eq!(call(state, [127, 0, 0, 1], &[]).await, StatusCode::UNAUTHORIZED);
    }

    // --- the console-session path --------------------------------------------------------------

    #[tokio::test]
    async fn a_console_session_is_admitted_from_loopback_and_from_anywhere() {
        let state = state();
        let session = settled_account(&state, "ada@corp", "admin");
        let cookie = format!("{}={session}", admin_accounts::SESSION_COOKIE);

        assert_eq!(
            call(state.clone(), [127, 0, 0, 1], &[("cookie", &cookie)]).await,
            StatusCode::OK
        );
        // Off loopback and off the trusted proxy range too: the cookie itself is the credential.
        assert_eq!(call(state, [203, 0, 113, 9], &[("cookie", &cookie)]).await, StatusCode::OK);
    }

    /// The denylist reaches console subjects, not just edge-asserted ones: a revocation covers a
    /// person however they authenticate.
    #[tokio::test]
    async fn a_revoked_console_subject_is_refused_though_the_cookie_verifies() {
        let state = state();
        let session = settled_account(&state, "ada@corp", "admin");
        crate::revocation::revoke(&state.registry, "ada@corp").unwrap();
        let cookie = format!("{}={session}", admin_accounts::SESSION_COOKIE);

        assert_eq!(
            call(state, [127, 0, 0, 1], &[("cookie", &cookie)]).await,
            StatusCode::FORBIDDEN
        );
    }

    /// A password an administrator chose is one they know (ADR 0047): until the holder sets
    /// their own, the session opens nothing but the change itself and the read the gate renders
    /// from.
    #[tokio::test]
    async fn a_default_password_still_reaches_the_change_and_the_me_read() {
        let state = state();
        let hash = admin_accounts::hash_password_blocking("a fine password").unwrap();
        admin_accounts::create_account(
            &state.registry,
            &account("ada@corp", "admin"),
            Some((&hash, true)), // must_change_password
        )
        .unwrap();
        let session = admin_accounts::new_session(
            &state.registry,
            "ada@corp",
            admin_accounts::SessionOrigin::Password,
            crate::config::DEFAULT_SESSION_TTL,
        )
        .unwrap();
        let cookie = format!("{}={session}", admin_accounts::SESSION_COOKIE);

        // Not loopback: over loopback the incomplete-bootstrap fallback would admit the request
        // anyway, and this test is about the cookie's own exemptions.
        for path in ["/api/me", "/api/password"] {
            assert_eq!(
                call_path(state.clone(), [203, 0, 113, 9], &[("cookie", &cookie)], path).await,
                StatusCode::OK
            );
        }
    }

    /// The non-exempt half of the forced change: a routed, gated route answers 409.
    #[tokio::test]
    async fn a_default_password_is_held_at_409_on_a_gated_route() {
        let state = state();
        let hash = admin_accounts::hash_password_blocking("a fine password").unwrap();
        admin_accounts::create_account(
            &state.registry,
            &account("ada@corp", "admin"),
            Some((&hash, true)),
        )
        .unwrap();
        let session = admin_accounts::new_session(
            &state.registry,
            "ada@corp",
            admin_accounts::SessionOrigin::Password,
            crate::config::DEFAULT_SESSION_TTL,
        )
        .unwrap();
        let cookie = format!("{}={session}", admin_accounts::SESSION_COOKIE);

        let app = Router::new()
            .route("/api/overview", get(|| async { "ok" }))
            .layer(axum::middleware::from_fn_with_state(state.clone(), super::require_admin))
            .with_state(state);
        let mut request = Request::builder()
            .uri("/api/overview")
            .header("cookie", &cookie)
            .body(Body::empty())
            .unwrap();
        request
            .extensions_mut()
            .insert(ConnectInfo(std::net::SocketAddr::from(([203, 0, 113, 9], 4444))));

        assert_eq!(app.oneshot(request).await.unwrap().status(), StatusCode::CONFLICT);
    }

    /// The hold is on the *door*, not on the account. An account provisioned with a password who
    /// arrives through a redirect provider instead never saw that password, so holding them at a
    /// form that asks for it — with every other route 409ing behind it — locks them out for good.
    /// retired record 0069; current contract: ADR 0233 makes this the ordinary case: one account, a credential and an issuer both.
    #[tokio::test]
    async fn a_redirect_sign_in_is_not_held_by_a_password_it_never_used() {
        let state = state();
        let hash = admin_accounts::hash_password_blocking("a fine password").unwrap();
        admin_accounts::create_account(
            &state.registry,
            &account("ada@corp", "admin"),
            Some((&hash, true)), // must_change_password, and never told to Ada
        )
        .unwrap();
        let session = admin_accounts::new_session(
            &state.registry,
            "ada@corp",
            admin_accounts::SessionOrigin::Redirect,
            crate::config::DEFAULT_SESSION_TTL,
        )
        .unwrap();
        let cookie = format!("{}={session}", admin_accounts::SESSION_COOKIE);

        let app = Router::new()
            .route("/api/overview", get(|| async { "ok" }))
            .layer(axum::middleware::from_fn_with_state(state.clone(), super::require_admin))
            .with_state(state);
        let mut request = Request::builder()
            .uri("/api/overview")
            .header("cookie", &cookie)
            .body(Body::empty())
            .unwrap();
        request
            .extensions_mut()
            .insert(ConnectInfo(std::net::SocketAddr::from(([203, 0, 113, 9], 4444))));

        assert_eq!(app.oneshot(request).await.unwrap().status(), StatusCode::OK);
    }

    /// A disabled account with a live cookie is refused — not treated as signed out, which over
    /// loopback would fall through to the bootstrap administrator and out-wait the switch-off.
    #[tokio::test]
    async fn a_disabled_account_is_refused_not_signed_out() {
        let state = state();
        let session = settled_account(&state, "ada@corp", "admin");
        settled_account(&state, "bo@corp", "admin");
        admin_accounts::update_account(
            &state.registry,
            "ada@corp",
            admin_accounts::AccountUpdate { disabled: Some(true), ..Default::default() },
        )
        .unwrap();
        let cookie = format!("{}={session}", admin_accounts::SESSION_COOKIE);

        assert_eq!(
            call(state, [127, 0, 0, 1], &[("cookie", &cookie)]).await,
            StatusCode::FORBIDDEN
        );
    }

    #[tokio::test]
    async fn project_registration_and_removal_are_not_routes() {
        let state = state();
        let session = settled_account(&state, "root@corp", "admin");
        for (method, path) in [("POST", "/api/agents"), ("DELETE", "/api/agents/x")] {
            let mut request = Request::builder()
                .method(method)
                .uri(path)
                .header("cookie", format!("{}={session}", admin_accounts::SESSION_COOKIE))
                .body(Body::empty())
                .unwrap();
            request
                .extensions_mut()
                .insert(ConnectInfo(std::net::SocketAddr::from(([127, 0, 0, 1], 4444))));
            let response = crate::server::admin_routes(&state)
                .with_state(state.clone())
                .oneshot(request)
                .await
                .unwrap();
            assert_eq!(response.status(), StatusCode::METHOD_NOT_ALLOWED);
        }
    }

    // --- the permission gates ------------------------------------------------------------------

    /// Triage is a write, and a separate permission from reading the reports: a role that may read
    /// conversation history is not thereby a role that decides what the team accepted.
    #[tokio::test]
    async fn triaging_a_report_refuses_a_role_that_only_reads() {
        let state = state();
        settled_account(&state, "root@corp", "admin");
        // `viewer` is a seeded role: it reads, and holds nothing that writes.
        let session = settled_account(&state, "viewer@corp", "viewer");
        let mut request = Request::builder()
            .method(hyper::Method::PUT)
            .uri("/ragbits/api/console/reports/triage")
            .header("content-type", "application/json")
            .header("cookie", format!("{}={session}", admin_accounts::SESSION_COOKIE))
            .body(Body::from(
                serde_json::json!({
                    "project": "billing",
                    "tenant_id": "acme.example",
                    "report_id": "1",
                    "status": "accepted",
                })
                .to_string(),
            ))
            .unwrap();
        request
            .extensions_mut()
            .insert(ConnectInfo(std::net::SocketAddr::from(([203, 0, 113, 9], 4444))));
        let response = crate::server::admin_routes(&state)
            .with_state(state.clone())
            .oneshot(request)
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::FORBIDDEN);
    }

    /// The directory join behind a conversation's owner is `project_users.read`'s to give, and the
    /// conversation routes are gated on `conversations.read`. Whoever holds only the second gets
    /// the page — refusing it would be wrong, the transcripts are theirs to read — and gets it
    /// carrying the account ids it always carried, with no names beside them.
    #[test]
    fn naming_a_conversations_owner_is_the_directory_permissions_to_give() {
        let reader = crate::admin_auth::AdminPrincipal {
            subject: "reader@corp".into(),
            display_name: "reader".into(),
            role: "custom".into(),
            // Built the way a real principal's is: a role of nothing, plus one grant.
            permissions: crate::admin_roles::resolve(
                None,
                &[crate::admin_roles::Override {
                    effect: crate::admin_roles::Effect::Allow,
                    permission: crate::admin_permissions::CONVERSATIONS_READ.into(),
                    expires_at: None,
                    note: None,
                    granted_by: "root@corp".into(),
                    granted_at: chrono::Utc::now().to_rfc3339(),
                }],
                chrono::Utc::now(),
            ),
        };
        let operator = crate::admin_auth::AdminPrincipal {
            permissions: crate::admin_roles::Permissions::all(),
            ..reader.clone()
        };

        assert!(!crate::admin::may_name_owners(&reader));
        assert!(crate::admin::may_name_owners(&operator));
    }

    /// Removing somebody from a project's directory is the sharpest of the directory writes, and
    /// carries the same permission as the rest of them — never conversation access, which is what
    /// a reader holds.
    #[tokio::test]
    async fn removing_a_project_user_refuses_a_role_that_only_reads() {
        let state = state();
        settled_account(&state, "root@corp", "admin");
        let session = settled_account(&state, "viewer@corp", "viewer");
        let mut request = Request::builder()
            .method(hyper::Method::DELETE)
            .uri("/api/agents/travel/users/acct_1")
            .header("cookie", format!("{}={session}", admin_accounts::SESSION_COOKIE))
            .body(Body::empty())
            .unwrap();
        request
            .extensions_mut()
            .insert(ConnectInfo(std::net::SocketAddr::from(([203, 0, 113, 9], 4444))));
        let response = crate::server::admin_routes(&state)
            .with_state(state.clone())
            .oneshot(request)
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn transcript_routes_refuse_roles_without_permission_on_the_production_router() {
        let state = state();
        settled_account(&state, "root@corp", "admin");
        for role in ["empty"] {
            let subject = format!("{role:?}@corp");
            let session = settled_account(&state, &subject, role);
            for path in [
                "/api/agents/x/conversation",
                "/api/agents/x/conversations",
                "/api/console/projects",
                "/api/console/reports",
                "/api/agents/x/assets/t/c/blobs/ref",
            ] {
                let mut request = Request::builder()
                    .uri(path)
                    .header("cookie", format!("{}={session}", admin_accounts::SESSION_COOKIE))
                    .body(Body::empty())
                    .unwrap();
                request
                    .extensions_mut()
                    .insert(ConnectInfo(std::net::SocketAddr::from(([203, 0, 113, 9], 4444))));
                let response = crate::server::admin_routes(&state)
                    .with_state(state.clone())
                    .oneshot(request)
                    .await
                    .unwrap();
                assert_eq!(response.status(), StatusCode::FORBIDDEN, "{role:?}: {path}");
            }
        }
    }

    /// A dimension's prompt is sent to a model on every turn of every conversation, so reading and
    /// writing the set are separate permissions on one path — and neither is implied by being able
    /// to sign in.
    #[tokio::test]
    async fn annotation_routes_refuse_a_role_without_the_permission() {
        let state = state();
        settled_account(&state, "root@corp", "admin");
        let session = settled_account(&state, "nobody@corp", "empty");
        for method in ["GET", "PUT"] {
            let mut request = Request::builder()
                .method(method)
                .uri("/api/agents/x/annotations")
                .header("cookie", format!("{}={session}", admin_accounts::SESSION_COOKIE))
                .header("content-type", "application/json")
                .body(Body::from(r#"{"revision":0,"dimensions":[]}"#))
                .unwrap();
            request
                .extensions_mut()
                .insert(ConnectInfo(std::net::SocketAddr::from(([203, 0, 113, 9], 4444))));
            let response = crate::server::admin_routes(&state)
                .with_state(state.clone())
                .oneshot(request)
                .await
                .unwrap();
            assert_eq!(response.status(), StatusCode::FORBIDDEN, "{method} /annotations");
        }
    }

    /// Seeing a project's feature flags is a viewer's; switching one is not. The viewer's read gets
    /// past the gate (and then finds no project here), the switch is refused at it.
    #[tokio::test]
    async fn switching_a_feature_flag_refuses_a_role_that_only_reads() {
        let state = state();
        settled_account(&state, "root@corp", "admin");
        let session = settled_account(&state, "viewer@corp", "viewer");
        for (method, path, refused) in [
            ("GET", "/api/agents/x/features", false),
            ("PUT", "/api/agents/x/features/memory", true),
        ] {
            let mut request = Request::builder()
                .method(method)
                .uri(path)
                .header("cookie", format!("{}={session}", admin_accounts::SESSION_COOKIE))
                .header("content-type", "application/json")
                .body(Body::from(r#"{"enabled":false}"#))
                .unwrap();
            request
                .extensions_mut()
                .insert(ConnectInfo(std::net::SocketAddr::from(([203, 0, 113, 9], 4444))));
            let response = crate::server::admin_routes(&state)
                .with_state(state.clone())
                .oneshot(request)
                .await
                .unwrap();
            assert_eq!(response.status() == StatusCode::FORBIDDEN, refused, "{method} {path}");
        }
    }

    /// Reading a project's app config is a viewer's; setting or resetting a value is not (ADR 0279).
    #[tokio::test]
    async fn changing_app_config_refuses_a_role_that_only_reads() {
        let state = state();
        settled_account(&state, "root@corp", "admin");
        let session = settled_account(&state, "viewer@corp", "viewer");
        for (method, path, refused) in [
            ("GET", "/api/agents/x/config", false),
            ("PUT", "/api/agents/x/config/welcome_title", true),
            ("DELETE", "/api/agents/x/config/welcome_title", true),
        ] {
            let mut request = Request::builder()
                .method(method)
                .uri(path)
                .header("cookie", format!("{}={session}", admin_accounts::SESSION_COOKIE))
                .header("content-type", "application/json")
                .body(Body::from(r#"{"value":"Hi"}"#))
                .unwrap();
            request
                .extensions_mut()
                .insert(ConnectInfo(std::net::SocketAddr::from(([203, 0, 113, 9], 4444))));
            let response = crate::server::admin_routes(&state)
                .with_state(state.clone())
                .oneshot(request)
                .await
                .unwrap();
            assert_eq!(response.status() == StatusCode::FORBIDDEN, refused, "{method} {path}");
        }
    }

    #[tokio::test]
    async fn production_business_routes_enforce_action_and_project_permissions() {
        let state = state();
        settled_account(&state, "root@corp", "admin");
        scoped_role(&state, "workflow-reader", crate::admin_permissions::WORKFLOWS_READ);
        let session = settled_account(&state, "reader@corp", "workflow-reader");
        for (method, path, expected) in [
            ("GET", "/api/agents/visible/workflows", StatusCode::NOT_FOUND),
            ("GET", "/api/agents/secret/workflows", StatusCode::NOT_FOUND),
            ("GET", "/api/agents/visible/workflows/job/config", StatusCode::NOT_FOUND),
            ("PUT", "/api/agents/visible/workflows/job/config", StatusCode::FORBIDDEN),
            ("PUT", "/api/agents/visible/workflows/job/enabled", StatusCode::FORBIDDEN),
            ("POST", "/api/agents/visible/workflows/job/run", StatusCode::FORBIDDEN),
            ("GET", "/api/agents/visible/analytics/tables/turns", StatusCode::FORBIDDEN),
            ("POST", "/api/agents/visible/analytics/query", StatusCode::FORBIDDEN),
        ] {
            let mut request = Request::builder()
                .method(method)
                .uri(path)
                .header("cookie", format!("{}={session}", admin_accounts::SESSION_COOKIE))
                .header("content-type", "application/json")
                .body(Body::from("{}"))
                .unwrap();
            request
                .extensions_mut()
                .insert(ConnectInfo(std::net::SocketAddr::from(([203, 0, 113, 9], 4444))));
            let response = crate::server::admin_routes(&state)
                .with_state(state.clone())
                .oneshot(request)
                .await
                .unwrap();
            assert_eq!(response.status(), expected, "{method} {path}");
        }
    }

    /// Application datasets are analytics (ADR 0231): discovery and a dataset's rows both need
    /// `analytics.read` for the project in the path, and conversation access opens neither. A passed
    /// gate reads as 404 here — the test registry holds no project to relay to.
    #[tokio::test]
    async fn dataset_routes_enforce_the_analytics_permissions_per_project() {
        let state = state();
        settled_account(&state, "root@corp", "admin");
        scoped_role(&state, "analytics-reader", crate::admin_permissions::ANALYTICS_READ);
        scoped_role(&state, "history-reader", crate::admin_permissions::CONVERSATIONS_READ);
        let analytics = settled_account(&state, "analyst@corp", "analytics-reader");
        let history = settled_account(&state, "historian@corp", "history-reader");
        let query = "/api/agents/visible/analytics/datasets/shop.orders/query";
        for (session, method, path, expected) in [
            (&analytics, "GET", "/api/agents/visible/analytics/datasets", StatusCode::NOT_FOUND),
            (&analytics, "GET", "/api/agents/secret/analytics/datasets", StatusCode::NOT_FOUND),
            (&analytics, "POST", query, StatusCode::NOT_FOUND),
            (
                &analytics,
                "POST",
                "/api/agents/secret/analytics/datasets/shop.orders/query",
                StatusCode::NOT_FOUND,
            ),
            (
                &analytics,
                "POST",
                "/api/agents/visible/analytics/datasets/Shop.Orders/query",
                StatusCode::UNPROCESSABLE_ENTITY,
            ),
            (&history, "GET", "/api/agents/visible/analytics/datasets", StatusCode::FORBIDDEN),
            (&history, "POST", query, StatusCode::FORBIDDEN),
        ] {
            let mut request = Request::builder()
                .method(method)
                .uri(path)
                .header("cookie", format!("{}={session}", admin_accounts::SESSION_COOKIE))
                .header("content-type", "application/json")
                .body(Body::from("{}"))
                .unwrap();
            request
                .extensions_mut()
                .insert(ConnectInfo(std::net::SocketAddr::from(([203, 0, 113, 9], 4444))));
            let response = crate::server::admin_routes(&state)
                .with_state(state.clone())
                .oneshot(request)
                .await
                .unwrap();
            assert_eq!(response.status(), expected, "{method} {path}");
        }
    }

    /// A project's scopes are read and edited under two permissions of their own, narrowed to the
    /// project in the path: a reader reaches the listing of the project they were scoped to (404,
    /// since the test registry holds no such project — the gate passed), nothing of another, and
    /// no write anywhere.
    #[tokio::test]
    async fn production_project_scope_routes_enforce_read_manage_and_project() {
        let state = state();
        settled_account(&state, "root@corp", "admin");
        scoped_role(&state, "scope-reader", crate::admin_permissions::PROJECT_SCOPES_READ);
        let session = settled_account(&state, "reader@corp", "scope-reader");
        for (method, path, expected) in [
            ("GET", "/api/agents/visible/permissions/tenants", StatusCode::NOT_FOUND),
            ("GET", "/api/agents/visible/permissions/scopes", StatusCode::NOT_FOUND),
            ("GET", "/api/agents/visible/permissions/roles", StatusCode::NOT_FOUND),
            ("GET", "/api/agents/visible/permissions/users?user_id=a", StatusCode::NOT_FOUND),
            ("GET", "/api/agents/secret/permissions/scopes", StatusCode::NOT_FOUND),
            ("PUT", "/api/agents/visible/permissions/roles", StatusCode::FORBIDDEN),
            ("DELETE", "/api/agents/visible/permissions/roles?role=x", StatusCode::FORBIDDEN),
            ("PUT", "/api/agents/visible/permissions/users", StatusCode::FORBIDDEN),
        ] {
            let mut request = Request::builder()
                .method(method)
                .uri(path)
                .header("cookie", format!("{}={session}", admin_accounts::SESSION_COOKIE))
                .header("content-type", "application/json")
                .body(Body::from("{}"))
                .unwrap();
            request
                .extensions_mut()
                .insert(ConnectInfo(std::net::SocketAddr::from(([203, 0, 113, 9], 4444))));
            let response = crate::server::admin_routes(&state)
                .with_state(state.clone())
                .oneshot(request)
                .await
                .unwrap();
            assert_eq!(response.status(), expected, "{method} {path}");
        }
    }

    async fn access_call(
        state: &AppState,
        session: &str,
        method: &str,
        path: &str,
        body: serde_json::Value,
    ) -> (StatusCode, serde_json::Value) {
        let mut request = Request::builder()
            .method(method)
            .uri(path)
            .header("cookie", format!("{}={session}", admin_accounts::SESSION_COOKIE))
            .header("content-type", "application/json")
            .body(Body::from(body.to_string()))
            .unwrap();
        request
            .extensions_mut()
            .insert(ConnectInfo(std::net::SocketAddr::from(([203, 0, 113, 9], 4444))));
        let response = crate::server::admin_routes(state)
            .with_state(state.clone())
            .oneshot(request)
            .await
            .unwrap();
        let status = response.status();
        let bytes = axum::body::to_bytes(response.into_body(), usize::MAX).await.unwrap();
        (status, serde_json::from_slice(&bytes).unwrap_or_default())
    }

    fn unscoped_role(state: &AppState, id: &str, permissions: &[&str]) {
        let now = admin_accounts::now_rfc3339();
        crate::admin_roles::create_role(
            &state.registry,
            &crate::admin_roles::RoleRow {
                id: id.into(),
                display_name: id.into(),
                description: String::new(),
                grants: permissions
                    .iter()
                    .map(|permission| crate::admin_roles::Grant {
                        permission: (*permission).into(),
                    })
                    .collect(),
                built_in: false,
                edited: false,
                created_at: now.clone(),
                updated_at: now,
            },
        )
        .unwrap();
    }

    async fn access_state() -> AppState {
        let state = state();
        state.config.write().await.set_project(
            "visible",
            serde_json::from_value(serde_json::json!({"path": "/tmp/visible"})).unwrap(),
        );
        state
    }

    const ACCOUNTS: &str = "/api/agents/visible/access/accounts";

    #[tokio::test]
    async fn the_access_routes_refuse_an_account_holding_neither_plane() {
        use serde_json::json;
        let state = access_state().await;
        settled_account(&state, "root@corp", "admin");
        let session = settled_account(&state, "nobody@corp", "empty");
        for (method, path, body) in [
            ("GET", ACCOUNTS, json!({})),
            ("PATCH", ACCOUNTS, json!({"subject": "root@corp", "disabled": true})),
            ("DELETE", ACCOUNTS, json!({"subject": "root@corp"})),
            ("GET", "/api/agents/visible/access/effective?subject=root@corp", json!({})),
            (
                "POST",
                "/api/agents/visible/access/bulk",
                json!({"accounts": [{"subject": "root@corp"}], "disabled": true}),
            ),
        ] {
            let (status, _) = access_call(&state, &session, method, path, body).await;
            assert_eq!(status, StatusCode::FORBIDDEN, "{method} {path}");
        }
        let root = admin_accounts::get_account(&state.registry, "root@corp").unwrap().unwrap();
        assert!(!root.disabled);
    }

    #[tokio::test]
    async fn a_read_shows_only_the_planes_its_caller_holds_and_stops_at_the_project_boundary() {
        let state = access_state().await;
        settled_account(&state, "root@corp", "admin");
        scoped_role(&state, "project-reader", crate::admin_permissions::PROJECT_USERS_READ);
        let project = settled_account(&state, "project@corp", "project-reader");
        unscoped_role(&state, "console-reader", &[crate::admin_permissions::CONSOLE_USERS_READ]);
        let console = settled_account(&state, "console@corp", "console-reader");

        let (status, body) =
            access_call(&state, &project, "GET", ACCOUNTS, serde_json::json!({})).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["sections"]["console"], false);
        assert!(body["accounts"].as_array().unwrap().is_empty(), "no console row crosses");

        let other = "/api/agents/secret/access/accounts";
        let (status, _) = access_call(&state, &project, "GET", other, serde_json::json!({})).await;
        assert_eq!(status, StatusCode::NOT_FOUND, "a project this launcher does not run");

        let (status, body) =
            access_call(&state, &console, "GET", ACCOUNTS, serde_json::json!({})).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["sections"]["project"], false);
        let rows = body["accounts"].as_array().unwrap();
        assert!(rows.iter().any(|row| row["subject"] == "root@corp"));
        assert!(rows.iter().all(|row| row["kind"] == "person"));
    }

    #[tokio::test]
    async fn a_write_needs_each_planes_own_permission() {
        use serde_json::json;
        let state = access_state().await;
        settled_account(&state, "root@corp", "admin");
        settled_account(&state, "val@corp", "viewer");
        unscoped_role(&state, "project-manager", &[crate::admin_permissions::PROJECT_USERS_MANAGE]);
        let session = settled_account(&state, "pm@corp", "project-manager");
        let (status, _) = access_call(
            &state,
            &session,
            "PATCH",
            ACCOUNTS,
            json!({"subject": "val@corp", "console_role": "admin"}),
        )
        .await;
        assert_eq!(status, StatusCode::FORBIDDEN, "a project manager mints no console admin");
        let val = admin_accounts::get_account(&state.registry, "val@corp").unwrap().unwrap();
        assert_eq!(val.role, "viewer");
    }

    #[tokio::test]
    async fn the_unified_edit_keeps_the_owner_and_self_guards() {
        use serde_json::json;
        let state = access_state().await;
        let session = settled_account(&state, "root@corp", "admin");
        settled_account(&state, "val@corp", "viewer");

        let (status, _) = access_call(
            &state,
            &session,
            "PATCH",
            ACCOUNTS,
            json!({"subject": "root@corp", "disabled": true}),
        )
        .await;
        assert_eq!(status, StatusCode::CONFLICT, "nobody disables their own account");

        let (status, _) = access_call(
            &state,
            &session,
            "PATCH",
            ACCOUNTS,
            json!({"subject": "root@corp", "console_role": "viewer"}),
        )
        .await;
        assert_eq!(status, StatusCode::CONFLICT, "the last owner stays");

        let (status, _) =
            access_call(&state, &session, "DELETE", ACCOUNTS, json!({"subject": "root@corp"}))
                .await;
        assert_eq!(status, StatusCode::CONFLICT);

        let (status, _) = access_call(
            &state,
            &session,
            "PATCH",
            ACCOUNTS,
            json!({"subject": "val@corp", "project_roles": ["member"]}),
        )
        .await;
        assert_eq!(status, StatusCode::CONFLICT, "no project account: refused, not dropped");

        let (status, body) = access_call(
            &state,
            &session,
            "PATCH",
            ACCOUNTS,
            json!({"subject": "val@corp", "console_role": ""}),
        )
        .await;
        assert_eq!(status, StatusCode::OK, "{body}");
        let val = admin_accounts::get_account(&state.registry, "val@corp").unwrap().unwrap();
        assert_eq!(val.role, "");
        assert_eq!(val.role_source, Some(admin_accounts::RoleSource::Operator));
    }

    /// A disable lands on the next request: the session survives, and its next answer is a refusal.
    #[tokio::test]
    async fn a_disable_through_access_refuses_the_very_next_request() {
        use serde_json::json;
        let state = access_state().await;
        let session = settled_account(&state, "root@corp", "admin");
        let target = settled_account(&state, "val@corp", "admin");
        let (status, _) = access_call(&state, &target, "GET", ACCOUNTS, json!({})).await;
        assert_eq!(status, StatusCode::OK);
        let (status, _) = access_call(
            &state,
            &session,
            "PATCH",
            ACCOUNTS,
            json!({"subject": "val@corp", "disabled": true}),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        let (status, _) = access_call(&state, &target, "GET", ACCOUNTS, json!({})).await;
        assert_eq!(status, StatusCode::FORBIDDEN);
    }

    /// A bulk action acts on the accounts it names and on nothing else, and one refusal does not
    /// stop the rest: a filter is the browser's business and never reaches this route.
    #[tokio::test]
    async fn a_bulk_action_touches_exactly_what_it_names() {
        use serde_json::json;
        let state = access_state().await;
        let session = settled_account(&state, "root@corp", "admin");
        settled_account(&state, "ann@corp", "viewer");
        settled_account(&state, "bob@corp", "viewer");
        settled_account(&state, "cat@corp", "viewer");
        let (status, body) = access_call(
            &state,
            &session,
            "POST",
            "/api/agents/visible/access/bulk",
            json!({"accounts": [{"subject": "ann@corp"}, {"subject": "root@corp"},
                                {"subject": "bob@corp"}], "disabled": true}),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["failed"], 1, "{body}");
        let disabled = |subject: &str| {
            admin_accounts::get_account(&state.registry, subject).unwrap().unwrap().disabled
        };
        assert!(disabled("ann@corp") && disabled("bob@corp"));
        assert!(!disabled("root@corp"), "the self-lockout guard holds inside a selection");
        assert!(!disabled("cat@corp"), "not named, not touched");

        let (status, _) = access_call(
            &state,
            &session,
            "POST",
            "/api/agents/visible/access/bulk",
            json!({"accounts": [], "disabled": true}),
        )
        .await;
        assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY);
    }

    #[tokio::test]
    async fn production_transcript_routes_and_collections_enforce_project_scope() {
        let state = state();
        state.config.write().await.set_project(
            "visible",
            serde_json::from_value(serde_json::json!({"path": "/tmp/visible"})).unwrap(),
        );
        settled_account(&state, "root@corp", "admin");
        let session = settled_account(&state, "reader@corp", "empty");
        admin_accounts::update_account(
            &state.registry,
            "reader@corp",
            admin_accounts::AccountUpdate {
                overrides: Some(
                    [
                        crate::admin_permissions::CONVERSATIONS_READ,
                        crate::admin_permissions::REPORTS_READ,
                    ]
                    .into_iter()
                    .map(|permission| crate::admin_roles::Override {
                        effect: crate::admin_roles::Effect::Allow,
                        permission: permission.into(),
                        expires_at: None,
                        note: None,
                        granted_by: "root@corp".into(),
                        granted_at: chrono::Utc::now().to_rfc3339(),
                    })
                    .collect(),
                ),
                ..Default::default()
            },
        )
        .unwrap();
        for path in [
            "/api/agents/secret/conversation",
            "/api/agents/secret/conversations",
            "/api/agents/secret/assets/t/c/blobs/ref",
            "/api/console/projects",
            "/api/console/reports",
        ] {
            let mut request = Request::builder()
                .uri(path)
                .header("cookie", format!("{}={session}", admin_accounts::SESSION_COOKIE))
                .body(Body::empty())
                .unwrap();
            request
                .extensions_mut()
                .insert(ConnectInfo(std::net::SocketAddr::from(([203, 0, 113, 9], 4444))));
            let response = crate::server::admin_routes(&state)
                .with_state(state.clone())
                .oneshot(request)
                .await
                .unwrap();
            if path.contains("/secret/") {
                // A project this launcher does not run serves nothing (ADR 0240).
                assert!(!response.status().is_success(), "{path}: {}", response.status());
            } else {
                assert_eq!(response.status(), StatusCode::OK, "{path}");
                let bytes = axum::body::to_bytes(response.into_body(), 10000).await.unwrap();
                let body = String::from_utf8(bytes.to_vec()).unwrap();
                assert!(body.contains("visible"), "{path}: {body}");
                assert!(!body.contains("secret"), "{path}: {body}");
            }
        }
    }

    /// One router shaped like the real one: a collection read with no project in its path, a
    /// project-scoped read, a project-scoped operate, and a launcher-wide govern route.
    fn role_app(state: AppState) -> Router {
        use crate::admin_permissions as perm;
        let need = |permission: &'static str| {
            axum::middleware::from_fn_with_state(permission, super::require_permission)
        };
        let ok = || get(|| async { "ok" });
        Router::new()
            .route("/api/overview", ok().layer(need(perm::PROJECTS_READ)))
            .route("/api/agents/{name}/logs", ok().layer(need(perm::LOGS_READ)))
            .route("/api/agents/{name}/start", ok().layer(need(perm::PROJECTS_OPERATE)))
            .route("/api/users", ok().layer(need(perm::CONSOLE_USERS_MANAGE)))
            .route_layer(axum::middleware::from_fn_with_state(state.clone(), super::require_admin))
            .with_state(state)
    }

    async fn call_role(state: AppState, session: &str, path: &str) -> StatusCode {
        let cookie = format!("{}={session}", admin_accounts::SESSION_COOKIE);
        let mut request =
            Request::builder().uri(path).header("cookie", &cookie).body(Body::empty()).unwrap();
        request
            .extensions_mut()
            .insert(ConnectInfo(std::net::SocketAddr::from(([203, 0, 113, 9], 4444))));
        role_app(state).oneshot(request).await.unwrap().status()
    }

    /// Give `subject` a set of overrides, the way `PUT /api/users/overrides` does.
    fn override_with(
        state: &AppState,
        subject: &str,
        overrides: Vec<crate::admin_roles::Override>,
    ) {
        let update =
            admin_accounts::AccountUpdate { overrides: Some(overrides), ..Default::default() };
        assert!(matches!(
            admin_accounts::update_account(&state.registry, subject, update).unwrap(),
            admin_accounts::WriteOutcome::Done(_)
        ));
    }

    fn entry(
        effect: crate::admin_roles::Effect,
        permission: &str,
        expires_at: Option<String>,
    ) -> crate::admin_roles::Override {
        crate::admin_roles::Override {
            effect,
            permission: permission.into(),
            expires_at,
            note: None,
            granted_by: "root@corp".into(),
            granted_at: chrono::Utc::now().to_rfc3339(),
        }
    }

    /// The seeded `viewer` role has to keep behaving exactly as the retired `Role::Viewer` tier
    /// did — this is the tier test, rewritten against permissions rather than an ordering.
    #[tokio::test]
    async fn a_viewer_reads_but_neither_operates_nor_governs() {
        let state = state();
        settled_account(&state, "root@corp", "admin");
        let session = settled_account(&state, "eve@corp", "viewer");

        assert_eq!(call_role(state.clone(), &session, "/api/overview").await, StatusCode::OK);
        assert_eq!(
            call_role(state.clone(), &session, "/api/agents/x/start").await,
            StatusCode::FORBIDDEN
        );
        assert_eq!(call_role(state, &session, "/api/users").await, StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn a_manager_operates_but_does_not_govern() {
        let state = state();
        settled_account(&state, "root@corp", "admin");
        let session = settled_account(&state, "val@corp", "manager");

        assert_eq!(call_role(state.clone(), &session, "/api/agents/x/start").await, StatusCode::OK);
        assert_eq!(call_role(state, &session, "/api/users").await, StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn an_admin_governs() {
        let state = state();
        let session = settled_account(&state, "root@corp", "admin");

        assert_eq!(call_role(state, &session, "/api/users").await, StatusCode::OK);
    }

    /// "For one week" is enforced by the launcher, not by a reminder: the same session that
    /// reached the route a moment ago is refused once the override lapses, with nothing swept and
    /// nobody signed out.
    #[tokio::test]
    async fn an_override_stops_granting_the_moment_it_expires() {
        use crate::admin_roles::Effect;
        let state = state();
        settled_account(&state, "root@corp", "admin");
        let session = settled_account(&state, "temp@corp", "viewer");
        let permission = crate::admin_permissions::PROJECTS_OPERATE;

        let ahead = (chrono::Utc::now() + chrono::Duration::hours(1))
            .to_rfc3339_opts(chrono::SecondsFormat::Secs, true);
        override_with(&state, "temp@corp", vec![entry(Effect::Allow, permission, Some(ahead))]);
        assert_eq!(
            call_role(state.clone(), &session, "/api/agents/travel/start").await,
            StatusCode::OK
        );

        let behind = (chrono::Utc::now() - chrono::Duration::seconds(1))
            .to_rfc3339_opts(chrono::SecondsFormat::Secs, true);
        override_with(&state, "temp@corp", vec![entry(Effect::Allow, permission, Some(behind))]);
        assert_eq!(
            call_role(state, &session, "/api/agents/travel/start").await,
            StatusCode::FORBIDDEN
        );
    }

    /// A role built the way an operator would: one permission.
    fn scoped_role(state: &AppState, id: &str, permission: &str) {
        let now = chrono::Utc::now().to_rfc3339();
        let role = crate::admin_roles::RoleRow {
            id: id.into(),
            display_name: id.into(),
            description: String::new(),
            grants: vec![crate::admin_roles::Grant { permission: permission.into() }],
            built_in: false,
            edited: false,
            created_at: now.clone(),
            updated_at: now,
        };
        assert!(matches!(
            crate::admin_roles::create_role(&state.registry, &role).unwrap(),
            crate::admin_roles::RoleOutcome::Done(_)
        ));
    }

    /// A collection route has no project to check against, and refusing it would lock a
    /// project-scoped person out of the console entirely — they would have no page from which to
    /// reach the one project they can read.
    #[tokio::test]
    async fn a_collection_route_admits_someone_who_holds_the_permission_only_somewhere() {
        let state = state();
        settled_account(&state, "root@corp", "admin");
        scoped_role(&state, "travel-only", crate::admin_permissions::PROJECTS_READ);
        let session = settled_account(&state, "scout@corp", "travel-only");

        assert_eq!(call_role(state.clone(), &session, "/api/overview").await, StatusCode::OK);
        // And the scope still bites on the routes that do name a project.
        assert_eq!(
            call_role(state, &session, "/api/agents/trip-concierge/logs").await,
            StatusCode::FORBIDDEN
        );
    }

    /// An unscoped deny beats a scoped allow: "not this permission, anywhere" is the broader
    /// statement, and a revocation that a narrower grant could undo would not be one.
    #[tokio::test]
    async fn a_launcher_wide_deny_beats_a_project_scoped_allow() {
        use crate::admin_roles::Effect;
        let state = state();
        settled_account(&state, "root@corp", "admin");
        let session = settled_account(&state, "scout@corp", "viewer");
        override_with(
            &state,
            "scout@corp",
            vec![
                entry(Effect::Allow, crate::admin_permissions::LOGS_READ, None),
                entry(Effect::Deny, crate::admin_permissions::LOGS_READ, None),
            ],
        );
        assert_eq!(
            call_role(state, &session, "/api/agents/travel/logs").await,
            StatusCode::FORBIDDEN
        );
    }

    /// An account pointing at a role this launcher no longer holds reaches nothing. The state
    /// `delete_role` refuses to create, asserted here because it is the direction the gate must
    /// fail in if it ever arises.
    #[tokio::test]
    async fn an_account_whose_role_is_gone_reaches_nothing() {
        let state = state();
        settled_account(&state, "root@corp", "admin");
        let session = settled_account(&state, "ghost@corp", "viewer");
        // Written straight past the API, which would refuse the role id — the point is what the
        // gate does with a row in this shape, not how one could be created.
        let mut account =
            admin_accounts::get_account(&state.registry, "ghost@corp").unwrap().unwrap();
        account.role = "retired".into();
        let txn = state.registry.database().begin_write().unwrap();
        {
            let mut accounts = admin_accounts::open_accounts(&txn).unwrap();
            accounts
                .insert("ghost@corp", serde_json::to_string(&account).unwrap().as_str())
                .unwrap();
        }
        txn.commit().unwrap();

        assert_eq!(
            call_role(state.clone(), &session, "/api/overview").await,
            StatusCode::FORBIDDEN
        );
        assert_eq!(
            call_role(state, &session, "/api/agents/travel/logs").await,
            StatusCode::FORBIDDEN
        );
    }

    /// ADR 0070: the credential is an ambient cookie on an origin agents share, so a
    /// browser-stamped cross-site write is a forgery whatever cookie rides along. Absent headers
    /// pass — that is the CLI and curl.
    #[tokio::test]
    async fn a_cross_site_browser_write_is_refused_and_a_headerless_one_is_not() {
        let state = state();
        let session = settled_account(&state, "ada@corp", "admin");
        let cookie = format!("{}={session}", admin_accounts::SESSION_COOKIE);
        let app = Router::new()
            .route("/api/password", axum::routing::post(|| async { "ok" }))
            .layer(axum::middleware::from_fn_with_state(state.clone(), super::require_admin))
            .with_state(state);

        let call = |headers: Vec<(&'static str, &'static str)>| {
            let app = app.clone();
            let cookie = cookie.clone();
            async move {
                let mut builder = Request::builder()
                    .method("POST")
                    .uri("/api/password")
                    .header("cookie", &cookie);
                for (name, value) in headers {
                    builder = builder.header(name, value);
                }
                let mut request = builder.body(Body::empty()).unwrap();
                request
                    .extensions_mut()
                    .insert(ConnectInfo(std::net::SocketAddr::from(([203, 0, 113, 9], 4444))));
                app.oneshot(request).await.unwrap().status()
            }
        };

        // A browser on another site: refused before the cookie is even consulted.
        assert_eq!(call(vec![("sec-fetch-site", "cross-site")]).await, StatusCode::FORBIDDEN);
        assert_eq!(
            call(vec![("origin", "https://evil.example"), ("host", "launcher.example")]).await,
            StatusCode::FORBIDDEN
        );
        // The launcher's own console, and a headerless CLI call, both pass.
        assert_eq!(call(vec![("sec-fetch-site", "same-origin")]).await, StatusCode::OK);
        assert_eq!(call(vec![]).await, StatusCode::OK);
    }

    /// An honest `Sec-Fetch-Site: same-origin` must end the check even
    /// when the edge rewrote Host — that rewrite is the mainline remote topology, and the first
    /// cut 403'd every console write on it.
    #[tokio::test]
    async fn same_origin_wins_even_when_the_edge_rewrote_host() {
        let mut headers = HeaderMap::new();
        headers.insert("sec-fetch-site", "same-origin".parse().unwrap());
        headers.insert("origin", "https://ragbits.example.com".parse().unwrap());
        headers.insert("host", "launcher:8000".parse().unwrap());

        assert!(!cross_site_forgery(&headers, Some("https://ragbits.example.com")));

        // Without Sec-Fetch, the Origin fallback compares against public_url — the origin the
        // deployment says browsers use — so the rewritten Host still cannot break it.
        let mut old_browser = HeaderMap::new();
        old_browser.insert("origin", "https://ragbits.example.com".parse().unwrap());
        old_browser.insert("host", "launcher:8000".parse().unwrap());
        assert!(!cross_site_forgery(&old_browser, Some("https://ragbits.example.com")));
        // And a genuinely foreign origin is still refused, port spellings included.
        old_browser.insert("origin", "https://evil.example:443".parse().unwrap());
        assert!(cross_site_forgery(&old_browser, Some("https://ragbits.example.com")));
    }

    /// The same-host edge proxies from 127.0.0.1, so a loopback peer must
    /// reach the plugin when one is configured — the first cut 401'd it before the plugin ran,
    /// which with no seed left that deployment with no way in at all.
    #[tokio::test]
    async fn a_loopback_peer_reaches_the_edge_plugin_when_one_is_configured() {
        let mut state = state();
        // The same-host shape: the proxy is on the box, so loopback is the trusted range.
        if let Some(auth) = state.admin_auth.as_mut() {
            auth.trusted_proxies = vec!["127.0.0.0/8".parse().unwrap()];
        }

        assert_eq!(
            call(state.clone(), [127, 0, 0, 1], &[("x-user", "ada@corp"), ("x-roles", "admin")])
                .await,
            StatusCode::OK
        );
        // Without the headers the plugin refuses — loopback alone still buys nothing.
        assert_eq!(call(state, [127, 0, 0, 1], &[]).await, StatusCode::UNAUTHORIZED);
    }

    /// Two cookies of one name is the forcing shape an agent's
    /// longer-path Set-Cookie produces — a 400, never a pick between them.
    #[tokio::test]
    async fn two_session_cookies_are_refused_not_resolved() {
        let state = state();
        let real = settled_account(&state, "ada@corp", "admin");
        let forced = settled_account(&state, "mallory@corp", "viewer");
        let cookie =
            format!("{name}={forced}; {name}={real}", name = admin_accounts::SESSION_COOKIE);

        assert_eq!(
            call(state, [127, 0, 0, 1], &[("cookie", &cookie)]).await,
            StatusCode::BAD_REQUEST
        );
    }

    /// A must-change session must not outrank break-glass — `ragbits revoke`
    /// with a freshly-seeded CLI session used to get a 409 where no session at all succeeded.
    #[tokio::test]
    async fn a_must_change_session_still_reaches_the_revocation_routes() {
        let state = state();
        let hash = admin_accounts::hash_password_blocking("a fine password").unwrap();
        admin_accounts::create_account(
            &state.registry,
            &account("ada@corp", "admin"),
            Some((&hash, true)), // must_change_password
        )
        .unwrap();
        let session = admin_accounts::new_session(
            &state.registry,
            "ada@corp",
            admin_accounts::SessionOrigin::Password,
            crate::config::DEFAULT_SESSION_TTL,
        )
        .unwrap();
        let cookie = format!("{}={session}", admin_accounts::SESSION_COOKIE);

        assert_eq!(
            call_revocations(state, [127, 0, 0, 1], &[("cookie", &cookie)]).await,
            StatusCode::OK
        );
    }

    /// "Her session leaked — reset her password" must actually end the
    /// leaked session, not leave it live for the rest of its TTL.
    #[tokio::test]
    async fn a_password_reset_ends_the_subjects_live_sessions() {
        let state = state();
        let session = settled_account(&state, "ada@corp", "admin");
        let cookie = format!("{}={session}", admin_accounts::SESSION_COOKIE);
        assert_eq!(
            call(state.clone(), [127, 0, 0, 1], &[("cookie", &cookie)]).await,
            StatusCode::OK
        );

        let hash = admin_accounts::hash_password_blocking("a brand new password").unwrap();
        admin_accounts::set_password(&state.registry, "ada@corp", &hash, true).unwrap();

        assert_eq!(
            call(state, [127, 0, 0, 1], &[("cookie", &cookie)]).await,
            StatusCode::UNAUTHORIZED
        );
    }

    // --- the break-glass routes, unchanged (ADR 0036) ------------------------------------------

    /// The real revocation route behind the real middleware, called from `peer`.
    async fn call_revocations(
        state: AppState,
        peer: [u8; 4],
        headers: &[(&str, &str)],
    ) -> StatusCode {
        let app = Router::new()
            .route("/api/revocations", get(crate::admin::revocations))
            .layer(axum::middleware::from_fn_with_state(state.clone(), super::require_admin))
            .with_state(state);
        let mut builder = Request::builder().uri("/api/revocations");
        for (name, value) in headers {
            builder = builder.header(*name, *value);
        }
        let mut request = builder.body(Body::empty()).unwrap();
        request.extensions_mut().insert(ConnectInfo(std::net::SocketAddr::from((peer, 4444))));
        app.oneshot(request).await.unwrap().status()
    }

    /// The break-glass control must not be reachable by *claiming* to be local.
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

    /// The one place a connection still speaks: break-glass. An ordinary loopback request is
    /// refused, but the revocation routes admit a bare loopback caller — ADR 0036 gates them on
    /// host access, and a running launcher holds the registry's exclusive lock, so a password
    /// demand here would strand a lost credential mid-incident.
    #[tokio::test]
    async fn revocation_is_the_only_route_a_bare_loopback_caller_reaches() {
        let state = state();
        let session = settled_account(&state, "ada@corp", "admin");
        let cookie = format!("{}={session}", admin_accounts::SESSION_COOKIE);

        // Everything else refuses…
        assert_eq!(call(state.clone(), [127, 0, 0, 1], &[]).await, StatusCode::UNAUTHORIZED);
        // …the break-glass routes do not…
        assert_eq!(call_revocations(state.clone(), [127, 0, 0, 1], &[]).await, StatusCode::OK);
        // …and a signed-in loopback session reaches them too, its request still carrying the
        // stamp that no header can produce.
        assert_eq!(
            call_revocations(state, [127, 0, 0, 1], &[("cookie", &cookie)]).await,
            StatusCode::OK
        );
    }

    /// The break-glass door is for a shell on the host, not for a page. A browser stamps
    /// `Sec-Fetch-Site` on every request it makes, so any request carrying that header — same-site
    /// included — is refused the bare-loopback shortcut and has to authenticate like anything else.
    /// Without this, a page on a loopback-bound launcher (an agent's own UI, or a link the operator
    /// followed) could revoke every account with one unauthenticated fetch.
    #[tokio::test]
    async fn a_browser_never_walks_through_the_break_glass_door() {
        let state = state();

        // curl, `ragbits revoke`, a shell on the box: no Sec-Fetch, so the door opens.
        assert_eq!(call_revocations(state.clone(), [127, 0, 0, 1], &[]).await, StatusCode::OK);
        // A page's fetch — even one the browser itself calls same-origin — does not.
        assert_eq!(
            call_revocations(state.clone(), [127, 0, 0, 1], &[("sec-fetch-site", "same-origin")])
                .await,
            StatusCode::UNAUTHORIZED
        );
        assert_eq!(
            call_revocations(state, [127, 0, 0, 1], &[("sec-fetch-site", "cross-site")]).await,
            StatusCode::UNAUTHORIZED
        );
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

    /// Background workflow runs add two relays: polling a run is a read, cancelling one is a run.
    /// Each passes its own gate (404: the test registry holds no project) and no other.
    #[tokio::test]
    async fn workflow_run_status_and_cancel_routes_enforce_read_run_and_project() {
        let state = state();
        settled_account(&state, "root@corp", "admin");
        scoped_role(&state, "wf-reader", crate::admin_permissions::WORKFLOWS_READ);
        scoped_role(&state, "wf-runner", crate::admin_permissions::WORKFLOWS_RUN);
        let reader = settled_account(&state, "reader@corp", "wf-reader");
        let runner = settled_account(&state, "runner@corp", "wf-runner");
        let run = "/api/agents/visible/workflows/job/runs/0123abcd";
        let cancel = "/api/agents/visible/workflows/job/runs/0123abcd/cancel";
        for (session, method, path, expected) in [
            (&reader, "GET", run, StatusCode::NOT_FOUND),
            (
                &reader,
                "GET",
                "/api/agents/secret/workflows/job/runs/0123abcd",
                StatusCode::NOT_FOUND,
            ),
            (&reader, "POST", cancel, StatusCode::FORBIDDEN),
            (&runner, "POST", cancel, StatusCode::NOT_FOUND),
            (&runner, "GET", run, StatusCode::FORBIDDEN),
            (
                &runner,
                "POST",
                "/api/agents/visible/workflows/job/runs/a%2Fb/cancel",
                StatusCode::UNPROCESSABLE_ENTITY,
            ),
        ] {
            let mut request = Request::builder()
                .method(method)
                .uri(path)
                .header("cookie", format!("{}={session}", admin_accounts::SESSION_COOKIE))
                .body(Body::empty())
                .unwrap();
            request
                .extensions_mut()
                .insert(ConnectInfo(std::net::SocketAddr::from(([203, 0, 113, 9], 4444))));
            let response = crate::server::admin_routes(&state)
                .with_state(state.clone())
                .oneshot(request)
                .await
                .unwrap();
            assert_eq!(response.status(), expected, "{method} {path}");
        }
    }

    #[tokio::test]
    async fn vector_routes_enforce_permissions_project_and_query_bounds() {
        let state = state();
        settled_account(&state, "root@corp", "admin");
        scoped_role(&state, "vector-reader", crate::admin_permissions::VECTOR_STORE_READ);
        scoped_role(&state, "vector-manager", crate::admin_permissions::VECTOR_STORE_MANAGE);
        let reader = settled_account(&state, "reader@corp", "vector-reader");
        let manager = settled_account(&state, "manager@corp", "vector-manager");
        let base = "/api/agents/visible/vector-store";
        let index = format!("{base}/indexes?tenant=acme");
        let records = format!("{base}/indexes/docs/records?tenant=acme");
        let search = format!("{base}/indexes/docs/search?tenant=acme");
        let delete = format!("{base}/indexes/docs?tenant=acme");
        let record = format!("{base}/indexes/docs/records/one?tenant=acme");
        let secret = "/api/agents/secret/vector-store";
        for (session, method, path, expected) in [
            (&reader, "GET", base, StatusCode::NOT_FOUND),
            (&reader, "GET", index.as_str(), StatusCode::NOT_FOUND),
            (&reader, "GET", records.as_str(), StatusCode::NOT_FOUND),
            (&reader, "POST", search.as_str(), StatusCode::NOT_FOUND),
            (&reader, "GET", secret, StatusCode::NOT_FOUND),
            (&reader, "POST", index.as_str(), StatusCode::FORBIDDEN),
            (&reader, "PUT", records.as_str(), StatusCode::FORBIDDEN),
            (&reader, "DELETE", delete.as_str(), StatusCode::FORBIDDEN),
            (&reader, "DELETE", record.as_str(), StatusCode::FORBIDDEN),
            (&manager, "GET", base, StatusCode::FORBIDDEN),
            (&manager, "POST", search.as_str(), StatusCode::FORBIDDEN),
            (&manager, "POST", index.as_str(), StatusCode::NOT_FOUND),
            (&manager, "PUT", records.as_str(), StatusCode::NOT_FOUND),
            (&manager, "DELETE", delete.as_str(), StatusCode::NOT_FOUND),
            (&manager, "DELETE", record.as_str(), StatusCode::NOT_FOUND),
        ] {
            let mut request = Request::builder()
                .method(method)
                .uri(path)
                .header("cookie", format!("{}={session}", admin_accounts::SESSION_COOKIE))
                .header("content-type", "application/json")
                .body(Body::from("{}"))
                .unwrap();
            request
                .extensions_mut()
                .insert(ConnectInfo(std::net::SocketAddr::from(([203, 0, 113, 9], 4444))));
            let response = crate::server::admin_routes(&state)
                .with_state(state.clone())
                .oneshot(request)
                .await
                .unwrap();
            assert_eq!(response.status(), expected, "{method} {path}");
        }
        for suffix in [
            "/indexes?tenant=acme&limit=5",
            "/indexes/docs/records?tenant=acme&limit=101",
            "/indexes/docs/records?tenant=acme&limit=0",
            "/indexes/a%2Fb/records?tenant=acme",
            "/indexes/docs/records?tenant=",
        ] {
            let mut request = Request::builder()
                .uri(format!("{base}{suffix}"))
                .header("cookie", format!("{}={reader}", admin_accounts::SESSION_COOKIE))
                .body(Body::empty())
                .unwrap();
            request
                .extensions_mut()
                .insert(ConnectInfo(std::net::SocketAddr::from(([203, 0, 113, 9], 4444))));
            let response = crate::server::admin_routes(&state)
                .with_state(state.clone())
                .oneshot(request)
                .await
                .unwrap();
            assert_eq!(response.status(), StatusCode::UNPROCESSABLE_ENTITY, "{suffix}");
        }
    }

    /// Simulations: every read passes `simulations.read`, starting and cancelling pass
    /// `simulations.run`, neither implies the other, and both are narrowed to the project in the
    /// path. A call that clears its gate and the launcher's shape checks reaches the relay, which
    /// answers 404 because the test registry holds no project; a shape refusal answers before it.
    #[tokio::test]
    async fn simulation_routes_enforce_read_run_project_and_shape() {
        let state = state();
        settled_account(&state, "root@corp", "admin");
        scoped_role(&state, "sim-reader", crate::admin_permissions::SIMULATIONS_READ);
        scoped_role(&state, "sim-runner", crate::admin_permissions::SIMULATIONS_RUN);
        let reader = settled_account(&state, "reader@corp", "sim-reader");
        let runner = settled_account(&state, "runner@corp", "sim-runner");

        let base = "/api/agents/visible/simulations";
        let runs = "/api/agents/visible/simulations/runs";
        let run = "/api/agents/visible/simulations/runs/0123456789abcdef0123456789abcdef";
        let cancel = "/api/agents/visible/simulations/runs/0123456789abcdef0123456789abcdef/cancel";
        let body = serde_json::json!({
            "target_id": "echo",
            "scenario": {"name": "s", "persona": "p", "tasks": [{"goal": "g", "expected": "e"}]},
            "max_turns": 3,
        })
        .to_string();
        let mut with_key: serde_json::Value = serde_json::from_str(&body).unwrap();
        with_key["api_key"] = "sk-secret".into();
        let with_key = with_key.to_string();
        let mut too_many_turns: serde_json::Value = serde_json::from_str(&body).unwrap();
        too_many_turns["max_turns"] = 31.into();
        let too_many_turns = too_many_turns.to_string();
        let oversized = format!(
            r#"{{"target_id":"echo","scenario":{{"name":"s","persona":"{}","tasks":[]}},"max_turns":1}}"#,
            "x".repeat(crate::admin::SIMULATION_BODY_LIMIT)
        );

        let secret_base = "/api/agents/secret/simulations";
        let secret_runs = "/api/agents/secret/simulations/runs";
        let limit = |value: &str| format!("{runs}?{value}");
        let (limit_20, limit_0, limit_101, url_query) =
            (limit("limit=20"), limit("limit=0"), limit("limit=101"), limit("url=http://x"));
        let unrouted = "/api/agents/visible/simulations/anything";
        let (body, with_key, too_many_turns, oversized) =
            (body.as_str(), with_key.as_str(), too_many_turns.as_str(), oversized.as_str());
        let (limit_20, limit_0, limit_101, url_query) =
            (limit_20.as_str(), limit_0.as_str(), limit_101.as_str(), url_query.as_str());

        let cases: Vec<(&String, &str, &str, &str, StatusCode)> = vec![
            // Reads: the reader reaches them, for its own project only.
            (&reader, "GET", base, "", StatusCode::NOT_FOUND),
            (&reader, "GET", runs, "", StatusCode::NOT_FOUND),
            (&reader, "GET", limit_20, "", StatusCode::NOT_FOUND),
            (&reader, "GET", run, "", StatusCode::NOT_FOUND),
            (&reader, "GET", secret_base, "", StatusCode::NOT_FOUND),
            (&reader, "GET", secret_runs, "", StatusCode::NOT_FOUND),
            // …and no mutation.
            (&reader, "POST", runs, body, StatusCode::FORBIDDEN),
            (&reader, "POST", cancel, "", StatusCode::FORBIDDEN),
            // Run permission: mutations only, for its own project only.
            (&runner, "POST", runs, body, StatusCode::NOT_FOUND),
            (&runner, "POST", cancel, "", StatusCode::NOT_FOUND),
            (&runner, "GET", base, "", StatusCode::FORBIDDEN),
            (&runner, "GET", run, "", StatusCode::FORBIDDEN),
            (&runner, "POST", secret_runs, body, StatusCode::NOT_FOUND),
            // Shape: refused by the launcher before anything is signed.
            (&runner, "POST", runs, with_key, StatusCode::UNPROCESSABLE_ENTITY),
            (&runner, "POST", runs, too_many_turns, StatusCode::UNPROCESSABLE_ENTITY),
            (&runner, "POST", runs, "not json", StatusCode::BAD_REQUEST),
            (&runner, "POST", runs, oversized, StatusCode::PAYLOAD_TOO_LARGE),
            (
                &runner,
                "POST",
                "/api/agents/visible/simulations/runs/0123abcd/cancel",
                "",
                StatusCode::UNPROCESSABLE_ENTITY,
            ),
            (
                &runner,
                "POST",
                "/api/agents/visible/simulations/runs/a%2Fb/cancel",
                "",
                StatusCode::UNPROCESSABLE_ENTITY,
            ),
            (
                &reader,
                "GET",
                "/api/agents/visible/simulations/runs/0123456789ABCDEF0123456789ABCDEF",
                "",
                StatusCode::UNPROCESSABLE_ENTITY,
            ),
            (&reader, "GET", limit_0, "", StatusCode::UNPROCESSABLE_ENTITY),
            (&reader, "GET", limit_101, "", StatusCode::UNPROCESSABLE_ENTITY),
            (&reader, "GET", url_query, "", StatusCode::BAD_REQUEST),
            // Fixed routes only: nothing beneath them is relayed generically.
            (&reader, "GET", unrouted, "", StatusCode::NOT_FOUND),
            (&runner, "DELETE", run, "", StatusCode::METHOD_NOT_ALLOWED),
        ];
        for (session, method, path, payload, expected) in cases {
            let mut request = Request::builder()
                .method(method)
                .uri(path)
                .header("cookie", format!("{}={session}", admin_accounts::SESSION_COOKIE))
                .header("content-type", "application/json")
                .body(Body::from(payload.to_owned()))
                .unwrap();
            request
                .extensions_mut()
                .insert(ConnectInfo(std::net::SocketAddr::from(([203, 0, 113, 9], 4444))));
            let response = crate::server::admin_routes(&state)
                .with_state(state.clone())
                .oneshot(request)
                .await
                .unwrap();
            assert_eq!(response.status(), expected, "{method} {path}");
            if expected == StatusCode::NOT_FOUND && path != unrouted {
                assert_eq!(response.headers().get("cache-control").unwrap(), "no-store");
            }
        }
    }

    #[tokio::test]
    async fn evaluation_routes_require_content_and_operation_permissions() {
        let state = state();
        let admin = settled_account(&state, "root@corp", "admin");
        scoped_role(&state, "eval-only", "admin:evaluations:*");
        scoped_role(&state, "content-only", "admin:conversations:read");
        let eval_only = settled_account(&state, "eval@corp", "eval-only");
        let content_only = settled_account(&state, "content@corp", "content-only");
        let base = "/api/agents/visible/evaluations";
        let definition = r#"{"name":"Quality","filters":{"sample_percent":25},"metrics":[{"id":"count","metric":"message_count","minimum":2}],"online":true}"#;
        let start = r#"{"definition_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}"#;
        let routes = [
            ("GET", "", ""),
            ("GET", "/definitions", ""),
            ("POST", "/definitions", definition),
            ("PUT", "/definitions/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", definition),
            ("GET", "/runs", ""),
            ("POST", "/runs", start),
            ("GET", "/runs/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", ""),
            ("POST", "/runs/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/cancel", ""),
        ];
        for (session, expected) in [
            (&eval_only, StatusCode::FORBIDDEN),
            (&content_only, StatusCode::FORBIDDEN),
            (&admin, StatusCode::NOT_FOUND),
        ] {
            let cookie = format!("{}={session}", admin_accounts::SESSION_COOKIE);
            for (method, suffix, body) in routes {
                let (status, _) = console_call(
                    &state,
                    method,
                    &format!("{base}{suffix}"),
                    &[("cookie", &cookie), ("content-type", "application/json")],
                    [203, 0, 113, 9],
                    body,
                )
                .await;
                assert_eq!(status, expected, "{method} {suffix}");
            }
        }
        let cookie = format!("{}={admin}", admin_accounts::SESSION_COOKIE);
        for (path, body) in [
            ("/definitions", r#"{"name":"x","metrics":[],"api_key":"secret"}"#),
            (
                "/definitions",
                r#"{"name":"x","filters":{"url":"https://example.com"},"metrics":[]}"#,
            ),
            ("/runs", r#"{"definition_id":"../escape"}"#),
        ] {
            let (status, _) = console_call(
                &state,
                "POST",
                &format!("{base}{path}"),
                &[("cookie", &cookie), ("content-type", "application/json")],
                [203, 0, 113, 9],
                body,
            )
            .await;
            assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY);
        }
    }

    #[tokio::test]
    async fn evaluations_obey_deployment_conversation_withholding() {
        let state = withholding_state(true).await;
        let session = settled_account(&state, "root@corp", "admin");
        let cookie = format!("{}={session}", admin_accounts::SESSION_COOKIE);
        for path in ["", "/definitions", "/runs", "/runs/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"] {
            let (status, _) = console_call(
                &state,
                "GET",
                &format!("/api/agents/visible/evaluations{path}"),
                &[("cookie", &cookie)],
                [203, 0, 113, 9],
                "",
            )
            .await;
            assert_eq!(status, StatusCode::FORBIDDEN);
        }
    }

    #[tokio::test]
    async fn experiment_routes_split_read_and_manage_without_conversation_access() {
        let state = state();
        let admin = settled_account(&state, "root@corp", "admin");
        scoped_role(&state, "exp-reader", crate::admin_permissions::EXPERIMENTS_READ);
        scoped_role(&state, "exp-manager", crate::admin_permissions::EXPERIMENTS_MANAGE);
        scoped_role(&state, "content-only", "admin:conversations:read");
        let reader = settled_account(&state, "reader@corp", "exp-reader");
        let manager = settled_account(&state, "manager@corp", "exp-manager");
        let content_only = settled_account(&state, "content@corp", "content-only");
        let base = "/api/agents/visible/experiments";
        let id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
        let experiment = r#"{"name":"Tone","agent":"support","status":"draft","variants":[{"id":"control","agent":"support","weight":50},{"id":"warm","agent":"support_warm","weight":50}],"segment":{"users":["u1"],"members":{"u2":"warm"},"roles":["beta"],"user_properties":{"plan":"pro"},"traffic_percent":25}}"#;
        let reads = [("GET", String::new(), ""), ("GET", format!("/{id}/summary"), "")];
        let writes = [
            ("POST", String::new(), experiment),
            ("PUT", format!("/{id}"), experiment),
            ("DELETE", format!("/{id}"), ""),
        ];
        // No project instance is running, so a request the gate lets through ends at 404.
        for (session, read, write) in [
            (&reader, StatusCode::NOT_FOUND, StatusCode::FORBIDDEN),
            (&manager, StatusCode::FORBIDDEN, StatusCode::NOT_FOUND),
            (&content_only, StatusCode::FORBIDDEN, StatusCode::FORBIDDEN),
            (&admin, StatusCode::NOT_FOUND, StatusCode::NOT_FOUND),
        ] {
            let cookie = format!("{}={session}", admin_accounts::SESSION_COOKIE);
            for ((method, suffix, body), expected) in reads
                .iter()
                .map(|route| (route, read))
                .chain(writes.iter().map(|route| (route, write)))
            {
                let (status, _) = console_call(
                    &state,
                    method,
                    &format!("{base}{suffix}"),
                    &[("cookie", &cookie), ("content-type", "application/json")],
                    [203, 0, 113, 9],
                    body,
                )
                .await;
                assert_eq!(status, expected, "{method} {suffix}");
            }
        }
        let cookie = format!("{}={admin}", admin_accounts::SESSION_COOKIE);
        let variants = r#"[{"id":"a","agent":"x","weight":1},{"id":"b","agent":"y","weight":1}]"#;
        for (method, path, body) in [
            ("PUT", "/../escape".to_string(), experiment.to_string()),
            ("GET", "/ABC/summary".to_string(), String::new()),
            ("DELETE", "/not-hex".to_string(), String::new()),
            (
                "POST",
                String::new(),
                format!(r#"{{"name":"x","agent":"x","status":"draft","variants":{variants},"api_key":"secret"}}"#),
            ),
            (
                "POST",
                String::new(),
                format!(r#"{{"name":"x","agent":"x","status":"paused","variants":{variants}}}"#),
            ),
            (
                "POST",
                String::new(),
                r#"{"name":"x","agent":"x","status":"draft","variants":[{"id":"a","agent":"x","weight":1}]}"#.to_string(),
            ),
            (
                "POST",
                String::new(),
                r#"{"name":"x","agent":"x","status":"draft","variants":[{"id":"a","agent":"x","weight":1},{"id":"a","agent":"y","weight":1}]}"#.to_string(),
            ),
            (
                "POST",
                String::new(),
                format!(r#"{{"name":"x","agent":"x","status":"draft","variants":{variants},"segment":{{"members":{{"u":"c"}}}}}}"#),
            ),
            (
                "POST",
                String::new(),
                format!(r#"{{"name":"x","agent":"x","status":"draft","variants":{variants},"segment":{{"traffic_percent":101}}}}"#),
            ),
            (
                "POST",
                String::new(),
                format!(r#"{{"name":"x","agent":"x","status":"draft","variants":{variants},"segment":{{"user_properties":{{"a":{{"b":1}}}}}}}}"#),
            ),
        ] {
            let (status, _) = console_call(
                &state,
                method,
                &format!("{base}{path}"),
                &[("cookie", &cookie), ("content-type", "application/json")],
                [203, 0, 113, 9],
                &body,
            )
            .await;
            // A path that cannot be an experiment id is either unrouted or refused, never relayed.
            assert!(
                matches!(status, StatusCode::UNPROCESSABLE_ENTITY | StatusCode::NOT_FOUND)
                    && (status == StatusCode::UNPROCESSABLE_ENTITY || path.contains("..")),
                "{method} {path} {body}: {status}"
            );
        }
    }

    #[tokio::test]
    async fn pet_routes_enforce_scopes_project_and_operator_provenance() {
        let state = state();
        settled_account(&state, "root@corp", "admin");
        scoped_role(&state, "pet-reader", crate::admin_permissions::PETS_READ);
        scoped_role(&state, "pet-manager", crate::admin_permissions::PETS_MANAGE);
        let reader = settled_account(&state, "reader@corp", "pet-reader");
        let manager = settled_account(&state, "manager@corp", "pet-manager");
        let body = r#"{"user_id":"alice","pet_id":"whale","access":"grant"}"#;
        let forged = r#"{"user_id":"alice","pet_id":"whale","access":"grant","invoked_by":"root"}"#;
        for (session, method, path, payload, expected) in [
            (&reader, "GET", "/api/agents/visible/pets", "", StatusCode::NOT_FOUND),
            (&reader, "GET", "/api/agents/secret/pets", "", StatusCode::NOT_FOUND),
            (&reader, "POST", "/api/agents/visible/pets/access", body, StatusCode::FORBIDDEN),
            (&manager, "POST", "/api/agents/visible/pets/access", body, StatusCode::NOT_FOUND),
            (&manager, "GET", "/api/agents/visible/pets", "", StatusCode::FORBIDDEN),
            (&manager, "POST", "/api/agents/secret/pets/access", body, StatusCode::NOT_FOUND),
            (
                &manager,
                "POST",
                "/api/agents/visible/pets/access",
                forged,
                StatusCode::UNPROCESSABLE_ENTITY,
            ),
        ] {
            let mut request = Request::builder()
                .method(method)
                .uri(path)
                .header("cookie", format!("{}={session}", admin_accounts::SESSION_COOKIE))
                .header("content-type", "application/json")
                .body(Body::from(payload.to_owned()))
                .unwrap();
            request
                .extensions_mut()
                .insert(ConnectInfo(std::net::SocketAddr::from(([203, 0, 113, 9], 4444))));
            let response = crate::server::admin_routes(&state)
                .with_state(state.clone())
                .oneshot(request)
                .await
                .unwrap();
            assert_eq!(response.status(), expected, "{method} {path}");
        }
    }

    /// Tools (ADR 0169): listing passes `tools.read`, calling passes `tools.run`, neither implies
    /// the other, both are narrowed to the project in the path, and a call is shape-checked — its
    /// tool name, and a body carrying only arguments — before anything is signed.
    #[tokio::test]
    async fn tool_routes_enforce_read_run_project_and_shape() {
        let state = state();
        settled_account(&state, "root@corp", "admin");
        scoped_role(&state, "tool-reader", crate::admin_permissions::TOOLS_READ);
        scoped_role(&state, "tool-runner", crate::admin_permissions::TOOLS_RUN);
        let reader = settled_account(&state, "reader@corp", "tool-reader");
        let runner = settled_account(&state, "runner@corp", "tool-runner");

        let list = "/api/agents/visible/tools";
        let call = "/api/agents/visible/tools/search_drive/call";
        let body = r#"{"arguments":{"query":"q"}}"#;
        let stamped = r#"{"arguments":{},"invoked_by":"mallory"}"#;
        let oversized = format!(
            r#"{{"arguments":{{"query":"{}"}}}}"#,
            "x".repeat(crate::admin::TOOL_CALL_BODY_LIMIT)
        );
        let cases: Vec<(&String, &str, &str, &str, StatusCode)> = vec![
            (&reader, "GET", list, "", StatusCode::NOT_FOUND),
            (&reader, "GET", "/api/agents/secret/tools", "", StatusCode::NOT_FOUND),
            (&reader, "POST", call, body, StatusCode::FORBIDDEN),
            (&runner, "POST", call, body, StatusCode::NOT_FOUND),
            (&runner, "POST", call, "{}", StatusCode::NOT_FOUND),
            (&runner, "GET", list, "", StatusCode::FORBIDDEN),
            (
                &runner,
                "POST",
                "/api/agents/secret/tools/search_drive/call",
                body,
                StatusCode::NOT_FOUND,
            ),
            (
                &runner,
                "POST",
                "/api/agents/visible/tools/a.b/call",
                body,
                StatusCode::UNPROCESSABLE_ENTITY,
            ),
            (&runner, "POST", call, stamped, StatusCode::UNPROCESSABLE_ENTITY),
            (&runner, "POST", call, &oversized, StatusCode::PAYLOAD_TOO_LARGE),
            (&runner, "GET", call, "", StatusCode::METHOD_NOT_ALLOWED),
        ];
        for (session, method, path, payload, expected) in cases {
            let mut request = Request::builder()
                .method(method)
                .uri(path)
                .header("cookie", format!("{}={session}", admin_accounts::SESSION_COOKIE))
                .header("content-type", "application/json")
                .body(Body::from(payload.to_owned()))
                .unwrap();
            request
                .extensions_mut()
                .insert(ConnectInfo(std::net::SocketAddr::from(([203, 0, 113, 9], 4444))));
            let response = crate::server::admin_routes(&state)
                .with_state(state.clone())
                .oneshot(request)
                .await
                .unwrap();
            assert_eq!(response.status(), expected, "{method} {path}");
            if expected == StatusCode::NOT_FOUND {
                assert_eq!(response.headers().get("cache-control").unwrap(), "no-store");
            }
        }
    }

    /// Channels (ADR 0181): listing passes `channels.read`, narrowed to the project in the path.
    #[tokio::test]
    async fn the_channel_route_enforces_read_and_project() {
        let state = state();
        settled_account(&state, "root@corp", "admin");
        scoped_role(&state, "channel-reader", crate::admin_permissions::CHANNELS_READ);
        scoped_role(&state, "tool-reader", crate::admin_permissions::TOOLS_READ);
        let reader = settled_account(&state, "reader@corp", "channel-reader");
        let other = settled_account(&state, "other@corp", "tool-reader");
        let cases = [
            (&reader, "/api/agents/visible/channels", StatusCode::NOT_FOUND),
            (&reader, "/api/agents/secret/channels", StatusCode::NOT_FOUND),
            (&other, "/api/agents/visible/channels", StatusCode::FORBIDDEN),
        ];
        for (session, path, expected) in cases {
            let mut request = Request::builder()
                .uri(path)
                .header("cookie", format!("{}={session}", admin_accounts::SESSION_COOKIE))
                .body(Body::empty())
                .unwrap();
            request
                .extensions_mut()
                .insert(ConnectInfo(std::net::SocketAddr::from(([203, 0, 113, 9], 4444))));
            let response = crate::server::admin_routes(&state)
                .with_state(state.clone())
                .oneshot(request)
                .await
                .unwrap();
            assert_eq!(response.status(), expected, "{path}");
        }
    }

    // --- a deployment that withholds conversation content (ADR 0231) ---------------------------

    async fn withholding_state(withhold: bool) -> AppState {
        let state = state();
        let config: Config = toml::from_str(&format!(
            "[project]\nname = 'shop'\npath = '/tmp/shop'\nwithhold_conversations = {withhold}\n"
        ))
        .unwrap();
        state.config.write().await.project = config.project;
        state
    }

    async fn console_call(
        state: &AppState,
        method: &str,
        path: &str,
        headers: &[(&str, &str)],
        peer: [u8; 4],
        body: &str,
    ) -> (StatusCode, String) {
        let mut builder =
            Request::builder().method(method).uri(path).header("content-type", "application/json");
        for (name, value) in headers {
            builder = builder.header(*name, *value);
        }
        let mut request = builder.body(Body::from(body.to_owned())).unwrap();
        request.extensions_mut().insert(ConnectInfo(std::net::SocketAddr::from((peer, 4444))));
        let response = crate::server::admin_routes(state)
            .with_state(state.clone())
            .oneshot(request)
            .await
            .unwrap();
        let status = response.status();
        let body = axum::body::to_bytes(response.into_body(), usize::MAX).await.unwrap();
        (status, String::from_utf8_lossy(&body).into_owned())
    }

    const CONTENT_ROUTES: &[&str] = &[
        "/api/agents/shop/conversation?tenant_id=t&conversation_id=c",
        "/api/agents/shop/conversations",
        "/api/console/projects",
        "/api/agents/shop/assets/t/c/blobs/abc",
        "/api/agents/shop/analytics/tables/messages",
        "/api/agents/shop/channels/slack/locations/C1/conversations",
    ];

    /// Withheld, no principal reads content: not an `admin:*` account, not an edge-asserted
    /// administrator. Analytics and reports stay open to both.
    #[tokio::test]
    async fn a_withholding_deployment_refuses_conversation_content_to_every_administrator() {
        let state = withholding_state(true).await;
        let session = settled_account(&state, "root@corp", "admin");
        let cookie = format!("{}={session}", admin_accounts::SESSION_COOKIE);
        type Caller<'a> = (&'a [(&'a str, &'a str)], [u8; 4]);
        let callers: [Caller; 2] = [
            (&[("cookie", cookie.as_str())], [203, 0, 113, 9]),
            (&[("x-user", "edge@corp"), ("x-roles", "admin")], [10, 0, 0, 7]),
        ];
        for (headers, peer) in callers {
            for path in CONTENT_ROUTES {
                let (status, _) = console_call(&state, "GET", path, headers, peer, "").await;
                assert_eq!(status, StatusCode::FORBIDDEN, "{path} as {headers:?}");
            }
            for path in ["/api/agents/shop/analytics/facts", "/api/console/reports"] {
                let (status, _) = console_call(&state, "GET", path, headers, peer, "").await;
                assert_ne!(status, StatusCode::FORBIDDEN, "{path} as {headers:?}");
            }
            let (status, me) = console_call(&state, "GET", "/api/me", headers, peer, "").await;
            assert_eq!(status, StatusCode::OK);
            let me: serde_json::Value = serde_json::from_str(&me).unwrap();
            let permissions: crate::admin_roles::Permissions =
                serde_json::from_value(me["permissions"].clone()).unwrap();
            assert!(!permissions.allows(crate::admin_permissions::CONVERSATIONS_READ));
            assert!(permissions.allows(crate::admin_permissions::REPORTS_READ));
        }
    }

    /// Without the declaration nothing changes: an administrator passes every content gate.
    #[tokio::test]
    async fn a_deployment_that_does_not_withhold_lets_an_administrator_read_content() {
        let state = withholding_state(false).await;
        let session = settled_account(&state, "root@corp", "admin");
        let cookie = format!("{}={session}", admin_accounts::SESSION_COOKIE);
        for path in CONTENT_ROUTES {
            let (status, _) =
                console_call(&state, "GET", path, &[("cookie", &cookie)], [203, 0, 113, 9], "")
                    .await;
            assert_ne!(status, StatusCode::FORBIDDEN, "{path}");
        }
    }

    #[tokio::test]
    async fn dotted_permissions_are_rejected_on_role_and_override_requests() {
        let state = state();
        let session = settled_account(&state, "root@corp", "admin");
        let cookie = format!("{}={session}", admin_accounts::SESSION_COOKIE);
        for (method, path, body) in [
            ("POST", "/api/roles", r#"{"id":"reader","grants":[{"permission":"logs.read"}]}"#),
            (
                "PUT",
                "/api/users/overrides",
                r#"{"subject":"root@corp","overrides":[{"effect":"deny","permission":"logs.read"}]}"#,
            ),
        ] {
            let (status, message) =
                console_call(&state, method, path, &[("cookie", &cookie)], [203, 0, 113, 9], body)
                    .await;
            assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY, "{message}");
            assert!(message.contains("expected an admin permission"), "{message}");
        }
    }

    /// Withheld, the role builder is not offered the permission and a write naming it is refused,
    /// as a role and as a per-person override alike.
    #[tokio::test]
    async fn a_withholding_deployment_neither_offers_nor_grants_conversation_access() {
        let state = withholding_state(true).await;
        let session = settled_account(&state, "root@corp", "admin");
        settled_account(&state, "ada@corp", "viewer");
        let cookie = format!("{}={session}", admin_accounts::SESSION_COOKIE);
        let headers: &[(&str, &str)] = &[("cookie", &cookie)];
        let peer = [203, 0, 113, 9];

        let (status, listing) =
            console_call(&state, "GET", "/api/permissions", headers, peer, "").await;
        assert_eq!(status, StatusCode::OK);
        let listing: serde_json::Value = serde_json::from_str(&listing).unwrap();
        let ids: Vec<&str> = listing["permissions"]
            .as_array()
            .unwrap()
            .iter()
            .map(|entry| entry["id"].as_str().unwrap())
            .collect();
        assert!(!ids.iter().any(|id| id.starts_with("admin:conversations:")), "{ids:?}");
        assert!(ids.contains(&crate::admin_permissions::REPORTS_READ));

        for permission in ["admin:conversations:read", "admin:conversations:*"] {
            let role = serde_json::json!({"id": "reader", "display_name": "Reader",
                "grants": [{"permission": permission}]});
            let (status, message) =
                console_call(&state, "POST", "/api/roles", headers, peer, &role.to_string()).await;
            assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY, "{permission}");
            assert!(message.contains("withhold_conversations"), "{message}");
        }
        let overrides = serde_json::json!({"subject": "ada@corp", "overrides": [
            {"effect": "allow", "permission": "admin:conversations:read"}]});
        let (status, _) = console_call(
            &state,
            "PUT",
            "/api/users/overrides",
            headers,
            peer,
            &overrides.to_string(),
        )
        .await;
        assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY);
    }
}
