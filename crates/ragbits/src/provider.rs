//! The execution-provider seam: how the launcher brings a project's processes into existence
//! without knowing what kind of environment it is talking to (@nb/adr/0031).
//!
//! Four duties are the core of the contract, and every provider answers all four: **create** an
//! instance of a project, **address** it so the proxy knows where to dial, report its **health**,
//! and **terminate** it.
//!
//! An enum rather than a trait object, because there are exactly two implementations and never
//! more: projects as child processes of the launcher ([`Provider::Local`], see [`local`]),
//! and one HTTP client speaking the wire contract, which serves every remote environment.
//!
//! The launcher stays the consumer — it routes, owns the registry, and decides which cohort reaches
//! which instance. A provider reports what exists and where; it never load-balances.

use std::collections::HashMap;
use std::sync::Arc;
use std::time::Duration;

use anyhow::Result;
use tokio::sync::RwLock;

use crate::config::{Config, ProjectRecord};
use crate::provider::local::LocalProvider;
use crate::provider::remote::RemoteProvider;
use crate::routing::Instance;

pub mod contract;
pub mod local;
pub mod remote;

/// What a provider reports when asked about a project's health. Serialized by the admin API, so
/// the variant names are wire shape.
#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum ProjectState {
    Stopped,
    Starting,
    Healthy,
}

/// How long the launcher waits on a provider's instances.
///
/// A child process on loopback and a pod across a cluster network are orders of magnitude apart, so
/// the provider supplies these instead of each call site assuming one of the two.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Timeouts {
    /// Per-candidate pre-connect probe when the proxy picks among instances.
    pub reachability: Duration,
    /// How long a single `/health` request may take.
    pub health: Duration,
    /// How long a freshly created instance has to answer `/health` before it counts as failed.
    pub startup: Duration,
}

impl Timeouts {
    /// Tuned for a process on this machine: a loopback connect that has not landed in 250 ms is
    /// not going to, while `startup` is generous because a cold `uv run` resolves an environment
    /// before it binds.
    pub const LOOPBACK: Self = Self {
        reachability: Duration::from_millis(250),
        health: Duration::from_secs(2),
        startup: Duration::from_secs(30),
    };
}

/// The active execution provider. Chosen before boot and fixed for the process lifetime: needing a
/// second environment means a second ragbits deployment, not a runtime switch.
pub enum Provider {
    Local(Arc<LocalProvider>),
    /// One HTTP client speaking the wire contract to a service elsewhere (see [`remote`]).
    Remote(Arc<RemoteProvider>),
}

impl Provider {
    pub fn local(local: Arc<LocalProvider>) -> Self {
        Self::Local(local)
    }

    pub fn remote(remote: Arc<RemoteProvider>) -> Self {
        Self::Remote(remote)
    }

    /// Stable id of the active provider (`local`, `kubernetes`, ...), for logs and the admin
    /// surface. A remote provider's is whatever its `get_info` said.
    pub fn name(&self) -> &str {
        match self {
            Self::Local(_) => "local",
            Self::Remote(remote) => &remote.info().provider,
        }
    }

    /// `get_info`: which provider this is and which contract revision it speaks.
    pub fn info(&self) -> contract::ProviderInfo {
        match self {
            Self::Local(_) => contract::ProviderInfo {
                provider: "local".to_string(),
                contract_version: contract::VERSION,
            },
            Self::Remote(remote) => remote.info().clone(),
        }
    }

    /// `get_capabilities`: what this provider honours beyond the four core duties.
    pub fn capabilities(&self) -> contract::Capabilities {
        match self {
            Self::Local(_) => LocalProvider::CAPABILITIES,
            Self::Remote(remote) => remote.capabilities(),
        }
    }

    /// `get_registration_schema`: what this provider's half of a spec may contain, so one
    /// registration form can serve every environment.
    pub fn registration_schema(&self) -> contract::RegistrationSchema {
        match self {
            Self::Local(_) => LocalProvider::registration_schema(),
            Self::Remote(remote) => remote.registration_schema(),
        }
    }

    /// Turn a registration request into a registry record.
    ///
    /// The launcher's half is checked by `config::validate_spec`. The provider's half is validated
    /// against the schema the provider itself publishes, and then interpreted by the provider alone —
    /// so adding an environment never adds a field to this binary's vocabulary.
    pub fn resolve(
        &self,
        registry: &Config,
        spec: crate::config::ProjectSpec,
    ) -> Result<(String, ProjectRecord)> {
        crate::config::validate_spec(registry, &spec)?;
        contract::check_against(&self.registration_schema().config_schema, &spec.config)?;
        match self {
            Self::Local(_) => LocalProvider::resolve(registry, spec),
            Self::Remote(_) => RemoteProvider::resolve(spec),
        }
    }

    /// Refuse a registry record this provider cannot honour, naming the provider and the field.
    ///
    /// Never accepted-and-ignored: dropping a resource limit locally would be harmless, but
    /// dropping a secret reference would start an agent without credentials its author believes it
    /// received.
    pub fn check_supported(&self, name: &str, record: &ProjectRecord) -> Result<()> {
        let provider = self.name();
        let capabilities = self.capabilities();
        if !capabilities.revisions && record.revisions.len() > 1 {
            anyhow::bail!(
                "execution provider {provider:?} cannot honour `revisions`: project {name:?} \
                 declares {} of them",
                record.revisions.len()
            );
        }
        if !capabilities.scaling {
            for revision in &record.revisions {
                if revision.replicas > 1 {
                    anyhow::bail!(
                        "execution provider {provider:?} cannot honour `replicas`: project \
                         {name:?} revision {:?} asks for {}",
                        revision.id,
                        revision.replicas
                    );
                }
            }
        }
        // `build`, `storage` and `secrets` gate fields of a spec's opaque `config` half, which the
        // registry does not carry yet; they are checked against the registration schema when it
        // does.
        Ok(())
    }

    /// The budgets the launcher applies to this provider's instances.
    pub fn timeouts(&self) -> Timeouts {
        match self {
            Self::Local(_) => LocalProvider::TIMEOUTS,
            Self::Remote(remote) => remote.timeouts(),
        }
    }

    /// Bring every instance of a project into existence. Idempotent per instance: one already
    /// running is left alone.
    pub async fn start(&self, name: &str, record: &ProjectRecord) -> Result<()> {
        match self {
            Self::Local(local) => local.start(name, record).await,
            Self::Remote(remote) => remote.start(name, record).await,
        }
    }

    /// Where this project's instances currently answer. The **addressing** duty, and the input the
    /// routing algorithm folds a cohort key into.
    pub async fn list_instances(&self, name: &str, record: &ProjectRecord) -> Vec<Instance> {
        match self {
            Self::Local(local) => local.list_instances(name, record).await,
            Self::Remote(remote) => remote.list_instances(name, record).await,
        }
    }

    pub async fn state(&self, name: &str, record: &ProjectRecord) -> ProjectState {
        match self {
            Self::Local(local) => local.state(name, record).await,
            Self::Remote(remote) => remote.state(name, record).await,
        }
    }

    /// `get_project_status` in full, for the parts of the launcher that read more than the state
    /// (the revision images a remote provider reports). The local provider has none to report.
    pub async fn status(&self, name: &str) -> Result<Option<contract::ProjectStatus>> {
        match self {
            Self::Local(_) => Ok(None),
            Self::Remote(remote) => remote.status(name).await.map(Some),
        }
    }

    pub async fn await_healthy(&self, name: &str, record: &ProjectRecord) -> Result<()> {
        match self {
            Self::Local(local) => local.await_healthy(name, record).await,
            Self::Remote(remote) => remote.await_healthy(name, record).await,
        }
    }

    /// A reachable instance for launcher-to-project administration calls. The instance, not just
    /// its address: a token is minted for one instance id, so the caller needs both.
    pub async fn healthy_upstream(&self, name: &str, record: &ProjectRecord) -> Option<Instance> {
        match self {
            Self::Local(local) => local.healthy_upstream(name, record).await,
            Self::Remote(remote) => remote.healthy_upstream(name, record).await,
        }
    }

    /// Whether one instance answers `/health` right now.
    pub async fn instance_healthy(&self, instance: &Instance) -> bool {
        match self {
            Self::Local(local) => local.instance_healthy(instance).await,
            Self::Remote(remote) => remote.instance_healthy(instance).await,
        }
    }

    /// Terminate every instance of a project. Reports whether anything was running.
    pub async fn stop(&self, name: &str, record: &ProjectRecord) -> Result<bool> {
        match self {
            Self::Local(local) => local.stop(name, record).await,
            Self::Remote(remote) => remote.stop(name, record).await,
        }
    }

    /// The project is leaving the registry: end its instances. Locally that is `stop` — the files
    /// and state directories stay, unregistering is not deleting data. Remotely it is
    /// `delete_project`, which the contract defines as the only removal there is, storage
    /// included; a project absent from the registry is otherwise never an instruction to delete.
    pub async fn remove(&self, name: &str, record: &ProjectRecord) -> Result<bool> {
        match self {
            Self::Local(local) => local.stop(name, record).await,
            Self::Remote(remote) => remote.remove(name).await,
        }
    }

    /// Terminate everything this provider owns — the launcher's own shutdown path. Only the local
    /// provider owns anything: a remote environment's workloads outlive the launcher by design.
    pub async fn stop_all(&self) {
        match self {
            Self::Local(local) => local.stop_all().await,
            Self::Remote(_) => {}
        }
    }
}

/// How often the background refresh re-asks the provider what exists.
pub const REFRESH_INTERVAL: std::time::Duration = std::time::Duration::from_secs(10);

/// The launcher's view of which instances exist, so routing never calls the provider on a request
/// path.
///
/// `proxy_to_agent` consults candidates for every proxied request, including the start of every SSE
/// stream; asking the provider there would put a round trip in front of user traffic the moment a
/// provider stops being in-process. Refreshed when the registry changes and on
/// [`REFRESH_INTERVAL`] — a request only reads.
///
/// A miss asks the provider once and records the answer, so a just-registered project is reachable
/// before the next refresh lands.
#[derive(Clone, Default)]
pub struct InstanceView {
    inner: Arc<RwLock<HashMap<String, Vec<Instance>>>>,
}

impl InstanceView {
    /// The recorded instances for a project, or `None` when nothing has been recorded yet.
    pub async fn peek(&self, name: &str) -> Option<Vec<Instance>> {
        self.inner.read().await.get(name).cloned()
    }

    /// Instances for a project, asking the provider and recording the answer on a miss.
    pub async fn get(
        &self,
        provider: &Provider,
        name: &str,
        record: &ProjectRecord,
    ) -> Vec<Instance> {
        if let Some(instances) = self.peek(name).await {
            return instances;
        }
        let instances = provider.list_instances(name, record).await;
        self.record(name, instances.clone()).await;
        instances
    }

    pub async fn record(&self, name: &str, instances: Vec<Instance>) {
        self.inner.write().await.insert(name.to_string(), instances);
    }

    /// Re-ask the provider about one project.
    pub async fn refresh(&self, provider: &Provider, name: &str, record: &ProjectRecord) {
        let instances = provider.list_instances(name, record).await;
        self.record(name, instances).await;
    }

    /// Re-ask the provider about every registered project, and drop what is no longer registered.
    pub async fn refresh_all(&self, provider: &Provider, config: &Config) {
        let mut fresh = HashMap::with_capacity(config.projects.len());
        for (name, record) in &config.projects {
            fresh.insert(name.clone(), provider.list_instances(name, record).await);
        }
        *self.inner.write().await = fresh;
    }
}
