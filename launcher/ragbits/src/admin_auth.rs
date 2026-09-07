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

use crate::admin_accounts::{Role, SessionOutcome};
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
    pub role: Role,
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
            // An edge-asserted administrator is a full admin, as it always was. How an edge would
            // assert a *finer* role is deliberately still open (`docs/concepts/where-next.md`,
            // "Finer launcher-side roles"): finer roles exist only on console accounts for now.
            role: Role::Admin,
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
    matches!(path, "/ragbits/api/password" | "/ragbits/api/me" | "/ragbits/api/revocations")
}

/// Refuse a cross-site browser call to the two state-changing routes that sit *outside*
/// [`require_admin`] — `POST /ragbits/api/login` and `POST /ragbits/api/logout`.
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

/// Protect the launcher UI and every `/ragbits/api/*` route.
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
        Ok(SessionOutcome::Resolved { account, must_change_password }) => {
            if let Some(refused) = deny_revoked(&state, &account.subject) {
                return refused;
            }
            if must_change_password && !open_under_forced_change(request.uri().path()) {
                return (
                    StatusCode::CONFLICT,
                    "this account's password must be changed before anything else — \
                     POST /ragbits/api/password\n",
                )
                    .into_response();
            }
            request.extensions_mut().insert(AdminPrincipal {
                subject: account.subject,
                display_name: account.display_name,
                role: account.role,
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
    if loopback && !from_browser && request.uri().path() == "/ragbits/api/revocations" {
        request.extensions_mut().insert(AdminPrincipal {
            subject: LOCAL_ADMIN.into(),
            display_name: "Local administrator".into(),
            role: Role::Admin,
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
            "sign in to administer this launcher (POST /ragbits/api/login)\n",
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

/// Refuse a principal below `required`. Layered *inside* [`require_admin`] (`route_layer` runs
/// outermost-first), so the principal is always present; a missing one is a wiring bug answered
/// with 500, never an open door.
async fn require_role(required: Role, request: Request<Body>, next: Next) -> Response {
    match request.extensions().get::<AdminPrincipal>() {
        Some(principal) if principal.role >= required => next.run(request).await,
        Some(principal) => (
            StatusCode::FORBIDDEN,
            format!(
                "this needs the {required:?} console role and {} holds {:?}\n",
                principal.subject, principal.role
            )
            .to_lowercase(),
        )
            .into_response(),
        None => {
            tracing::error!("a role gate ran outside require_admin");
            (StatusCode::INTERNAL_SERVER_ERROR, "role gate misordered\n").into_response()
        }
    }
}

/// Route layer: operate — start/stop agents, manage a project's users, save layouts.
pub async fn require_manager(request: Request<Body>, next: Next) -> Response {
    require_role(Role::Manager, request, next).await
}

/// Route layer: govern — register/delete agents, manage console accounts.
pub async fn require_admin_role(request: Request<Body>, next: Next) -> Response {
    require_role(Role::Admin, request, next).await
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
        assert_eq!(principal.role, Role::Admin);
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
    use crate::admin_accounts::{self, Role};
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
        let identity =
            Arc::new(crate::identity::LauncherIdentity::load_or_create(&registry).unwrap());
        let client = crate::proxy::http_client();
        AppState {
            registry,
            config: Arc::new(tokio::sync::RwLock::new(Config::default())),
            server_port: 8000,
            public_url: None,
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
            console_throttles: Arc::new(admin_accounts::Throttles::default()),
            console_providers: Arc::new(crate::console_oidc::ConsoleProviders::build(&[]).unwrap()),
        }
    }

    fn account(subject: &str, role: Role) -> admin_accounts::Account {
        let now = chrono::Utc::now().to_rfc3339();
        admin_accounts::Account {
            subject: subject.into(),
            display_name: subject.into(),
            role,
            identities: Vec::new(),
            disabled: false,
            created_at: now.clone(),
            updated_at: now,
        }
    }

    /// A console account whose holder has completed bootstrap (their password is their own).
    fn settled_account(state: &AppState, subject: &str, role: Role) -> String {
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
        )
        .unwrap()
    }

    fn app(state: AppState) -> Router {
        Router::new()
            .route("/ragbits/api/me", get(|| async { "ok" }))
            .route("/ragbits/api/password", get(|| async { "ok" }))
            .layer(axum::middleware::from_fn_with_state(state.clone(), super::require_admin))
            .with_state(state)
    }

    async fn call(state: AppState, peer: [u8; 4], headers: &[(&str, &str)]) -> StatusCode {
        call_path(state, peer, headers, "/ragbits/api/me").await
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
    /// renders is not: every `/ragbits/api/*` byte is behind this gate.
    #[tokio::test]
    async fn the_console_shell_is_reachable_without_a_session_but_its_data_is_not() {
        let state = state();
        let app = Router::new()
            .route("/ragbits/api/agents", get(|| async { "secret" }))
            .layer(axum::middleware::from_fn_with_state(state.clone(), super::require_admin))
            .merge(Router::new().route("/ragbits/admin/", get(|| async { "<!doctype html>" })))
            .with_state(state);

        let mut shell = Request::builder().uri("/ragbits/admin/").body(Body::empty()).unwrap();
        shell.extensions_mut().insert(ConnectInfo(std::net::SocketAddr::from(([127, 0, 0, 1], 1))));
        assert_eq!(app.clone().oneshot(shell).await.unwrap().status(), StatusCode::OK);

        let mut data = Request::builder().uri("/ragbits/api/agents").body(Body::empty()).unwrap();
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
        let session = settled_account(&state, "ada@corp", Role::Admin);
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
        let session = settled_account(&state, "ada@corp", Role::Admin);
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
            &account("ada@corp", Role::Admin),
            Some((&hash, true)), // must_change_password
        )
        .unwrap();
        let session = admin_accounts::new_session(
            &state.registry,
            "ada@corp",
            admin_accounts::SessionOrigin::Password,
        )
        .unwrap();
        let cookie = format!("{}={session}", admin_accounts::SESSION_COOKIE);

        // Not loopback: over loopback the incomplete-bootstrap fallback would admit the request
        // anyway, and this test is about the cookie's own exemptions.
        for path in ["/ragbits/api/me", "/ragbits/api/password"] {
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
            &account("ada@corp", Role::Admin),
            Some((&hash, true)),
        )
        .unwrap();
        let session = admin_accounts::new_session(
            &state.registry,
            "ada@corp",
            admin_accounts::SessionOrigin::Password,
        )
        .unwrap();
        let cookie = format!("{}={session}", admin_accounts::SESSION_COOKIE);

        let app = Router::new()
            .route("/ragbits/api/overview", get(|| async { "ok" }))
            .layer(axum::middleware::from_fn_with_state(state.clone(), super::require_admin))
            .with_state(state);
        let mut request = Request::builder()
            .uri("/ragbits/api/overview")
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
    /// ADR 0069 makes this the ordinary case: one account, a credential and an issuer both.
    #[tokio::test]
    async fn a_redirect_sign_in_is_not_held_by_a_password_it_never_used() {
        let state = state();
        let hash = admin_accounts::hash_password_blocking("a fine password").unwrap();
        admin_accounts::create_account(
            &state.registry,
            &account("ada@corp", Role::Admin),
            Some((&hash, true)), // must_change_password, and never told to Ada
        )
        .unwrap();
        let session = admin_accounts::new_session(
            &state.registry,
            "ada@corp",
            admin_accounts::SessionOrigin::Redirect,
        )
        .unwrap();
        let cookie = format!("{}={session}", admin_accounts::SESSION_COOKIE);

        let app = Router::new()
            .route("/ragbits/api/overview", get(|| async { "ok" }))
            .layer(axum::middleware::from_fn_with_state(state.clone(), super::require_admin))
            .with_state(state);
        let mut request = Request::builder()
            .uri("/ragbits/api/overview")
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
        let session = settled_account(&state, "ada@corp", Role::Admin);
        settled_account(&state, "bo@corp", Role::Admin);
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

    // --- the role gates ------------------------------------------------------------------------

    #[tokio::test]
    async fn transcript_routes_require_an_administrator_on_the_production_router() {
        let state = state();
        settled_account(&state, "root@corp", Role::Admin);
        for role in [Role::Viewer, Role::Manager] {
            let subject = format!("{role:?}@corp");
            let session = settled_account(&state, &subject, role);
            for path in [
                "/ragbits/api/agents/x/conversation",
                "/ragbits/api/agents/x/conversations",
                "/ragbits/api/aggregate/projects",
                "/ragbits/api/aggregate/reports",
                "/ragbits/api/agents/x/assets/t/c/blobs/ref",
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

    /// One router shaped like the real one: a read route, an operate route behind
    /// `require_manager`, a govern route behind `require_admin_role`.
    fn role_app(state: AppState) -> Router {
        let read = Router::new().route("/ragbits/api/overview", get(|| async { "ok" }));
        let operate = Router::new()
            .route("/ragbits/api/agents/x/start", get(|| async { "ok" }))
            .route_layer(axum::middleware::from_fn(super::require_manager));
        let govern = Router::new()
            .route("/ragbits/api/admins", get(|| async { "ok" }))
            .route_layer(axum::middleware::from_fn(super::require_admin_role));
        read.merge(operate)
            .merge(govern)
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

    #[tokio::test]
    async fn a_viewer_reads_but_neither_operates_nor_governs() {
        let state = state();
        settled_account(&state, "root@corp", Role::Admin);
        let session = settled_account(&state, "eve@corp", Role::Viewer);

        assert_eq!(call_role(state.clone(), &session, "/ragbits/api/overview").await, StatusCode::OK);
        assert_eq!(
            call_role(state.clone(), &session, "/ragbits/api/agents/x/start").await,
            StatusCode::FORBIDDEN
        );
        assert_eq!(call_role(state, &session, "/ragbits/api/admins").await, StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn a_manager_operates_but_does_not_govern() {
        let state = state();
        settled_account(&state, "root@corp", Role::Admin);
        let session = settled_account(&state, "val@corp", Role::Manager);

        assert_eq!(
            call_role(state.clone(), &session, "/ragbits/api/agents/x/start").await,
            StatusCode::OK
        );
        assert_eq!(call_role(state, &session, "/ragbits/api/admins").await, StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn an_admin_governs() {
        let state = state();
        let session = settled_account(&state, "root@corp", Role::Admin);

        assert_eq!(call_role(state, &session, "/ragbits/api/admins").await, StatusCode::OK);
    }

    /// ADR 0070: the credential is an ambient cookie on an origin agents share, so a
    /// browser-stamped cross-site write is a forgery whatever cookie rides along. Absent headers
    /// pass — that is the CLI and curl.
    #[tokio::test]
    async fn a_cross_site_browser_write_is_refused_and_a_headerless_one_is_not() {
        let state = state();
        let session = settled_account(&state, "ada@corp", Role::Admin);
        let cookie = format!("{}={session}", admin_accounts::SESSION_COOKIE);
        let app = Router::new()
            .route("/ragbits/api/password", axum::routing::post(|| async { "ok" }))
            .layer(axum::middleware::from_fn_with_state(state.clone(), super::require_admin))
            .with_state(state);

        let call = |headers: Vec<(&'static str, &'static str)>| {
            let app = app.clone();
            let cookie = cookie.clone();
            async move {
                let mut builder = Request::builder()
                    .method("POST")
                    .uri("/ragbits/api/password")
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
        let real = settled_account(&state, "ada@corp", Role::Admin);
        let forced = settled_account(&state, "mallory@corp", Role::Viewer);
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
            &account("ada@corp", Role::Admin),
            Some((&hash, true)), // must_change_password
        )
        .unwrap();
        let session = admin_accounts::new_session(
            &state.registry,
            "ada@corp",
            admin_accounts::SessionOrigin::Password,
        )
        .unwrap();
        let cookie = format!("{}={session}", admin_accounts::SESSION_COOKIE);

        assert_eq!(
            call_revocations(state, [127, 0, 0, 1], &[("cookie", &cookie)]).await,
            StatusCode::OK
        );
    }

    /// "Her session leaked — reset her password" must actually end the
    /// leaked session, not leave it live for the rest of its 24-hour TTL.
    #[tokio::test]
    async fn a_password_reset_ends_the_subjects_live_sessions() {
        let state = state();
        let session = settled_account(&state, "ada@corp", Role::Admin);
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
        let session = settled_account(&state, "ada@corp", Role::Admin);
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
}
