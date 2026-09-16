//! The **remote execution provider**: one HTTP client speaking `contract/execution-provider/v1.md`
//! to a service that brings a project's instances into existence somewhere other than this machine
//! (ADR 0026). It serves every remote environment — Kubernetes first — and it is the only
//! code in the launcher that knows the contract's URLs.
//!
//! Three things are settled at boot, once, in [`RemoteProvider::connect`]: who the provider is and
//! that it speaks this launcher's contract version (a mismatch is a boot failure, never a surprise
//! on the first `apply_project`), what it can honour, and what its half of a registration may
//! contain. After that every duty is a request: `start` is `apply_project`, `list_instances` and
//! `state` read the provider's inventory, `remove` is `delete_project`.
//!
//! What this provider deliberately does **not** do: load-balance (it reads addresses back and hands
//! them to `routing`), interpret `config` (it stores and forwards it), or tear anything down when
//! the launcher exits — the workloads are the environment's, and a launcher restart that deleted
//! them would be the outage the seam exists to prevent.

use std::collections::BTreeMap;
use std::sync::Arc;
use std::time::Duration;

use anyhow::{bail, Context, Result};
use http_body_util::BodyExt;
use hyper::header::{ACCEPT, AUTHORIZATION, CONTENT_TYPE};
use hyper::{Method, Request, StatusCode};
use hyper_util::client::legacy::Client;
use hyper_util::rt::TokioExecutor;
use tracing::{info, warn};

use crate::brand;
use crate::config::{ProjectRecord, RemoteProviderConfig};
use crate::provider::contract::{
    self, Capabilities, InstanceList, ProjectStatus, ProviderInfo, RegistrationSchema, RevisionSpec,
};
use crate::provider::contract_v3;
use crate::provider::{ProjectState, Timeouts};
use crate::routing::Instance;
use crate::upstream::{probe_health, Upstream};

type ControlClient =
    Client<hyper_rustls::HttpsConnector<hyper_util::client::legacy::connect::HttpConnector>, Body>;
type Body = http_body_util::Full<bytes::Bytes>;

/// How long one control-plane call may take unless the configuration says otherwise. Generous for
/// a request that only records desired state, because a provider may be talking to an API server
/// of its own; convergence is never awaited in a request.
const DEFAULT_REQUEST_TIMEOUT: Duration = Duration::from_secs(15);

/// How often `await_healthy` re-asks `get_project_status`.
const CONVERGENCE_POLL: Duration = Duration::from_secs(2);

/// A non-2xx answer from the provider, carrying the contract's error envelope when the body had one.
#[derive(Debug)]
pub struct ProviderError {
    pub status: StatusCode,
    pub code: String,
    pub message: String,
    pub field: Option<String>,
    /// Present on a version 3 `stale_generation` refusal: the generation the scope is at.
    pub current_generation: Option<u64>,
}

impl std::fmt::Display for ProviderError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{} ({}): {}", self.code, self.status.as_u16(), self.message)?;
        if let Some(field) = &self.field {
            write!(f, " [at {field}]")?;
        }
        Ok(())
    }
}

impl std::error::Error for ProviderError {}

pub struct RemoteProvider {
    base: String,
    credential: Option<String>,
    request_timeout: Duration,
    timeouts: Timeouts,
    control: ControlClient,
    /// Dials the instances the provider reports, for `/health` probes.
    agents: crate::proxy::HttpClient,
    identity: Arc<crate::identity::LauncherIdentity>,
    project_config: crate::project_config::ProjectHandoff,
    server_port: u16,
    public_url: Option<String>,
    info: ProviderInfo,
    capabilities: Capabilities,
    schema: RegistrationSchema,
}

impl RemoteProvider {
    /// Budgets for an instance that is a pod across a cluster network, or further: a connect that
    /// has not landed in a second is a node problem, one `/health` gets five, and a freshly
    /// applied project may have an image to pull and a volume to bind before it answers.
    pub const TIMEOUTS: Timeouts = Timeouts {
        reachability: Duration::from_secs(1),
        health: Duration::from_secs(5),
        startup: Duration::from_secs(600),
    };

    /// Reach the provider and settle the three boot-time facts. Fails — and so fails boot — when
    /// the provider is unreachable, refuses the credential, or speaks another contract version.
    pub async fn connect(
        config: &RemoteProviderConfig,
        agents: crate::proxy::HttpClient,
        server_port: u16,
        identity: Arc<crate::identity::LauncherIdentity>,
        project_config: crate::project_config::ProjectHandoff,
        public_url: Option<String>,
    ) -> Result<Arc<Self>> {
        config.validate()?;
        let https = hyper_rustls::HttpsConnectorBuilder::new()
            .with_webpki_roots()
            .https_or_http()
            .enable_http1()
            .build();
        let control = Client::builder(TokioExecutor::new()).build(https);
        let overrides = &config.timeouts;
        let timeouts = Timeouts {
            reachability: overrides
                .reachability_ms
                .map_or(Self::TIMEOUTS.reachability, Duration::from_millis),
            health: overrides.health_ms.map_or(Self::TIMEOUTS.health, Duration::from_millis),
            startup: overrides.startup_s.map_or(Self::TIMEOUTS.startup, Duration::from_secs),
        };
        let mut provider = Self {
            base: config.url.trim_end_matches('/').to_string(),
            credential: config.credential(),
            request_timeout: overrides
                .request_s
                .map_or(DEFAULT_REQUEST_TIMEOUT, Duration::from_secs),
            timeouts,
            control,
            agents,
            identity,
            project_config,
            server_port,
            public_url,
            info: ProviderInfo { provider: String::new(), contract_version: 0, registry: None },
            capabilities: Capabilities {
                storage: false,
                secrets: false,
                scaling: false,
                revisions: false,
            },
            schema: RegistrationSchema { config_schema: serde_json::Value::Null },
        };

        let info: ProviderInfo = provider
            .get("/v1/info")
            .await
            .with_context(|| format!("reaching the execution provider at {}", provider.base))?;
        if info.contract_version != contract::VERSION {
            bail!(
                "execution provider at {} speaks contract version {}; this launcher speaks version {}",
                provider.base,
                info.contract_version,
                contract::VERSION
            );
        }
        provider.capabilities = provider.get("/v1/capabilities").await?;
        provider.schema = provider.get("/v1/registration-schema").await?;
        // Refuse a schema the launcher could not validate against, now rather than at the first
        // registration: `check_against` would report it then, but the deployment should not boot.
        jsonschema::validator_for(&provider.schema.config_schema)
            .map_err(|err| anyhow::anyhow!("the provider publishes an invalid schema: {err}"))?;
        info!(
            provider = %info.provider,
            url = %provider.base,
            contract_version = info.contract_version,
            "execution provider connected"
        );
        provider.info = info;
        Ok(Arc::new(provider))
    }

    pub fn info(&self) -> &ProviderInfo {
        &self.info
    }

    pub fn capabilities(&self) -> Capabilities {
        self.capabilities
    }

    pub fn registration_schema(&self) -> RegistrationSchema {
        self.schema.clone()
    }

    pub fn timeouts(&self) -> Timeouts {
        self.timeouts
    }

    /// Turn a registration into a registry record: the launcher's half into the record's own
    /// fields, the provider's half stored verbatim under `config` for `apply_project` to forward.
    /// Nothing here touches this machine — no path to canonicalize, no port to allocate — which is
    /// the whole difference from the local provider's `resolve`.
    pub fn resolve(spec: crate::config::ProjectSpec) -> Result<(String, ProjectRecord)> {
        let record = ProjectRecord {
            path: Default::default(),
            framework: String::new(),
            command: Vec::new(),
            port: 0,
            socket: None,
            autostart: spec.autostart,
            env_file: None,
            env: spec.env,
            domain: spec.domain,
            revisions: Vec::new(),
            config: spec.config,
        };
        Ok((spec.name, record))
    }

    /// The `apply_project` body for a registry record: the implicit single revision or each
    /// declared one, the registry's `env` plus the two per-launcher facts a project needs to
    /// recognize its launcher, and the provider half — the revision's own when it has one, else
    /// the project's (a project-wide default the launcher expands, as the contract allows).
    pub fn spec_for(&self, name: &str, record: &ProjectRecord) -> contract::ProjectSpec {
        let mut env: BTreeMap<String, String> = record.env.clone();
        env.insert(brand::ENV_LAUNCHER.to_string(), "1".to_string());
        env.insert(brand::ENV_LAUNCHER_PUBLIC_KEY.to_string(), self.identity.public_key());
        for (key, value) in self.project_config.env_for(name) {
            env.insert(key.to_string(), value);
        }
        let revisions = if record.revisions.is_empty() {
            vec![RevisionSpec {
                revision_id: crate::routing::IMPLICIT_REVISION.to_string(),
                replicas: 1,
                env: env.clone(),
                config: record.config.clone(),
            }]
        } else {
            record
                .revisions
                .iter()
                .map(|revision| RevisionSpec {
                    revision_id: revision.id.clone(),
                    replicas: revision.replicas,
                    env: env.clone(),
                    config: if revision.config.is_null() {
                        record.config.clone()
                    } else {
                        revision.config.clone()
                    },
                })
                .collect()
        };
        contract::ProjectSpec {
            project_id: name.to_string(),
            base_url: crate::config::chat_url_at(
                name,
                record,
                self.server_port,
                self.public_url.as_deref(),
            ),
            revisions,
        }
    }

    /// `apply_project`: declare the project's desired state. Returns as soon as the provider has
    /// recorded it; convergence is `await_healthy`'s business.
    pub async fn start(&self, name: &str, record: &ProjectRecord) -> Result<()> {
        let spec = self.spec_for(name, record);
        self.send::<()>(Method::PUT, &format!("/v1/projects/{name}"), Some(&spec))
            .await
            .with_context(|| format!("applying project {name:?} to the execution provider"))?;
        Ok(())
    }

    /// The addressing duty: the provider's inventory, narrowed to instances the environment calls
    /// ready — the only ones routing may pick — each dialled at the endpoint it was reported
    /// under. A project the provider has not been handed yet has none; an unreachable provider
    /// yields none rather than an error, and the view keeps its last answer until a refresh
    /// succeeds.
    pub async fn list_instances(&self, name: &str, _record: &ProjectRecord) -> Vec<Instance> {
        match self.fetch_instances(name).await {
            Ok(list) => list
                .instances
                .into_iter()
                .filter(|report| report.ready)
                .map(|report| Instance {
                    id: report.instance_id,
                    revision: report.revision_id,
                    replica: report.replica,
                    upstream: Upstream::Url(report.endpoint),
                })
                .collect(),
            Err(err) if is_not_found(&err) => Vec::new(),
            Err(err) => {
                warn!(project = name, "listing instances failed: {err:#}");
                Vec::new()
            }
        }
    }

    /// Every instance as reported, ready or not — the operator surface's view.
    pub async fn fetch_instances(&self, name: &str) -> Result<InstanceList> {
        self.get(&format!("/v1/projects/{name}/instances")).await
    }

    pub async fn status(&self, name: &str) -> Result<ProjectStatus> {
        self.get(&format!("/v1/projects/{name}/status")).await
    }

    /// The provider's verdict on the project. `not_found` is `Stopped` — a project the provider
    /// has never been handed is not running, not an error; an unreachable provider is reported
    /// the same way and logged, because an admin listing must not fail on one call.
    pub async fn state(&self, name: &str, _record: &ProjectRecord) -> ProjectState {
        match self.status(name).await {
            Ok(status) => status.state,
            Err(err) if is_not_found(&err) => ProjectState::Stopped,
            Err(err) => {
                warn!(project = name, "reading project status failed: {err:#}");
                ProjectState::Stopped
            }
        }
    }

    /// Poll `get_project_status` until the project is healthy, within the startup budget.
    pub async fn await_healthy(&self, name: &str, _record: &ProjectRecord) -> Result<()> {
        let started = tokio::time::Instant::now();
        loop {
            let status = self.status(name).await?;
            if status.state == ProjectState::Healthy {
                info!(project = name, "project healthy");
                return Ok(());
            }
            if started.elapsed() > self.timeouts.startup {
                let progress: Vec<String> = status
                    .revisions
                    .iter()
                    .map(|r| format!("{} {}/{}", r.revision_id, r.ready, r.desired))
                    .collect();
                bail!(
                    "project {name:?} did not become healthy within {:?} (ready/desired: {})",
                    self.timeouts.startup,
                    progress.join(", ")
                );
            }
            tokio::time::sleep(CONVERGENCE_POLL).await;
        }
    }

    /// The first ready instance that also answers the launcher's own `/health` probe: the
    /// environment's verdict and this launcher's reach are two checks, and both stay.
    pub async fn healthy_upstream(&self, name: &str, record: &ProjectRecord) -> Option<Instance> {
        for instance in self.list_instances(name, record).await {
            if probe_health(&self.agents, &instance.upstream, self.timeouts.health).await {
                return Some(instance);
            }
        }
        None
    }

    pub async fn instance_healthy(&self, instance: &Instance) -> bool {
        probe_health(&self.agents, &instance.upstream, self.timeouts.health).await
    }

    /// The contract has no stop that keeps storage: `delete_project` removes the workloads *and*
    /// their data, and dropping a revision from the spec does the same. So "stop" — which locally
    /// ends the processes and leaves every state directory alone — is refused here rather than
    /// mapped onto a call that destroys what the operator expected to keep.
    pub async fn stop(&self, name: &str, _record: &ProjectRecord) -> Result<bool> {
        bail!(
            "execution provider {:?} cannot stop project {name:?} without deleting its storage: \
             drain it to zero weight to keep the data, or remove the project to delete it",
            self.info.provider
        )
    }

    /// `delete_project`: the project leaves the launcher's registry, so its workloads and their
    /// storage go too. `204` for a project the provider never had counts as done.
    pub async fn remove(&self, name: &str) -> Result<bool> {
        self.send::<()>(Method::DELETE, &format!("/v1/projects/{name}"), None::<&()>)
            .await
            .with_context(|| format!("deleting project {name:?} at the execution provider"))?;
        Ok(true)
    }

    // ---- Contract version 3: the scoped-runtime calls (`contract_v3`), consumed by
    // `crate::scheduler`. Served under `/v3/` by a provider that has moved to version 3 while
    // still answering the project calls above under `/v1/` (the contract's rollout order). Errors
    // are `ProviderError`s; the scheduler sorts them by code.

    /// `ensure_runtime`: `PUT .../runtimes/{scope_id}` with the scope's desired state.
    pub async fn ensure_runtime(
        &self,
        project: &str,
        scope_id: &str,
        request: &contract_v3::EnsureRuntimeRequest,
    ) -> Result<contract_v3::ScopeStatus> {
        let path =
            format!("{}/projects/{project}/runtimes/{scope_id}", contract_v3::RUNTIME_CALLS_PREFIX);
        match self.send(Method::PUT, &path, Some(request)).await? {
            Some(status) => Ok(status),
            None => bail!("PUT {path}: the provider answered with no body"),
        }
    }

    /// `get_capabilities` as version 3 answers it — the scheduler's mode discovery. Separate from
    /// the cached version 2 answer this launcher settles at boot: a provider may serve both
    /// versions during a rollout, and only the version 3 document lists `modes`.
    pub async fn capabilities_v3(&self) -> Result<contract_v3::Capabilities> {
        self.get::<contract_v3::Capabilities>(&format!(
            "{}/capabilities",
            contract_v3::RUNTIME_CALLS_PREFIX
        ))
        .await
        .with_context(|| {
            format!(
                "reading contract version {} capabilities from {}",
                contract_v3::RUNTIME_CALLS_VERSION,
                self.base
            )
        })
    }

    /// `inspect_runtime`: the scope as the provider has it; `not_found` once it is gone.
    pub async fn inspect_runtime(
        &self,
        project: &str,
        scope_id: &str,
    ) -> Result<contract_v3::ScopeStatus> {
        self.get(&format!(
            "{}/projects/{project}/runtimes/{scope_id}",
            contract_v3::RUNTIME_CALLS_PREFIX
        ))
        .await
    }

    /// `list_runtimes`: every scope of the project, the reconciliation input.
    pub async fn list_runtimes(&self, project: &str) -> Result<contract_v3::RuntimeList> {
        self.get(&format!("{}/projects/{project}/runtimes", contract_v3::RUNTIME_CALLS_PREFIX))
            .await
    }

    /// `drain_runtime`: `202` with the deadline; `202` again for a scope already draining or gone.
    pub async fn drain_runtime(
        &self,
        project: &str,
        scope_id: &str,
        request: contract_v3::DrainRequest,
    ) -> Result<contract_v3::DrainResponse> {
        let path = format!(
            "{}/projects/{project}/runtimes/{scope_id}/drain",
            contract_v3::RUNTIME_CALLS_PREFIX
        );
        match self.send(Method::POST, &path, Some(&request)).await? {
            Some(response) => Ok(response),
            None => bail!("POST {path}: the provider answered with no body"),
        }
    }

    /// `terminate_runtime`: immediate, `204` for a scope already gone; the optional generation
    /// is the guard against a scheduler that has since been replaced.
    pub async fn terminate_runtime(
        &self,
        project: &str,
        scope_id: &str,
        generation: Option<u64>,
    ) -> Result<()> {
        let mut path =
            format!("{}/projects/{project}/runtimes/{scope_id}", contract_v3::RUNTIME_CALLS_PREFIX);
        if let Some(generation) = generation {
            path.push_str(&format!("?generation={generation}"));
        }
        self.send::<()>(Method::DELETE, &path, None::<&()>).await?;
        Ok(())
    }

    async fn get<T: serde::de::DeserializeOwned>(&self, path: &str) -> Result<T> {
        match self.send::<T>(Method::GET, path, None::<&()>).await? {
            Some(value) => Ok(value),
            None => bail!("GET {path}: the provider answered with no body"),
        }
    }

    /// One contract call. The credential goes on every request unchanged; a non-2xx answer becomes
    /// a [`ProviderError`] carrying the envelope, or the raw status when the body is not one.
    async fn send<T: serde::de::DeserializeOwned>(
        &self,
        method: Method,
        path: &str,
        body: Option<&impl serde::Serialize>,
    ) -> Result<Option<T>> {
        let uri: hyper::Uri = format!("{}{path}", self.base).parse()?;
        let mut request =
            Request::builder().method(method.clone()).uri(uri).header(ACCEPT, "application/json");
        if let Some(credential) = &self.credential {
            request = request.header(AUTHORIZATION, credential);
        }
        let request = match body {
            Some(body) => request
                .header(CONTENT_TYPE, "application/json")
                .body(Body::from(serde_json::to_vec(body)?))?,
            None => request.body(Body::default())?,
        };
        let response = tokio::time::timeout(self.request_timeout, self.control.request(request))
            .await
            .map_err(|_| {
                anyhow::anyhow!("{method} {path}: no answer within {:?}", self.request_timeout)
            })?
            .with_context(|| format!("{method} {path}"))?;
        let status = response.status();
        let bytes = response.into_body().collect().await?.to_bytes();
        if !status.is_success() {
            // The version 3 envelope is version 2's plus one optional field, so it parses both.
            let error = match serde_json::from_slice::<contract_v3::ErrorEnvelope>(&bytes) {
                Ok(envelope) => ProviderError {
                    status,
                    code: envelope.error.code,
                    message: envelope.error.message,
                    field: envelope.error.field,
                    current_generation: envelope.error.current_generation,
                },
                Err(_) => ProviderError {
                    status,
                    code: "internal".to_string(),
                    message: String::from_utf8_lossy(&bytes).trim().to_string(),
                    field: None,
                    current_generation: None,
                },
            };
            return Err(anyhow::Error::new(error).context(format!("{method} {path}")));
        }
        if status == StatusCode::NO_CONTENT || bytes.is_empty() {
            return Ok(None);
        }
        Ok(Some(
            serde_json::from_slice(&bytes)
                .with_context(|| format!("{method} {path}: parsing the response"))?,
        ))
    }
}

fn is_not_found(err: &anyhow::Error) -> bool {
    err.downcast_ref::<ProviderError>().is_some_and(|e| e.status == StatusCode::NOT_FOUND)
}
