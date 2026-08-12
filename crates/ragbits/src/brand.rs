//! The single place the product's name lives on the launcher side. "ragbits" is a working
//! codename; renaming the product later is this file plus the crate/binary name in Cargo.toml.

pub const BRAND: &str = "ragbits";
pub const BRAND_DISPLAY: &str = "Ragbits";
pub const ENV_HOME: &str = "RAGBITS_HOME";
/// Where the per-agent server reads its port from (the scaffold's `server.py` honours it).
pub const ENV_AGENT_PORT: &str = "PORT";
/// Unix socket the agent server should bind instead of a TCP port — set by the launcher when the
/// agent is registered with a socket upstream; the serve layer prefers it over AGUI_HOST/PORT.
pub const ENV_AGENT_UDS: &str = "AGUI_UDS";
/// Marker set on every agent process the launcher spawns: "a local dev launcher supervises me".
/// Deliberately generic — it states the deployment, not a feature — so any feature that is only
/// defensible under local supervision can gate on it. `rb2-analytics` refuses to serve its
/// cross-tenant facts without it, which is what keeps a hand-deployed production server from
/// ever exposing them.
pub const ENV_LAUNCHER: &str = "RAGBITS_LAUNCHER";
/// A built chat UI handed to the agent server: the serve layer mounts it at `/` when the app
/// never called `set_frontend`, so the launcher's chat links answer with a UI, not a 404.
pub const ENV_FRONTEND_DIST: &str = "RAGBITS_FRONTEND_DIST";
/// Built analytics dashboard the launcher serves at `/ragbits/analytics` — see `analytics.rs`.
/// Unset in a dev checkout, where the repo's own `frontend/apps/analytics/dist` is found instead.
pub const ENV_ANALYTICS_DIST: &str = "RAGBITS_ANALYTICS_DIST";
/// Per-agent state directory the launcher creates and exports before spawn; the serve layer
/// puts its embedded database file (`ragbits.redb`) there.
pub const ENV_AGENT_STATE_DIR: &str = "RAGBITS_STATE_DIR";
/// The deployment revision this process serves. Like `RAGBITS_LAUNCHER`, it states a fact about
/// the deployment, so it is exported after the project env file and cannot be overridden by it.
pub const ENV_REVISION: &str = "RAGBITS_REVISION";
/// Zero-based replica index of this process within its revision.
pub const ENV_REPLICA: &str = "RAGBITS_REPLICA";
/// Docs link surfaced in the dashboard; the local `mise docs` site in dev.
pub const DOCS_URL: &str = "http://127.0.0.1:8200";
