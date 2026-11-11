//! Wire types for `contract/execution-provider/v1.md`: the shapes every provider speaks, whether it
//! is reached in-process or over HTTP.
//!
//! All seven calls are typed here: the three the launcher answers in-process, and the four the
//! remote client (`super::remote`) sends and parses. The tests below deserialize the
//! specification's own example files, so a shape that stops matching the document fails the suite
//! instead of letting the document become fiction.
//!
//! None of these types reject unknown fields, and none should: the contract's version bumps only
//! when a field disappears or changes meaning, so tolerating an unrecognised one is what makes an
//! additive change additive.

use std::collections::BTreeMap;

use anyhow::{bail, Result};
use serde::{Deserialize, Serialize};

use crate::brand;

/// The contract revision this launcher speaks; a provider must report exactly this. Additive
/// changes never bump it, so a mismatch means a shape changed meaning and no amount of tolerance
/// would make the two sides agree. The comparison belongs to the HTTP client, which is the only
/// caller with a remote answer to compare against.
pub const VERSION: u32 = 2;

/// `get_info` — who the provider is and which revision of the contract it speaks.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ProviderInfo {
    pub provider: String,
    pub contract_version: u32,
    /// The registry the provider pulls its images from, as a repository prefix — where
    /// a project's image is pushed for the provider to pull (ADR 0028). Absent for a provider that runs code it
    /// is pointed at.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub registry: Option<String>,
}

/// `get_capabilities` — what a provider can honour beyond the four core duties.
///
/// Every field is required rather than defaulted: absence has to keep meaning "this provider is
/// older than the field", which is not the same answer as `false`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct Capabilities {
    /// Provisions durable per-instance storage from a declaration in the spec, surviving instance
    /// replacement.
    pub storage: bool,
    /// Resolves secret *references* itself, so secret material never crosses the contract.
    pub secrets: bool,
    /// Honours more than one replica within one revision.
    pub scaling: bool,
    /// Runs more than one revision of a project at once.
    pub revisions: bool,
}

/// `get_registration_schema` — a JSON Schema for one revision's `config`, the only part of a spec
/// that varies by provider. A struct rather than a bare schema so the response can grow (form
/// ordering, help text) without a version bump.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RegistrationSchema {
    pub config_schema: serde_json::Value,
}

/// `apply_project` — a project's desired state in full, never a delta. The body of
/// `PUT {base}/v1/projects/{project_id}`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ProjectSpec {
    /// The idempotency key: the registry name, already a DNS label of at most 63 characters.
    pub project_id: String,
    /// `{public_url}/{project_id}/` — no provider can derive it, so it crosses the seam.
    pub base_url: String,
    /// Exhaustive: a revision declared earlier and omitted now is removed, storage included.
    pub revisions: Vec<RevisionSpec>,
}

/// One revision of an [`ProjectSpec`]: the launcher's half (`revision_id`, `replicas`, `env`) and
/// the provider's opaque `config`, passed through uninterpreted.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RevisionSpec {
    pub revision_id: String,
    pub replicas: u16,
    #[serde(default)]
    pub env: BTreeMap<String, String>,
    #[serde(default)]
    pub config: serde_json::Value,
}

/// `list_instances` — the addressing duty: every instance, addressed individually.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct InstanceList {
    pub instances: Vec<InstanceReport>,
}

/// One instance as the provider reports it. `instance_id` is the rendezvous-hash input and must be
/// stable for the lifetime of the instance's storage; `endpoint` is an absolute origin the launcher
/// dials (`Upstream::Url`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct InstanceReport {
    pub instance_id: String,
    pub revision_id: String,
    pub replica: u16,
    pub endpoint: String,
    /// The environment's own readiness verdict — whether this instance is a routing candidate at
    /// all. The launcher still runs its own reachability probe on top.
    pub ready: bool,
    /// Explains a `ready: false`, for the operator surface only.
    pub status: InstanceStatus,
}

/// Why an instance is or is not serving. Unknown values deserialize as [`InstanceStatus::Other`]
/// rather than failing the whole list: a provider may grow a status before this launcher learns it,
/// and `ready` is what routing reads anyway.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum InstanceStatus {
    Pending,
    Starting,
    Ready,
    Failed,
    Terminating,
    #[serde(untagged)]
    Other(String),
}

/// `get_project_status` — has the project converged on its spec. `state` matches what the launcher
/// already reports for a project; the per-revision counts are not derivable from `list_instances`
/// because `desired` comes from the spec the provider is reconciling towards.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ProjectStatus {
    pub state: super::ProjectState,
    #[serde(default)]
    pub revisions: Vec<RevisionStatus>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RevisionStatus {
    pub revision_id: String,
    pub desired: u16,
    pub ready: u16,
    /// The digest-pinned image the revision's instances run, once the provider has one — what
    /// lets the launcher attach the stored build context to the image it produced (#144). A
    /// provider that runs code it is pointed at leaves it out.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub image: Option<String>,
}

/// The envelope every non-2xx response carries. `code` and `message` are always present;
/// `provider` and `field` (a JSON Pointer into the request body) where they apply.
/// Unconstructed since the client moved to version 3's envelope, which is this plus
/// `current_generation` and so parses both ([`super::contract_v3::ErrorEnvelope`]); kept as the
/// version 2 record of what the field set was.
#[allow(dead_code)]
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
}

/// Environment variables a registration may not declare, because they are how a project learns what
/// it is and how it recognizes its launcher. `RAGBITS_LAUNCHER_PUBLIC_KEY` and `RAGBITS_INSTANCE_ID`
/// are the two halves of that recognition — the key a launcher call is verified against, and the
/// audience such a call has to name — so a project able to set either could authorize itself.
///
/// Deliberately short: `BASE_URL` and `RAGBITS_STATE_DIR` are *not* reserved. The launcher computes
/// them as defaults a project is meant to be able to replace — a deployment behind a real domain
/// replaces `BASE_URL` — while the five below are applied after every other source, so nothing
/// can displace them.
pub const RESERVED_ENV: [&str; 5] = [
    brand::ENV_LAUNCHER,
    brand::ENV_REVISION,
    brand::ENV_REPLICA,
    brand::ENV_INSTANCE_ID,
    brand::ENV_LAUNCHER_PUBLIC_KEY,
];

/// Refuse an environment declaration that sets a reserved variable. In the launcher rather than in
/// each provider, because a guarantee every implementation has to remember is not a guarantee.
pub fn reject_reserved_env(env: &BTreeMap<String, String>) -> Result<()> {
    for key in env.keys() {
        if RESERVED_ENV.contains(&key.as_str()) {
            bail!(
                "env {key} is set by the launcher and cannot be declared: it tells a project which \
                 instance it is and who is calling it"
            );
        }
    }
    Ok(())
}

/// The transport variables the provider's addressing decides (`PORT`, `AGUI_PORT`, `AGUI_UDS`).
/// Not part of [`RESERVED_ENV`] — that list is about launcher identity, and these are replaceable
/// in principle — but declarable by nobody: a project told `PORT=8102` binds a port reserved for
/// something else while the launcher keeps dialling the record's own, and every health probe from
/// then on is asking the wrong server whether the right one is up.
pub const ADDRESSING_ENV: [&str; 3] = [crate::brand::ENV_AGENT_PORT, "AGUI_PORT", "AGUI_UDS"];

/// Refuse an environment declaration that overrides where the instance listens.
pub fn reject_addressing_env(env: &BTreeMap<String, String>) -> Result<()> {
    for key in env.keys() {
        if ADDRESSING_ENV.contains(&key.as_str()) {
            bail!(
                "env {key} is the provider's addressing and cannot be declared: the launcher \
                 dials the address in the registry, so overriding it points the instance and \
                 its launcher at different places"
            );
        }
    }
    Ok(())
}

/// Refuse a provider half that the provider's own registration schema does not accept.
///
/// Every problem is reported at once, each with the path of the field it is about: someone who wrote a
/// spec file wants the whole list, not one error per attempt.
///
/// No caller since `ragbits add`/`submit` went with project registration (ADR 0130); the local
/// provider's tests still hold its schema to it.
#[cfg_attr(not(test), allow(dead_code))]
pub fn check_against(schema: &serde_json::Value, config: &serde_json::Value) -> Result<()> {
    let validator = jsonschema::validator_for(schema)
        .map_err(|err| anyhow::anyhow!("the provider publishes an invalid schema: {err}"))?;
    let problems: Vec<String> = validator
        .iter_errors(config)
        .map(|err| {
            let at = err.instance_path().to_string();
            if at.is_empty() {
                err.to_string()
            } else {
                format!("{at}: {err}")
            }
        })
        .collect();
    if !problems.is_empty() {
        bail!("this registration is not one the provider accepts:\n  {}", problems.join("\n  "));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::provider::local::LocalProvider;

    const INFO: &str =
        include_str!("../../../../contract/execution-provider/v1/get-info.local.response.json");
    const CAPABILITIES: &str = include_str!(
        "../../../../contract/execution-provider/v1/get-capabilities.local.response.json"
    );

    #[test]
    fn info_example_reports_this_version() {
        let info: ProviderInfo = serde_json::from_str(INFO).unwrap();
        assert_eq!(info.provider, "local");
        assert_eq!(info.contract_version, VERSION);
    }

    /// The document states the local provider's capabilities and so does the code; this is what
    /// stops the two from drifting apart.
    #[test]
    fn capabilities_example_is_what_the_local_provider_reports() {
        let documented: Capabilities = serde_json::from_str(CAPABILITIES).unwrap();
        assert_eq!(documented, LocalProvider::CAPABILITIES);
    }

    /// The local provider serves the published schema file verbatim, so drift is impossible by
    /// construction. What a test can still catch is that file being edited into a schema which no
    /// longer asks for the one thing this provider cannot run without.
    #[test]
    fn local_registration_schema_requires_a_project_path() {
        let schema = LocalProvider::registration_schema();
        assert_eq!(schema.config_schema["required"], serde_json::json!(["path"]));
    }

    /// The four shapes the remote client sends and parses, read from the fixtures the contract
    /// names as normative — the wiring `contract/execution-provider/v1.md` asks for.
    #[test]
    fn remote_call_examples_parse() {
        let local: ProjectSpec = serde_json::from_str(include_str!(concat!(
            "../../../../contract/execution-provider/v1/",
            "apply-project.local.request.json"
        )))
        .unwrap();
        assert_eq!(local.revisions[0].config["path"], "/home/dev/agents/travel");
        // The launcher round-trips a `config` it knows nothing about.
        let kubernetes: ProjectSpec = serde_json::from_str(include_str!(concat!(
            "../../../../contract/execution-provider/v1/",
            "apply-project.kubernetes.request.json"
        )))
        .unwrap();
        let again: ProjectSpec =
            serde_json::from_str(&serde_json::to_string(&kubernetes).unwrap()).unwrap();
        assert_eq!(again, kubernetes);
        assert_eq!(again.revisions[0].config["storage"], "10Gi");

        let instances: InstanceList = serde_json::from_str(include_str!(concat!(
            "../../../../contract/execution-provider/v1/",
            "list-instances.response.json"
        )))
        .unwrap();
        assert_eq!(instances.instances[1].status, InstanceStatus::Starting);
        assert!(!instances.instances[1].ready);

        let status: ProjectStatus = serde_json::from_str(include_str!(concat!(
            "../../../../contract/execution-provider/v1/",
            "get-project-status.response.json"
        )))
        .unwrap();
        assert_eq!(status.state, super::super::ProjectState::Starting);
        assert_eq!(status.revisions[0].desired, 2);

        let error: ErrorEnvelope = serde_json::from_str(include_str!(concat!(
            "../../../../contract/execution-provider/v1/",
            "error.unsupported-field.response.json"
        )))
        .unwrap();
        assert_eq!(error.error.code, "unsupported_field");
        assert!(error.error.field.is_some());
    }

    /// The three env lists the contract keeps — the five a registration may not carry, the three a
    /// provider applies itself, and the three nobody may declare — are one file, read here and by
    /// the Kubernetes provider's suite. Neither side can quietly grow or shrink its own copy.
    #[test]
    fn env_rules_are_the_documented_lists() {
        #[derive(Deserialize)]
        struct ReservedEnv {
            registration_refuses: Vec<String>,
            provider_applies: Vec<String>,
            addressing_refuses: Vec<String>,
        }
        let documented: ReservedEnv = serde_json::from_str(include_str!(concat!(
            "../../../../contract/execution-provider/v1/",
            "reserved-env.json"
        )))
        .unwrap();
        let refused: std::collections::BTreeSet<&str> = RESERVED_ENV.into_iter().collect();
        let listed: std::collections::BTreeSet<&str> =
            documented.registration_refuses.iter().map(String::as_str).collect();
        assert_eq!(refused, listed);
        // The three a provider applies are a subset: the launcher refuses them in registration
        // input too, because a spec cannot carry a per-instance fact.
        for key in &documented.provider_applies {
            assert!(
                refused.contains(key.as_str()),
                "{key} is applied by providers but not reserved here"
            );
        }
        // ...and the other two are not, because the launcher puts them in the spec's `env` itself.
        for key in [brand::ENV_LAUNCHER, brand::ENV_LAUNCHER_PUBLIC_KEY] {
            assert!(!documented.provider_applies.iter().any(|applied| applied == key));
        }
        // Addressing is a third list, refused by both sides and supplied by neither (ADR 0066).
        let addressing: std::collections::BTreeSet<&str> = ADDRESSING_ENV.into_iter().collect();
        let listed: std::collections::BTreeSet<&str> =
            documented.addressing_refuses.iter().map(String::as_str).collect();
        assert_eq!(addressing, listed);
        assert!(addressing.is_disjoint(&refused));
    }

    #[test]
    fn reserved_env_is_refused_by_name() {
        for key in RESERVED_ENV {
            let env = BTreeMap::from([(key.to_string(), "forged".to_string())]);
            assert!(reject_reserved_env(&env).unwrap_err().to_string().contains(key));
        }
        let ordinary = BTreeMap::from([("LOG_LEVEL".to_string(), "debug".to_string())]);
        assert!(reject_reserved_env(&ordinary).is_ok());
    }

    #[test]
    fn computed_defaults_are_not_reserved() {
        let env = BTreeMap::from([
            ("BASE_URL".to_string(), "https://acme.example.com/travel/".to_string()),
            (brand::ENV_AGENT_STATE_DIR.to_string(), "/srv/travel".to_string()),
        ]);
        assert!(reject_reserved_env(&env).is_ok());
    }

    #[test]
    fn addressing_env_is_refused_by_name() {
        for key in ADDRESSING_ENV {
            let env = BTreeMap::from([(key.to_string(), "8102".to_string())]);
            assert!(reject_addressing_env(&env).unwrap_err().to_string().contains(key));
        }
        // The computed defaults stay declarable; addressing is a separate, narrower rule.
        let ordinary = BTreeMap::from([("BASE_URL".to_string(), "https://a.example".to_string())]);
        assert!(reject_addressing_env(&ordinary).is_ok());
    }
}
