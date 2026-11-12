//! The single place the product's name lives on the launcher side. "ragbits" is a working
//! codename; renaming the product later is this file plus the crate/binary name in Cargo.toml.

pub const BRAND: &str = "ragbits";
pub const BRAND_DISPLAY: &str = "Ragbits";
pub const ENV_HOME: &str = "RAGBITS_HOME";
/// Overrides `[server] port` — set by `mise run dev` to the first free port from 8000, so a second
/// checkout runs beside the first instead of dying on a port in use.
pub const ENV_SERVER_PORT: &str = "RAGBITS_PORT";
/// Overrides a local `[project] port` — the dev counterpart of [`ENV_SERVER_PORT`] for the
/// project's upstream.
pub const ENV_PROJECT_PORT: &str = "RAGBITS_PROJECT_PORT";
/// The site `ragbits init` resolves packages from, over the one `install.sh` recorded (`crate::dist`).
pub const ENV_DIST_URL: &str = "RAGBITS_DIST_URL";
/// Where the per-agent server reads its port from (the scaffold's `server.py` honours it).
pub const ENV_AGENT_PORT: &str = "PORT";
/// Unix socket the agent server should bind instead of a TCP port — set by the launcher when the
/// agent is registered with a socket upstream; the serve layer prefers it over AGUI_HOST/PORT.
pub const ENV_AGENT_UDS: &str = "AGUI_UDS";
/// Marker set on every agent process the launcher spawns: "a launcher supervises me". It states
/// the deployment, not a feature, so a project can report it and a feature can decide whether it
/// is worth announcing itself. **Nothing may authorize on it** — any process on the machine can
/// set it. What authorizes a launcher call is [`ENV_LAUNCHER_PUBLIC_KEY`].
pub const ENV_LAUNCHER: &str = "RAGBITS_LAUNCHER";
/// A built chat UI handed to the agent server. The server never reads it by itself: the agent's
/// main file passes it to `WebChannel.set_frontend` (ADR 0168) — the scaffolded `server.py` does —
/// so the launcher's chat links answer with a UI, not a 404.
pub const ENV_FRONTEND_DIST: &str = "RAGBITS_FRONTEND_DIST";
/// Where this launcher's console is, as a browser reaches it. An agent with no channel shows it on
/// its welcome screen; the widget's *Admin console* entry (`/api/config.ui.console_url`, ADR 0142)
/// links to [`CONSOLE_PATH`] relative to the app by default (`RagbitsApp.set_console_url`, ADR 0196)
/// and needs it only when an application passes it on. Set before the project's env file merges.
pub const ENV_CONSOLE_URL: &str = "RAGBITS_CONSOLE_URL";
/// The console's mount, one segment the launcher owns; the trailing slash is the SPA's root.
pub const CONSOLE_PATH: &str = "/admin/";
/// Per-agent state directory the launcher creates and exports before spawn; the serve layer
/// puts its embedded database file (`ragbits.redb`) there.
pub const ENV_AGENT_STATE_DIR: &str = "RAGBITS_STATE_DIR";
/// The deployment revision this process serves. Like `RAGBITS_LAUNCHER`, it states a fact about
/// the deployment, so it is exported after the project env file and cannot be overridden by it.
pub const ENV_REVISION: &str = "RAGBITS_REVISION";
/// Zero-based replica index of this process within its revision.
pub const ENV_REPLICA: &str = "RAGBITS_REPLICA";
/// Which instance this process is — the supervisor's key for it, and the audience of every token
/// the launcher mints for it (`crate::identity`). A project reports it on `/health` so a probe can
/// tell whose server answered, which a port two projects both bind otherwise hides.
pub const ENV_INSTANCE_ID: &str = "RAGBITS_INSTANCE_ID";
/// The public half of the launcher's signing key: what a project verifies a launcher call against.
/// Public by construction, so an environment that materializes it into a Pod spec leaks nothing.
///
/// Named here, like the three above, because the registry has to refuse a declaration of it
/// (`provider::contract::RESERVED_ENV`) — a project that could set this from its own env file
/// would be a project that chooses which launcher to trust.
pub const ENV_LAUNCHER_PUBLIC_KEY: &str = "RAGBITS_LAUNCHER_PUBLIC_KEY";
/// Header carrying a minted launcher token. Deliberately not `Authorization`: that header is where
/// a project resolves its *end users* (`ragbits.identity.get_principal`), and a launcher is not one of them.
/// The credential the launcher presents to a remote execution provider, sent unchanged as the
/// `Authorization` header of every contract call (`contract/execution-provider/v1.md`).
pub const ENV_PROVIDER_CREDENTIAL: &str = "RAGBITS_PROVIDER_CREDENTIAL";
/// Where an instance reads its own project's configuration from: this launcher's origin, as a URL
/// reachable from the instance (`crate::project_config`). Handed with `ENV_PROJECT_TOKEN` and
/// useless without it — and unlike `RAGBITS_LAUNCHER`, which says only that a launcher supervises this
/// process, neither of these authorizes the instance to do anything.
pub const ENV_LAUNCHER_URL: &str = "RAGBITS_LAUNCHER_URL";
/// The project-scoped bearer token for that origin (`crate::identity`, project scope): read-only.
pub const ENV_PROJECT_TOKEN: &str = "RAGBITS_PROJECT_TOKEN";
pub const LAUNCHER_TOKEN_HEADER: &str = "x-ragbits-launcher-token";
/// Names the instance a relayed admin call reached (`admin::relay_to_project`): a revisioned
/// project keeps a user directory per instance, so the console must know which one answered.
pub const INSTANCE_HEADER: &str = "x-ragbits-instance";
/// Docs link surfaced in the dashboard; the local `mise docs` site in dev.
pub const DOCS_URL: &str = "http://127.0.0.1:8200";
