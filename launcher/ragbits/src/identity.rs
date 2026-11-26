//! The launcher's signing identity — how a project tells a real launcher call from any other one.
//!
//! A project exposes a few routes only its launcher may call — its user directory, and the
//! cross-tenant analytics read model. Authenticating those on co-location does not survive an
//! execution provider (ADR 0026): off one machine there is no shared loopback to appeal to, and
//! a per-boot secret handed to every instance the launcher starts authenticates "some instance of
//! this launcher", never "the launcher" — any of them can present it to any other.
//!
//! So the launcher signs instead of sharing. It keeps an Ed25519 private key, hands every instance
//! only the *public* key, and mints one short-lived token per call, naming the instance it is for
//! and what it authorizes. That a public key is not a secret is the whole point: the same scheme
//! works in a Kubernetes Pod spec — where the provider materializes the environment, and anything
//! secret in it is a secret at rest in etcd — as it does in a process on a laptop.

use std::time::{Duration, SystemTime, UNIX_EPOCH};

use anyhow::{Context, Result};
use base64::engine::general_purpose::URL_SAFE_NO_PAD as B64;
use base64::Engine;
use chacha20poly1305::aead::{Aead, AeadCore, KeyInit, OsRng, Payload};
use chacha20poly1305::XChaCha20Poly1305;
use ed25519_dalek::{Signature, Signer, SigningKey, Verifier};
use sha2::{Digest, Sha256};

use crate::registry::Registry;

/// Token version, and the domain separator the signature covers (see [`LauncherIdentity::mint`]).
const PREFIX: &str = "ragbits1";

/// Where the private key lives: the launcher's own registry database, which only the running
/// launcher can open (ADR 0014).
const SEED_KEY: &str = "launcher_signing_seed";

/// The secret the signing seed is encrypted with at rest. Unset, the seed is stored as it always
/// was — a file install keeps needing nothing — but a deployment whose store is a shared database
/// should set it: the store is copied into every dump and backup, and a plaintext seed there is a
/// key anyone holding the copy can sign as the launcher with. The launcher never passes it on to
/// the instances it starts.
pub const ENV_STATE_KEY: &str = "RAGBITS_STATE_KEY";

/// The shortest `RAGBITS_STATE_KEY` accepted: a 32-byte key in base64 is 43 or 44 characters.
const STATE_KEY_MIN_LEN: usize = 32;

/// Marks a sealed seed: `sealed1:` + base64url(24-byte nonce ‖ XChaCha20-Poly1305 ciphertext).
const SEALED_PREFIX: &str = "sealed1:";

/// How long a minted token stays valid: long enough for one call to complete on a slow environment,
/// short enough that capturing one buys little. Launcher and project need only agree on the clock
/// to within the verifier's leeway, which NTP-synced hosts do.
const LIFETIME: Duration = Duration::from_secs(60);

/// The audience of a token an instance presents *to* the launcher. Fixed, so a token minted for one
/// instance's routes can never double as a credential for the launcher's.
const LAUNCHER_AUDIENCE: &str = "launcher";

/// How long a launcher-audience token lives. It is handed to an instance once, in its environment,
/// and a provider may keep that instance running unattended for a long time; the launcher re-mints
/// on every start (local) or apply (remote), so a long lifetime costs nothing but bounds the
/// damage of a leaked one. A project restarted less than yearly is a project restarted.
const LAUNCHER_AUDIENCE_LIFETIME: Duration = Duration::from_secs(365 * 24 * 3600);

/// The audience of a runtime's bootstrap token (`contract/agent-image/v2.md`, *The runtime token*):
/// the literal `host`, so a runtime token presented to a launcher-only route fails that route's
/// `aud == RAGBITS_INSTANCE_ID` check, and a launcher token presented at registration fails this one.
const HOST_AUDIENCE: &str = "host";

/// How long a runtime has to start and register with its host before its bootstrap token is
/// useless. Minutes, not days: after acceptance the token is never presented again, so its lifetime
/// is only the window between the provider starting the process and the process registering.
const RUNTIME_TOKEN_LIFETIME: Duration = Duration::from_secs(5 * 60);

/// What a token authorizes. Each launcher-only route on a project accepts exactly one scope, so a
/// token minted for one of them is not a credential for the rest.
#[derive(Clone, Copy, Debug)]
pub enum Scope {
    AuthenticationHook,
    /// The project's user directory: read and amend who may use it.
    Admin,
    /// The project's analytics read model, which spans every tenant in its database.
    Analytics,
    AnalyticsQuery,
    VectorStoreRead,
    VectorStoreManage,
    WorkflowsRead,
    WorkflowsManage,
    WorkflowsRun,
    /// A project's scope catalog, role mappings and user assignments as the console reads them
    /// (`rb2-permissions`' `/api/console/permissions/*`, ADR 0107) — and the writes to the two
    /// that are editable there. Two scopes, because reading who holds what and changing it are
    /// two console permissions.
    PermissionsRead,
    PermissionsManage,
    /// A project's simulation runs (`/api/console/simulations`): list targets and read runs, or
    /// start and cancel them. Two scopes, because starting a run spends the project's model budget
    /// against its targets, and observing one does not.
    EvaluationsRead,
    EvaluationsManage,
    EvaluationsRun,
    /// A project's A/B experiments (`/api/console/experiments`): list them and read a summary, or
    /// create, edit, start, stop and delete one. Two scopes, mirroring the two console permissions.
    ExperimentsRead,
    ExperimentsManage,
    SimulationsRead,
    SimulationsRun,
    /// A project's runtime feature flags (`/api/console/features`, ADR 0166): list the extensions
    /// the application put behind a flag, or switch one. Two scopes, because seeing what is
    /// switched off and switching it are two console permissions. `FeaturesRead` also opens the
    /// feature config the flags resulted in (`/api/console/feature-config`, ADR 0173), which the
    /// launcher reads for the console whatever channels the agent serves.
    FeaturesRead,
    FeaturesManage,
    /// A project's app config (`/api/console/config`, ADR 0279): list every declared value, or set
    /// and reset an editable one. Two scopes, mirroring the two console permissions.
    ConfigRead,
    ConfigManage,
    /// Pet catalog and per-person unlock administration.
    PetsRead,
    PetsManage,
    /// A project's declared tools (`/api/console/tools`, ADR 0169): list their declarations, or
    /// call one with typed arguments. Two scopes, because a call reaches the tool's live
    /// integrations — it can send, write or spend — and reading its declaration does not.
    ToolsRead,
    ToolsRun,
    /// A project's registered sub-agents (`/api/console/subagents`): list them, or run one with
    /// typed input. Two scopes, as for tools, because a run spends model budget and reaches the
    /// sub-agent's tools — and reading its registration does not.
    SubagentsRead,
    SubagentsRun,
    /// The channels a project added, as each describes itself (`/api/console/channels`, ADR 0181).
    ChannelsRead,
    /// An operator's change to a channel's administration — enable a shared location, set its access,
    /// bind a connection to it (`/api/console/channels/{id}/actions`, ADR 0198).
    ChannelsManage,
    /// A shared location's conversation index (`/api/console/channels/{id}/locations/{location}/conversations`,
    /// ADR 0209) — never a transcript, which the host's conversation scope serves.
    ChannelsConversations,
    /// A shared location's memory, and forgetting one entry of it (`.../memory`, `.../memory/forget`,
    /// ADR 0209) — two scopes, because reading content and deleting it are two console permissions.
    ChannelsMemoryRead,
    ChannelsMemoryManage,
    /// The launcher's per-project configuration, read *by* an instance — today the annotation
    /// dimensions an operator configured. Its audience is the launcher rather than an instance, and
    /// it is read-only: an instance asks what it was told to run, it never writes what it was told.
    Project,
    /// The host's console-read surface (`crate::host_reads`, ADR 0127) — four scopes, because
    /// the console tabs behind them are four operator permissions and a token opens exactly one
    /// route family: the analytics grains and the capability probe; the conversation index,
    /// transcript and linked blobs; the reports listing; and the operator's history-table
    /// browser. A token for the counts is not a credential for the content.
    HostAnalytics,
    HostConversations,
    HostReports,
    HostInspect,
    /// An instance's annotation surface: classify one sample under a draft dimension, and report
    /// what the loaded dimensions are actually doing. The opposite direction from `Project` — the
    /// launcher calls the instance — and its own scope rather than a widening of `Analytics`,
    /// because it spends the project's model budget and `Analytics` reads a database.
    Annotations,
    /// A scoped agent runtime's bootstrap credential (`contract/agent-image/v2.md`): opens the
    /// registration stream with the host named in `ensure_runtime.host_endpoint`, for one scope
    /// and one generation, and nothing else. Audience `host`, minted by the scheduler
    /// (`crate::scheduler`) when it places a runtime, verified by the host with
    /// `RAGBITS_LAUNCHER_PUBLIC_KEY` — the launcher never verifies one.
    Runtime,
}

impl Scope {
    fn as_str(self) -> &'static str {
        match self {
            Self::AuthenticationHook => "authentication-hook",
            Self::Admin => "admin",
            Self::Analytics => "analytics",
            Self::AnalyticsQuery => "analytics-query",
            Self::VectorStoreRead => "vector-store-read",
            Self::VectorStoreManage => "vector-store-manage",
            Self::WorkflowsRead => "workflows-read",
            Self::WorkflowsManage => "workflows-manage",
            Self::WorkflowsRun => "workflows-run",
            Self::PermissionsRead => "permissions-read",
            Self::PermissionsManage => "permissions-manage",
            Self::EvaluationsRead => "evaluations-read",
            Self::EvaluationsManage => "evaluations-manage",
            Self::EvaluationsRun => "evaluations-run",
            Self::ExperimentsRead => "experiments-read",
            Self::ExperimentsManage => "experiments-manage",
            Self::SimulationsRead => "simulations-read",
            Self::SimulationsRun => "simulations-run",
            Self::FeaturesRead => "features-read",
            Self::FeaturesManage => "features-manage",
            Self::ConfigRead => "config-read",
            Self::ConfigManage => "config-manage",
            Self::PetsRead => "pets-read",
            Self::PetsManage => "pets-manage",
            Self::ToolsRead => "tools-read",
            Self::ToolsRun => "tools-run",
            Self::SubagentsRead => "subagents-read",
            Self::SubagentsRun => "subagents-run",
            Self::ChannelsRead => "channels-read",
            Self::ChannelsManage => "channels-manage",
            Self::ChannelsConversations => "channels-conversations",
            Self::ChannelsMemoryRead => "channels-memory-read",
            Self::ChannelsMemoryManage => "channels-memory-manage",
            Self::Project => "project",
            Self::HostAnalytics => "host-analytics",
            Self::HostConversations => "host-conversations",
            Self::HostReports => "host-reports",
            Self::HostInspect => "host-inspect",
            Self::Annotations => "annotations",
            Self::Runtime => "runtime",
        }
    }
}

pub struct LauncherIdentity {
    key: SigningKey,
}

impl LauncherIdentity {
    /// The launcher's key: generated on first boot, read back on every later one.
    ///
    /// Persisted rather than minted per boot because the public key travels *into* running
    /// instances. A fresh key on restart would leave every surviving project holding one that
    /// verifies nothing, with no channel to be handed the replacement.
    ///
    /// With `RAGBITS_STATE_KEY` set the seed is stored sealed, and a plaintext seed an earlier boot
    /// wrote is sealed in place. A sealed seed without the key, or with another one, refuses to
    /// boot: minting a new key would silently orphan every running instance.
    pub fn load_or_create(registry: &Registry) -> Result<Self> {
        Self::load_or_create_with(registry, state_cipher(std::env::var(ENV_STATE_KEY).ok())?)
    }

    fn load_or_create_with(registry: &Registry, cipher: Option<XChaCha20Poly1305>) -> Result<Self> {
        let stored = registry.meta_or_insert_with(SEED_KEY, || {
            let fresh = B64.encode(std::array::from_fn::<u8, 32, _>(|_| rand::random::<u8>()));
            match &cipher {
                Some(cipher) => seal(cipher, &fresh),
                None => fresh,
            }
        })?;
        let seed = match (stored.strip_prefix(SEALED_PREFIX), &cipher) {
            (Some(sealed), Some(cipher)) => unseal(cipher, sealed)?,
            (Some(_), None) => anyhow::bail!(
                "the launcher signing key is encrypted at rest; set {ENV_STATE_KEY} to the key it \
                 was sealed with"
            ),
            (None, Some(cipher)) => {
                registry.update_meta(SEED_KEY, |current| {
                    Ok(current.filter(|value| *value == stored).map(|_| seal(cipher, &stored)))
                })?;
                stored
            }
            (None, None) => stored,
        };
        let bytes: [u8; 32] =
            B64.decode(&seed).ok().and_then(|bytes| <[u8; 32]>::try_from(bytes).ok()).context(
                "the launcher signing key in the registry is not a 32-byte base64url value",
            )?;
        Ok(Self { key: SigningKey::from_bytes(&bytes) })
    }

    /// The public half, exactly as every instance receives it (`RAGBITS_LAUNCHER_PUBLIC_KEY`).
    pub fn public_key(&self) -> String {
        B64.encode(self.key.verifying_key().as_bytes())
    }

    /// A token authorizing one scope against one instance.
    ///
    /// The wire form is `ragbits1.<payload>.<signature>`, both segments unpadded base64url. The
    /// payload is `{"aud","scope","exp"}` and the signature covers the ASCII bytes of
    /// `ragbits1.<payload>` — signing the version prefix too is what stops a later token format from
    /// being replayed as this one. The algorithm is fixed and unnamed in the token, so there is no
    /// `alg` field to talk a verifier out of it, and every field the payload carries is one the
    /// verifier checks.
    ///
    /// `audience` is the instance id, and it is why a project cannot relay a token it was handed:
    /// the credential names who it is for, and each instance knows its own id
    /// (`RAGBITS_INSTANCE_ID`).
    pub fn mint(&self, audience: &str, scope: Scope) -> String {
        // A clock before the epoch yields 0, so the token is already expired and the call fails
        // closed rather than being granted an unbounded lifetime.
        let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default();
        self.mint_until(audience, scope, (now + LIFETIME).as_secs())
    }

    /// A token an instance of `project` presents to the launcher to read that project's own
    /// configuration (`crate::project_config`). Differs from [`Self::mint`] in direction only: the
    /// audience is the launcher, and `sub` names the project the bearer speaks for. One token per
    /// project, not per instance, because a remote provider materializes instances the launcher
    /// never names.
    pub fn mint_project(&self, project: &str) -> String {
        self.mint_for_launcher(project, Scope::Project)
    }

    /// A runtime's bootstrap token for one scope and generation — the `credential` of
    /// `ensure_runtime`, which the provider hands the runtime as `RAGBITS_RUNTIME_TOKEN`. The claims
    /// are the agent-image contract's table exactly: `aud: "host"`, `scope: "runtime"`, `sub` the
    /// project, `runtime` the scope id, `generation`, and a short `exp`. Every ensure mints a fresh
    /// one; a provider already running the scope at that generation ignores the body, so nothing
    /// needs to remember a token past the call that carried it.
    pub fn mint_runtime(&self, project: &str, scope_id: &str, generation: u64) -> String {
        let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default();
        self.mint_runtime_until(
            project,
            scope_id,
            generation,
            (now + RUNTIME_TOKEN_LIFETIME).as_secs(),
        )
    }

    fn mint_runtime_until(
        &self,
        project: &str,
        scope_id: &str,
        generation: u64,
        expires: u64,
    ) -> String {
        let payload = serde_json::json!({
            "aud": HOST_AUDIENCE,
            "scope": Scope::Runtime.as_str(),
            "sub": project,
            "runtime": scope_id,
            "generation": generation,
            "exp": expires,
        });
        self.sign_payload(&payload)
    }

    /// The one shape of a token addressed to the launcher: the project it speaks for in `sub`, and
    /// the scope naming which of the launcher's own surfaces it opens.
    fn mint_for_launcher(&self, project: &str, scope: Scope) -> String {
        let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default();
        let payload = serde_json::json!({
            "aud": LAUNCHER_AUDIENCE,
            "scope": scope.as_str(),
            "sub": project,
            "exp": (now + LAUNCHER_AUDIENCE_LIFETIME).as_secs(),
        });
        self.sign_payload(&payload)
    }

    /// The project a valid, unexpired project-scope token speaks for. Every field the payload
    /// carries is checked — the scope included, so a token minted for another of the launcher's own
    /// surfaces is not one of these — and anything malformed verifies as nothing.
    pub fn verify_project(&self, token: &str) -> Option<String> {
        self.verify_for_launcher(token, Scope::Project)
    }

    fn verify_for_launcher(&self, token: &str, scope: Scope) -> Option<String> {
        let (signed, signature) = token.rsplit_once('.')?;
        let signature = Signature::from_slice(&B64.decode(signature).ok()?).ok()?;
        self.key.verifying_key().verify(signed.as_bytes(), &signature).ok()?;
        let payload = signed.strip_prefix(&format!("{PREFIX}."))?;
        let payload: serde_json::Value = serde_json::from_slice(&B64.decode(payload).ok()?).ok()?;
        if payload.get("aud")?.as_str()? != LAUNCHER_AUDIENCE
            || payload.get("scope")?.as_str()? != scope.as_str()
        {
            return None;
        }
        let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_secs();
        if payload.get("exp")?.as_u64()? <= now {
            return None;
        }
        Some(payload.get("sub")?.as_str()?.to_owned())
    }

    pub fn mint_user(
        &self,
        audience: &str,
        identity: &crate::shared_auth::ApplicationIdentity,
    ) -> String {
        let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default();
        self.sign_payload(&serde_json::json!({"aud": audience, "scope": "application-user",
            "exp": (now + LIFETIME).as_secs(), "identity": identity}))
    }

    fn sign_payload(&self, payload: &serde_json::Value) -> String {
        let signed = format!("{PREFIX}.{}", B64.encode(payload.to_string()));
        format!("{signed}.{}", B64.encode(self.key.sign(signed.as_bytes()).to_bytes()))
    }

    /// [`Self::mint`] with the expiry supplied, so a test can pin one and compare the exact bytes
    /// against the published example — Ed25519 signatures are deterministic, so identical inputs
    /// must produce an identical token or the two ends of this format have drifted.
    fn mint_until(&self, audience: &str, scope: Scope, expires: u64) -> String {
        let payload = serde_json::json!({
            "aud": audience,
            "scope": scope.as_str(),
            "exp": expires,
        });
        self.sign_payload(&payload)
    }
}

/// The cipher for `RAGBITS_STATE_KEY`, or `None` when it is unset or empty. The key is
/// domain-separated through SHA-256, so the secret may be one the deployment already holds for
/// another purpose (an application may pass its database field-encryption key) without the two uses meeting.
fn state_cipher(secret: Option<String>) -> Result<Option<XChaCha20Poly1305>> {
    let Some(secret) = secret.filter(|secret| !secret.is_empty()) else {
        return Ok(None);
    };
    anyhow::ensure!(
        secret.len() >= STATE_KEY_MIN_LEN,
        "{ENV_STATE_KEY} must be at least {STATE_KEY_MIN_LEN} characters"
    );
    let key = Sha256::new()
        .chain_update(b"ragbits launcher state key v1\0")
        .chain_update(secret.as_bytes())
        .finalize();
    Ok(Some(XChaCha20Poly1305::new(&key)))
}

/// Seal `seed` for the `launcher_signing_seed` row; the row's name is the associated data, so a
/// sealed value moved under another key does not open.
fn seal(cipher: &XChaCha20Poly1305, seed: &str) -> String {
    let nonce = XChaCha20Poly1305::generate_nonce(&mut OsRng);
    let ciphertext = cipher
        .encrypt(&nonce, Payload { msg: seed.as_bytes(), aad: SEED_KEY.as_bytes() })
        .expect("a 43-byte seed is far below the cipher's message limit");
    let mut sealed = nonce.to_vec();
    sealed.extend_from_slice(&ciphertext);
    format!("{SEALED_PREFIX}{}", B64.encode(sealed))
}

fn unseal(cipher: &XChaCha20Poly1305, sealed: &str) -> Result<String> {
    let bytes = B64.decode(sealed).context("the sealed launcher signing key is not base64url")?;
    anyhow::ensure!(bytes.len() > 24, "the sealed launcher signing key is truncated");
    let (nonce, ciphertext) = bytes.split_at(24);
    let seed = cipher
        .decrypt(nonce.into(), Payload { msg: ciphertext, aad: SEED_KEY.as_bytes() })
        .map_err(|_| {
            anyhow::anyhow!(
                "the launcher signing key does not open with {ENV_STATE_KEY}; set the key it was \
                 sealed with"
            )
        })?;
    String::from_utf8(seed).context("the launcher signing key is not text")
}

#[cfg(test)]
mod tests {
    use super::*;
    use ed25519_dalek::VerifyingKey;

    fn identity() -> (tempfile::TempDir, LauncherIdentity) {
        let dir = tempfile::tempdir().unwrap();
        let registry = Registry::open_at(dir.path().join("registry.redb")).unwrap();
        let identity = LauncherIdentity::load_or_create(&registry).unwrap();
        (dir, identity)
    }

    /// A key nobody deploys: 00..1f, so the published example below is reproducible.
    fn example_key() -> LauncherIdentity {
        LauncherIdentity { key: SigningKey::from_bytes(&std::array::from_fn(|i| i as u8)) }
    }

    /// The published example is the wire format's only fixed point, and both ends of the format
    /// check themselves against it: this asserts the launcher still produces those exact bytes, and
    /// `tests/test_serve_auth.py` asserts a project still accepts them. Either side drifting alone
    /// fails here or there — which is the failure a hand-rolled token format otherwise saves for
    /// the first call in production.
    #[test]
    fn the_published_example_is_the_token_this_launcher_mints() {
        let example: serde_json::Value = serde_json::from_str(include_str!(
            "../../../contract/agent-image/v1/launcher-token.example.json"
        ))
        .unwrap();
        let identity = example_key();
        assert_eq!(identity.public_key(), example["public_key"]);
        assert_eq!(
            identity.mint_until(
                example["claims"]["aud"].as_str().unwrap(),
                Scope::Admin,
                example["claims"]["exp"].as_u64().unwrap(),
            ),
            example["token"]
        );
    }

    /// The agent-image contract's runtime-token example is a real token under a throwaway key; the
    /// launcher asserts it still mints those bytes for those claims, the host's verifier asserts it
    /// still accepts them (`contract/agent-image/v2.md`, *The runtime token*).
    #[test]
    fn the_published_runtime_token_is_the_one_this_launcher_mints() {
        use sha2::Digest;
        let example: serde_json::Value = serde_json::from_str(include_str!(
            "../../../contract/agent-image/v2/runtime-token.example.json"
        ))
        .unwrap();
        let seed: [u8; 32] =
            sha2::Sha256::digest(b"ragbits agent-image v2 runtime-token fixture (throwaway key)")
                .into();
        let identity = LauncherIdentity { key: SigningKey::from_bytes(&seed) };
        assert_eq!(identity.public_key(), example["public_key"]);
        let claims = &example["claims"];
        assert_eq!(
            identity.mint_runtime_until(
                claims["sub"].as_str().unwrap(),
                claims["runtime"].as_str().unwrap(),
                claims["generation"].as_u64().unwrap(),
                claims["exp"].as_u64().unwrap(),
            ),
            example["token"]
        );
        // And what a host will read out of a freshly minted one.
        let token = identity.mint_runtime("travel", "travel--stable--user--3b7a9d0e", 7);
        let payload = verify(&token, &identity.public_key()).unwrap();
        assert_eq!(payload["aud"], "host");
        assert_eq!(payload["scope"], "runtime");
        assert_eq!(payload["sub"], "travel");
        assert_eq!(payload["runtime"], "travel--stable--user--3b7a9d0e");
        assert_eq!(payload["generation"], 7);
        let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs();
        let exp = payload["exp"].as_u64().unwrap();
        assert!((now..=now + RUNTIME_TOKEN_LIFETIME.as_secs()).contains(&exp));
        // A runtime token is not a credential for the launcher's own surfaces.
        assert!(identity.verify_project(&token).is_none());
    }

    /// The verification a project performs, spelled out here so a change to the wire form has to
    /// break this test before it breaks every running agent.
    fn verify(token: &str, public_key: &str) -> Option<serde_json::Value> {
        let (signed, signature) = token.rsplit_once('.')?;
        let key = VerifyingKey::from_bytes(
            &<[u8; 32]>::try_from(B64.decode(public_key).unwrap()).unwrap(),
        )
        .unwrap();
        let signature =
            Signature::from_bytes(&<[u8; 64]>::try_from(B64.decode(signature).unwrap()).unwrap());
        key.verify(signed.as_bytes(), &signature).ok()?;
        let payload = signed.strip_prefix(&format!("{PREFIX}."))?;
        serde_json::from_slice(&B64.decode(payload).unwrap()).ok()
    }

    #[test]
    fn a_minted_token_names_its_instance_scope_and_expiry() {
        let (_dir, identity) = identity();
        let token = identity.mint("travel--blue-0", Scope::Admin);
        let payload = verify(&token, &identity.public_key()).expect("the launcher's own token");
        assert_eq!(payload["aud"], "travel--blue-0");
        assert_eq!(payload["scope"], "admin");
        let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs();
        let exp = payload["exp"].as_u64().unwrap();
        assert!((now..=now + LIFETIME.as_secs()).contains(&exp), "exp {exp} against now {now}");
    }

    /// The simulations extension accepts exactly these two scope strings; reading and running are
    /// separate credentials, so a token minted to poll a run cannot start or cancel one.
    #[test]
    fn simulation_tokens_carry_their_own_read_and_run_scopes() {
        let (_dir, identity) = identity();
        let public_key = identity.public_key();
        let read = verify(&identity.mint("travel", Scope::SimulationsRead), &public_key).unwrap();
        let run = verify(&identity.mint("travel", Scope::SimulationsRun), &public_key).unwrap();
        assert_eq!(read["scope"], "simulations-read");
        assert_eq!(run["scope"], "simulations-run");
    }

    #[test]
    fn feature_flag_tokens_carry_their_own_read_and_manage_scopes() {
        let (_dir, identity) = identity();
        let public_key = identity.public_key();
        let read = verify(&identity.mint("travel", Scope::FeaturesRead), &public_key).unwrap();
        let manage = verify(&identity.mint("travel", Scope::FeaturesManage), &public_key).unwrap();
        assert_eq!(read["scope"], "features-read");
        assert_eq!(manage["scope"], "features-manage");
    }

    #[test]
    fn app_config_tokens_carry_their_own_read_and_manage_scopes() {
        let (_dir, identity) = identity();
        let public_key = identity.public_key();
        let read = verify(&identity.mint("travel", Scope::ConfigRead), &public_key).unwrap();
        let manage = verify(&identity.mint("travel", Scope::ConfigManage), &public_key).unwrap();
        assert_eq!(read["scope"], "config-read");
        assert_eq!(manage["scope"], "config-manage");
    }

    #[test]
    fn a_tampered_payload_does_not_verify() {
        let (_dir, identity) = identity();
        let token = identity.mint("travel", Scope::Admin);
        let forged = format!(
            "{PREFIX}.{}.{}",
            B64.encode(r#"{"aud":"other","scope":"admin","exp":9999999999}"#),
            token.rsplit_once('.').unwrap().1
        );
        assert!(verify(&forged, &identity.public_key()).is_none());
    }

    /// The public key every running instance holds must still verify after a restart, or the first
    /// administration call to a surviving project fails.
    #[test]
    fn the_key_survives_reopening_the_registry() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("registry.redb");
        let first = {
            let registry = Registry::open_at(path.clone()).unwrap();
            LauncherIdentity::load_or_create(&registry).unwrap().public_key()
        };
        let registry = Registry::open_at(path).unwrap();
        let second = LauncherIdentity::load_or_create(&registry).unwrap();
        assert_eq!(first, second.public_key());
        assert!(verify(&second.mint("travel", Scope::Admin), &first).is_some());
    }

    fn cipher(secret: &str) -> Option<XChaCha20Poly1305> {
        state_cipher(Some(secret.to_owned())).unwrap()
    }

    const STATE_KEY: &str = "a-state-key-of-at-least-thirty-two-characters";

    /// With a state key, the stored row is ciphertext, and the key it holds is the same one on
    /// every boot.
    #[test]
    fn a_state_key_stores_the_seed_sealed() {
        let dir = tempfile::tempdir().unwrap();
        let registry = Registry::open_at(dir.path().join("registry.redb")).unwrap();
        let first = LauncherIdentity::load_or_create_with(&registry, cipher(STATE_KEY)).unwrap();
        assert!(registry.meta(SEED_KEY).unwrap().unwrap().starts_with(SEALED_PREFIX));
        let second = LauncherIdentity::load_or_create_with(&registry, cipher(STATE_KEY)).unwrap();
        assert_eq!(first.public_key(), second.public_key());
    }

    /// An upgrade seals the seed an earlier boot stored in plaintext, keeping the key every running
    /// instance already holds.
    #[test]
    fn a_plaintext_seed_is_sealed_in_place() {
        let dir = tempfile::tempdir().unwrap();
        let registry = Registry::open_at(dir.path().join("registry.redb")).unwrap();
        let before = LauncherIdentity::load_or_create_with(&registry, None).unwrap().public_key();
        assert!(!registry.meta(SEED_KEY).unwrap().unwrap().starts_with(SEALED_PREFIX));
        let after = LauncherIdentity::load_or_create_with(&registry, cipher(STATE_KEY)).unwrap();
        assert_eq!(before, after.public_key());
        assert!(registry.meta(SEED_KEY).unwrap().unwrap().starts_with(SEALED_PREFIX));
    }

    /// A sealed seed never opens without its key, and is never replaced by a fresh one.
    #[test]
    fn a_sealed_seed_without_its_key_refuses_to_boot() {
        let dir = tempfile::tempdir().unwrap();
        let registry = Registry::open_at(dir.path().join("registry.redb")).unwrap();
        LauncherIdentity::load_or_create_with(&registry, cipher(STATE_KEY)).unwrap();
        let sealed = registry.meta(SEED_KEY).unwrap();
        assert!(LauncherIdentity::load_or_create_with(&registry, None).is_err());
        let other = cipher("another-state-key-of-thirty-two-characters!");
        assert!(LauncherIdentity::load_or_create_with(&registry, other).is_err());
        assert_eq!(registry.meta(SEED_KEY).unwrap(), sealed);
    }

    #[test]
    fn a_short_state_key_is_refused_and_an_empty_one_is_unset() {
        assert!(state_cipher(Some("short".into())).is_err());
        assert!(state_cipher(Some(String::new())).unwrap().is_none());
    }
}
