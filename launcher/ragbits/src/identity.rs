//! The launcher's signing identity — how a project tells a real launcher call from any other one.
//!
//! A project exposes a few routes only its launcher may call — its user directory, and the
//! cross-tenant analytics read model. Authenticating those on co-location does not survive an
//! execution provider (ADR 0026): off one machine there is no shared loopback to appeal to, and
//! a per-boot secret handed to every project the launcher starts authenticates "some project on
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
use ed25519_dalek::{Signature, Signer, SigningKey, Verifier};

use crate::registry::Registry;

/// Token version, and the domain separator the signature covers (see [`LauncherIdentity::mint`]).
const PREFIX: &str = "ragbits1";

/// Where the private key lives: the launcher's own registry database, which only the running
/// launcher can open (ADR 0014).
const SEED_KEY: &str = "launcher_signing_seed";

/// How long a minted token stays valid: long enough for one call to complete on a slow environment,
/// short enough that capturing one buys little. Launcher and project need only agree on the clock
/// to within the verifier's leeway, which NTP-synced hosts do.
const LIFETIME: Duration = Duration::from_secs(60);

/// The audience of a token an instance presents *to* the launcher (aggregate scope). Fixed, so a
/// token minted for one instance's routes can never double as a credential for the launcher's.
const LAUNCHER_AUDIENCE: &str = "launcher";

/// How long a launcher-audience token lives (aggregate and project scope alike). It is handed to an instance once, in its environment, and
/// a provider may keep that instance running unattended for a long time; the launcher re-mints
/// on every start (local) or apply (remote), so a long lifetime costs nothing but bounds the
/// damage of a leaked one. A project restarted less than yearly is a project restarted.
const AGGREGATE_LIFETIME: Duration = Duration::from_secs(365 * 24 * 3600);

/// What a token authorizes. Each launcher-only route on a project accepts exactly one scope, so a
/// token minted for one of them is not a credential for the rest.
#[derive(Clone, Copy, Debug)]
pub enum Scope {
    /// The project's user directory: read and amend who may use it.
    Admin,
    /// The project's analytics read model, which spans every tenant in its database.
    Analytics,
    AnalyticsQuery,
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
    SimulationsRead,
    SimulationsRun,
    /// The launcher's own aggregate API, called *by* an instance (`crate::aggregate`). Its
    /// audience is the launcher rather than an instance.
    Aggregate,
    /// The launcher's per-project configuration, read *by* an instance — today the annotation
    /// dimensions an operator configured. Audience the launcher, like `Aggregate`, and read-only:
    /// an instance asks what it was told to run, it never writes what it was told.
    Project,
    /// An instance's annotation surface: classify one sample under a draft dimension, and report
    /// what the loaded dimensions are actually doing. The opposite direction from `Project` — the
    /// launcher calls the instance — and its own scope rather than a widening of `Analytics`,
    /// because it spends the project's model budget and `Analytics` reads a database.
    Annotations,
}

impl Scope {
    fn as_str(self) -> &'static str {
        match self {
            Self::Admin => "admin",
            Self::Analytics => "analytics",
            Self::AnalyticsQuery => "analytics-query",
            Self::WorkflowsRead => "workflows-read",
            Self::WorkflowsManage => "workflows-manage",
            Self::WorkflowsRun => "workflows-run",
            Self::PermissionsRead => "permissions-read",
            Self::PermissionsManage => "permissions-manage",
            Self::SimulationsRead => "simulations-read",
            Self::SimulationsRun => "simulations-run",
            Self::Aggregate => "aggregate",
            Self::Project => "project",
            Self::Annotations => "annotations",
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
    pub fn load_or_create(registry: &Registry) -> Result<Self> {
        let seed = registry.meta_or_insert_with(SEED_KEY, || {
            B64.encode(std::array::from_fn::<u8, 32, _>(|_| rand::random::<u8>()))
        })?;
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

    /// A token an instance of `project` presents to the launcher's aggregate API. Differs from
    /// [`Self::mint`] in direction only: the audience is the launcher, and `sub` names the
    /// project every row and lease the bearer touches is scoped by. One token per project, not
    /// per instance, because a remote provider materializes instances the launcher never names —
    /// what the fence between instances of one project protects is correctness under a race,
    /// not one instance from another (`crate::aggregate`).
    pub fn mint_aggregate(&self, project: &str) -> String {
        self.mint_for_launcher(project, Scope::Aggregate)
    }

    /// A token an instance of `project` presents to the launcher to read that project's own
    /// configuration (`crate::project_config`). Same direction and lifetime as
    /// [`Self::mint_aggregate`] and deliberately a *separate* credential: the aggregate token is
    /// handed out only where an aggregate is configured, and widening its meaning would make a
    /// deployment's choice about replication decide whether an operator can configure anything.
    pub fn mint_project(&self, project: &str) -> String {
        self.mint_for_launcher(project, Scope::Project)
    }

    /// The one shape of a token addressed to the launcher: the project it speaks for in `sub`, and
    /// the scope naming which of the launcher's own surfaces it opens.
    fn mint_for_launcher(&self, project: &str, scope: Scope) -> String {
        let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default();
        let payload = serde_json::json!({
            "aud": LAUNCHER_AUDIENCE,
            "scope": scope.as_str(),
            "sub": project,
            "exp": (now + AGGREGATE_LIFETIME).as_secs(),
        });
        self.sign_payload(&payload)
    }

    /// Verify a token against the launcher's own key and return the project it names — only for
    /// an unexpired aggregate-scope token whose audience is the launcher. Every field the
    /// payload carries is checked, and anything malformed verifies as nothing.
    pub fn verify_aggregate(&self, token: &str) -> Option<String> {
        self.verify_for_launcher(token, Scope::Aggregate)
    }

    /// The project a valid, unexpired project-scope token speaks for. An aggregate token is not
    /// one of these and vice versa: the scope is checked, so the surface a token opens is the one
    /// it was minted for.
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
}
