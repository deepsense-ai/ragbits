//! Wire types for the scoped-runtime half of `contract/execution-provider/v3.md`: the five calls a
//! host's scheduler makes on a provider (`ensure_runtime`, `inspect_runtime`, `list_runtimes`,
//! `drain_runtime`, `terminate_runtime`) and the shapes they answer with.
//!
//! Kept beside [`super::contract`] rather than inside it because the launcher still speaks version
//! 2 on the project calls (`contract::VERSION`) while the scheduler already consumes version 3's
//! runtime calls: a provider that serves both versions at once is the contract's rollout story
//! (`v3.md`, *Coordinated rollout of an incompatible version*), and these types are what the
//! launcher's side of that story deserializes. The tests read the `v3/` fixtures, so a shape that
//! stops matching the document fails the suite.
//!
//! None of these types reject unknown fields, for the reason version 2 gave: the version bumps
//! only when a field disappears or changes meaning.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

pub use crate::config::ExecutionMode;

/// The contract version whose runtime calls these types describe. Distinct from
/// [`super::contract::VERSION`] on purpose: that is what the launcher demands of `get_info`, this
/// is the version the runtime calls are served under (`/v3/`).
pub const RUNTIME_CALLS_VERSION: u32 = 3;

/// The URL prefix the runtime calls live under. A name, not the version (`v3.md`, *Integers are
/// versions; paths and files are names*).
pub const RUNTIME_CALLS_PREFIX: &str = "/v3";

/// `scope` of an `ensure_runtime` request: which mode, and the opaque key the scope is for.
///
/// `key` is the revision id for `pooled`; for the dedicated modes it is a host-derived,
/// domain-separated digest of `(project, tenant, conversation)` or `(project, tenant, principal)`
/// — never a raw conversation id, user id or e-mail. A provider uses it for nothing but identity.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ScopeRef {
    pub mode: ExecutionMode,
    pub key: String,
}

/// `ensure_runtime` — the body of `PUT {base}/v3/projects/{project_id}/runtimes/{scope_id}`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct EnsureRuntimeRequest {
    pub revision_id: String,
    /// The caller's fencing counter for the scope: starts at 1, only ever increases.
    pub generation: u64,
    pub scope: ScopeRef,
    /// Where the runtime reaches its host — reachable *from the runtime*.
    pub host_endpoint: String,
    /// The runtime's bootstrap token, minted by the launcher for this scope and generation. The
    /// only secret in the request; the provider injects it as `RAGBITS_RUNTIME_TOKEN` and does
    /// nothing else with it.
    pub credential: String,
    #[serde(default)]
    pub agent_env: BTreeMap<String, String>,
}

/// The six states a runtime (and, aggregated, a scope) can be in. Unknown values deserialize as
/// [`RuntimeStatus::Other`] rather than failing the list: `ready` is what the scheduler reads.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum RuntimeStatus {
    Pending,
    Starting,
    Ready,
    Draining,
    Terminating,
    Failed,
    #[serde(untagged)]
    Other(String),
}

impl RuntimeStatus {
    /// Not serving and not progressing without intervention: the scheduler treats the scope as
    /// absent and ensures a new generation.
    pub fn is_failed(&self) -> bool {
        matches!(self, Self::Failed)
    }

    /// On the way out, whichever side asked: no new turn goes there.
    pub fn is_leaving(&self) -> bool {
        matches!(self, Self::Draining | Self::Terminating)
    }
}

/// One runtime of a scope as the provider reports it. `endpoint` is `null` until the provider
/// has an address; `ready` is the provider's own verdict and the only thing a host reads to
/// decide whether to dispatch.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RuntimeReport {
    /// `{scope_id}-g{generation}-{member}`.
    pub runtime_id: String,
    pub member: u32,
    pub endpoint: Option<String>,
    pub ready: bool,
    pub status: RuntimeStatus,
}

/// A scope's status: the answer of `ensure_runtime` (with `created`) and of `inspect_runtime`
/// (with the two timestamps), and each entry of `list_runtimes`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ScopeStatus {
    pub scope_id: String,
    pub revision_id: String,
    pub mode: ExecutionMode,
    pub generation: u64,
    /// Whether *this* `ensure_runtime` call brought the scope into existence. Absent on inspect
    /// and list.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub created: Option<bool>,
    pub status: RuntimeStatus,
    /// True when every member is ready (pooled) or the one member is (dedicated).
    pub ready: bool,
    /// One entry for a dedicated scope, `pool_size` entries for a pooled one.
    pub runtimes: Vec<RuntimeReport>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub started_at: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_transition_at: Option<String>,
}

/// `get_capabilities` as version 3 answers it: version 2's four booleans plus mode discovery,
/// what a dedicated runtime is isolated by, and the provider's own ceiling on runtimes.
///
/// A separate type from [`super::contract::Capabilities`] because the launcher still asks a
/// version 2 provider the version 2 question; this one is read from `/v3/capabilities` by the
/// scheduler, which needs `modes` before it will place anything.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Capabilities {
    pub storage: bool,
    pub secrets: bool,
    pub scaling: bool,
    pub revisions: bool,
    /// Every execution mode this provider runs. `pooled` is mandatory: a provider that cannot run
    /// a pool cannot run a project at all.
    pub modes: Vec<ExecutionMode>,
    /// `process` or `container` — what a dedicated runtime is. Informational.
    pub isolation: String,
    /// The provider's ceiling on runtimes across every project, or `None` for no ceiling.
    #[serde(default)]
    pub max_runtimes: Option<u32>,
}

/// `list_runtimes` — every scope the provider runs for the project. The reconciliation input.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RuntimeList {
    pub runtimes: Vec<ScopeStatus>,
}

/// `drain_runtime` — `POST .../runtimes/{scope_id}/drain`. The host has already stopped
/// dispatching; the provider's part is the deadline.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct DrainRequest {
    pub generation: u64,
    pub deadline_s: u64,
}

/// `202` for a drain: the scope is draining (or already was) and will be gone by `deadline_at`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DrainResponse {
    pub scope_id: String,
    pub generation: u64,
    pub status: RuntimeStatus,
    pub deadline_at: String,
}

/// The version 3 error envelope: version 2's four fields plus `current_generation`, present on a
/// `stale_generation` refusal so the caller can decide whether to catch up or give up.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ErrorEnvelope {
    pub error: ErrorBody,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ErrorBody {
    pub code: String,
    pub message: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub provider: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub field: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub current_generation: Option<u64>,
}

/// The error codes the runtime calls can answer with, as the contract's table spells them.
pub mod codes {
    pub const UNSUPPORTED_MODE: &str = "unsupported_mode";
    pub const STALE_GENERATION: &str = "stale_generation";
    pub const CAPACITY_EXHAUSTED: &str = "capacity_exhausted";
    pub const NOT_FOUND: &str = "not_found";
    pub const INVALID_SPEC: &str = "invalid_spec";
}

/// The `scope_id` the launcher builds for a scope: `{project}--{revision}--{mode}--{prefix}`,
/// where `prefix` is eight hex characters of the scope key — the key's own first eight when it
/// already is a digest (every dedicated key is), else eight of its SHA-256 (a pooled key is the
/// revision id, and the id must stay one charset). Deterministic, so two callers that want the
/// same thing name the same URL; a DNS label of at most 63 characters, like every id in the
/// contract — a longer product is shortened by trimming the project and revision parts and
/// appending a digest of the full name, so distinct scopes never collapse into one id.
pub fn scope_id(project: &str, revision: &str, mode: ExecutionMode, key: &str) -> String {
    let prefix = key_prefix(key);
    let full = format!("{project}--{revision}--{}--{prefix}", mode.as_str());
    if full.len() <= 63 {
        return full;
    }
    // 63 = head + "--" + mode + "--" + prefix(8) + "-" + digest(8)
    let digest = &hex_sha256(&full)[..8];
    let tail = format!("--{}--{prefix}-{digest}", mode.as_str());
    let budget = 63 - tail.len();
    let head = format!("{project}--{revision}");
    let mut head: String = head.chars().take(budget).collect();
    while head.ends_with('-') {
        head.pop();
    }
    format!("{head}{tail}")
}

/// The runtime id of one member, as the contract fixes it: `{scope_id}-g{generation}-{member}`.
pub fn runtime_id(scope_id: &str, generation: u64, member: u32) -> String {
    format!("{scope_id}-g{generation}-{member}")
}

fn key_prefix(key: &str) -> String {
    let is_hex = key.len() >= 8 && key.chars().all(|c| c.is_ascii_hexdigit());
    if is_hex {
        key[..8].to_ascii_lowercase()
    } else {
        hex_sha256(key)[..8].to_string()
    }
}

fn hex_sha256(input: &str) -> String {
    use sha2::Digest;
    let digest = sha2::Sha256::digest(input.as_bytes());
    digest.iter().map(|b| format!("{b:02x}")).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    macro_rules! fixture {
        ($name:literal) => {
            include_str!(concat!("../../../../contract/execution-provider/v3/", $name))
        };
    }

    #[test]
    fn ensure_requests_parse_for_every_mode() {
        let pooled: EnsureRuntimeRequest =
            serde_json::from_str(fixture!("ensure-runtime.pooled.request.json")).unwrap();
        assert_eq!(pooled.scope.mode, ExecutionMode::Pooled);
        assert_eq!(pooled.scope.key, "stable");
        assert_eq!(pooled.generation, 4);
        assert_eq!(pooled.agent_env["AGENT_FEATURE_FLAGS"], "beta");
        let conversation: EnsureRuntimeRequest =
            serde_json::from_str(fixture!("ensure-runtime.conversation.request.json")).unwrap();
        assert_eq!(conversation.scope.mode, ExecutionMode::Conversation);
        let user: EnsureRuntimeRequest =
            serde_json::from_str(fixture!("ensure-runtime.user.request.json")).unwrap();
        assert_eq!(user.scope.mode, ExecutionMode::User);
        // A request round-trips byte-equivalent in meaning.
        let again: EnsureRuntimeRequest =
            serde_json::from_str(&serde_json::to_string(&pooled).unwrap()).unwrap();
        assert_eq!(again, pooled);
    }

    #[test]
    fn ensure_and_inspect_responses_parse() {
        let pooled: ScopeStatus =
            serde_json::from_str(fixture!("ensure-runtime.pooled.response.json")).unwrap();
        assert_eq!(pooled.created, Some(true));
        assert_eq!(pooled.runtimes.len(), 2);
        assert_eq!(pooled.runtimes[1].status, RuntimeStatus::Pending);
        assert_eq!(pooled.runtimes[0].runtime_id, runtime_id(&pooled.scope_id, 4, 0));
        let inspected: ScopeStatus =
            serde_json::from_str(fixture!("inspect-runtime.response.json")).unwrap();
        assert_eq!(inspected.created, None);
        assert!(inspected.ready);
        assert!(inspected.started_at.is_some());
        let conversation: ScopeStatus =
            serde_json::from_str(fixture!("ensure-runtime.conversation.response.json")).unwrap();
        assert_eq!(conversation.runtimes[0].endpoint, None);
    }

    #[test]
    fn list_drain_and_error_shapes_parse() {
        let list: RuntimeList =
            serde_json::from_str(fixture!("list-runtimes.response.json")).unwrap();
        assert_eq!(list.runtimes.len(), 3);
        assert_eq!(list.runtimes[1].status, RuntimeStatus::Draining);
        assert!(list.runtimes[1].status.is_leaving());
        assert!(list.runtimes[2].status.is_failed());
        let drain: DrainRequest =
            serde_json::from_str(fixture!("drain-runtime.request.json")).unwrap();
        assert_eq!(drain, DrainRequest { generation: 1, deadline_s: 60 });
        let drained: DrainResponse =
            serde_json::from_str(fixture!("drain-runtime.response.json")).unwrap();
        assert_eq!(drained.status, RuntimeStatus::Draining);
        let stale: ErrorEnvelope =
            serde_json::from_str(fixture!("error.stale-generation.response.json")).unwrap();
        assert_eq!(stale.error.code, codes::STALE_GENERATION);
        assert_eq!(stale.error.current_generation, Some(3));
        let capacity: ErrorEnvelope =
            serde_json::from_str(fixture!("error.capacity-exhausted.response.json")).unwrap();
        assert_eq!(capacity.error.code, codes::CAPACITY_EXHAUSTED);
        assert_eq!(capacity.error.current_generation, None);
    }

    #[test]
    fn version_three_capabilities_parse_for_both_providers() {
        let local: Capabilities =
            serde_json::from_str(fixture!("get-capabilities.local.response.json")).unwrap();
        assert!(local.modes.contains(&ExecutionMode::Pooled));
        assert_eq!(local.isolation, "process");
        let kubernetes: Capabilities =
            serde_json::from_str(fixture!("get-capabilities.kubernetes.response.json")).unwrap();
        assert!(kubernetes.modes.contains(&ExecutionMode::User));
    }

    /// An unknown status is tolerated, as the contract asks; `ready` still decides.
    #[test]
    fn unknown_status_is_other() {
        let report: RuntimeReport = serde_json::from_str(
            r#"{"runtime_id":"x-g1-0","member":0,"endpoint":null,"ready":false,"status":"hibernating"}"#,
        )
        .unwrap();
        assert_eq!(report.status, RuntimeStatus::Other("hibernating".into()));
    }

    /// The scope ids in the fixtures are what this launcher builds for those inputs.
    #[test]
    fn scope_ids_match_the_fixtures() {
        let conversation: EnsureRuntimeRequest =
            serde_json::from_str(fixture!("ensure-runtime.conversation.request.json")).unwrap();
        assert_eq!(
            scope_id("travel", "canary", ExecutionMode::Conversation, &conversation.scope.key),
            "travel--canary--conversation--9c1e4d2f"
        );
        let user: EnsureRuntimeRequest =
            serde_json::from_str(fixture!("ensure-runtime.user.request.json")).unwrap();
        assert_eq!(
            scope_id("travel", "stable", ExecutionMode::User, &user.scope.key),
            "travel--stable--user--3b7a9d0e"
        );
        // A pooled key is the revision id, so the prefix is a digest of it: hex like the rest,
        // deterministic, and the same on every call.
        let pooled = scope_id("travel", "stable", ExecutionMode::Pooled, "stable");
        assert!(pooled.starts_with("travel--stable--pooled--"));
        assert_eq!(pooled.len(), "travel--stable--pooled--".len() + 8);
        assert_eq!(pooled, scope_id("travel", "stable", ExecutionMode::Pooled, "stable"));
    }

    #[test]
    fn a_long_scope_id_is_shortened_to_a_dns_label_without_collisions() {
        let project = "a-very-long-project-name-that-goes-on-and-on";
        let a = scope_id(project, "release-candidate-2026-09", ExecutionMode::User, "3b7a9d0e11");
        let b = scope_id(project, "release-candidate-2026-10", ExecutionMode::User, "3b7a9d0e11");
        assert!(a.len() <= 63, "{a}");
        assert!(b.len() <= 63, "{b}");
        assert_ne!(a, b);
        assert!(a.contains("--user--3b7a9d0e-"));
        assert!(!a.contains("---"));
    }
}
