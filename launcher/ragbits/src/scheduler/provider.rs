//! What the scheduler asks of an execution provider: the five scoped-runtime calls of contract
//! version 3, as a client. The scheduler never sees a URL or a process — only these five duties and
//! the typed refusals the contract's error table promises.
//!
//! A trait rather than an arm on [`crate::provider::Provider`], because the scheduler's tests need
//! a provider that can be told to be slow, to fail once, or to have forgotten a scope, and because
//! the two real implementations land in later tasks (the local provider's child processes in T17,
//! the Kubernetes provider's server side in T18). [`Provider`] implements it today by forwarding
//! the remote client's `/v3/` calls and by refusing on the local provider, so the wiring point is
//! fixed before either exists.

use std::future::Future;
use std::pin::Pin;

use hyper::StatusCode;

use crate::provider::contract_v3::{
    codes, DrainRequest, DrainResponse, EnsureRuntimeRequest, RuntimeList, ScopeStatus,
};
use crate::provider::remote::ProviderError;
use crate::provider::Provider;

pub type BoxFuture<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;

/// A runtime call that did not do what was asked, sorted by what the scheduler does next.
#[derive(Debug)]
pub enum RuntimeError {
    /// The provider does not advertise the mode. Configuration, not capacity: nothing retries it.
    UnsupportedMode(String),
    /// The scope is at a newer generation than the request carried. `current` is what the provider
    /// runs when it said so; the scheduler catches up past it, never under it.
    StaleGeneration { current: Option<u64> },
    /// `max_runtimes` reached and the scope did not exist. Nothing was created.
    CapacityExhausted(String),
    /// No such project, or no such scope — including one the provider terminated.
    NotFound,
    /// The request violates the contract or the provider's schema. A bug on this side.
    InvalidSpec(String),
    /// The provider cannot serve this call at all (a provider that speaks no version 3 yet).
    Unsupported(String),
    /// Transport failure or a 5xx: the provider may well have done the work. Safe to retry with the
    /// same generation, because every call is idempotent by construction.
    Unavailable(anyhow::Error),
}

impl std::fmt::Display for RuntimeError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::UnsupportedMode(message) => write!(f, "unsupported_mode: {message}"),
            Self::StaleGeneration { current: Some(current) } => {
                write!(f, "stale_generation: the scope is at generation {current}")
            }
            Self::StaleGeneration { current: None } => write!(f, "stale_generation"),
            Self::CapacityExhausted(message) => write!(f, "capacity_exhausted: {message}"),
            Self::NotFound => write!(f, "not_found"),
            Self::InvalidSpec(message) => write!(f, "invalid_spec: {message}"),
            Self::Unsupported(message) => write!(f, "unsupported: {message}"),
            Self::Unavailable(err) => write!(f, "provider unavailable: {err:#}"),
        }
    }
}

impl std::error::Error for RuntimeError {}

impl RuntimeError {
    /// Whether repeating the same call, unchanged, can be expected to succeed.
    pub fn is_retryable(&self) -> bool {
        matches!(self, Self::Unavailable(_))
    }

    /// Sort a remote answer into the contract's codes. Anything without a recognised code and a
    /// 5xx status is retryable; a 4xx the contract does not name is a spec problem on this side.
    pub fn from_provider(err: anyhow::Error) -> Self {
        let Some(provider) = err.downcast_ref::<ProviderError>() else {
            return Self::Unavailable(err);
        };
        match provider.code.as_str() {
            codes::UNSUPPORTED_MODE => Self::UnsupportedMode(provider.message.clone()),
            codes::STALE_GENERATION => {
                Self::StaleGeneration { current: provider.current_generation }
            }
            codes::CAPACITY_EXHAUSTED => Self::CapacityExhausted(provider.message.clone()),
            codes::NOT_FOUND => Self::NotFound,
            codes::INVALID_SPEC => Self::InvalidSpec(provider.message.clone()),
            _ if provider.status == StatusCode::NOT_FOUND => Self::NotFound,
            _ if provider.status.is_server_error() => Self::Unavailable(err),
            _ => Self::InvalidSpec(format!("{provider}")),
        }
    }
}

/// The five runtime calls, exactly as `contract/execution-provider/v3.md` lists them.
pub trait RuntimeProvider: Send + Sync {
    /// `PUT .../runtimes/{scope_id}`: desired state; idempotent per `(scope_id, generation)`.
    fn ensure_runtime<'a>(
        &'a self,
        project: &'a str,
        scope_id: &'a str,
        request: &'a EnsureRuntimeRequest,
    ) -> BoxFuture<'a, Result<ScopeStatus, RuntimeError>>;

    /// `GET .../runtimes/{scope_id}`; `NotFound` for a scope the provider does not have.
    fn inspect_runtime<'a>(
        &'a self,
        project: &'a str,
        scope_id: &'a str,
    ) -> BoxFuture<'a, Result<ScopeStatus, RuntimeError>>;

    /// `GET .../runtimes`: every scope of the project — the reconciliation input, never routing.
    fn list_runtimes<'a>(
        &'a self,
        project: &'a str,
    ) -> BoxFuture<'a, Result<RuntimeList, RuntimeError>>;

    /// `POST .../runtimes/{scope_id}/drain`: SIGTERM with the deadline as the shutdown budget;
    /// `202` again for a scope already draining or gone.
    fn drain_runtime<'a>(
        &'a self,
        project: &'a str,
        scope_id: &'a str,
        request: DrainRequest,
    ) -> BoxFuture<'a, Result<DrainResponse, RuntimeError>>;

    /// `DELETE .../runtimes/{scope_id}[?generation=N]`: immediate; `204` for a scope already
    /// gone; `StaleGeneration` when the guard names an older generation than the one running.
    fn terminate_runtime<'a>(
        &'a self,
        project: &'a str,
        scope_id: &'a str,
        generation: Option<u64>,
    ) -> BoxFuture<'a, Result<(), RuntimeError>>;
}

/// The active provider as the scheduler's client. The remote client already speaks HTTP to a
/// service that may serve `/v3/` beside `/v1/` (the contract's rollout order: providers first);
/// the local provider answers in-process and does not run scoped runtimes until T17, so it
/// refuses every call as [`RuntimeError::Unsupported`] rather than pretending.
impl RuntimeProvider for Provider {
    fn ensure_runtime<'a>(
        &'a self,
        project: &'a str,
        scope_id: &'a str,
        request: &'a EnsureRuntimeRequest,
    ) -> BoxFuture<'a, Result<ScopeStatus, RuntimeError>> {
        Box::pin(async move {
            match self {
                Self::Local(_) => Err(local_unsupported()),
                Self::Remote(remote) => remote
                    .ensure_runtime(project, scope_id, request)
                    .await
                    .map_err(RuntimeError::from_provider),
            }
        })
    }

    fn inspect_runtime<'a>(
        &'a self,
        project: &'a str,
        scope_id: &'a str,
    ) -> BoxFuture<'a, Result<ScopeStatus, RuntimeError>> {
        Box::pin(async move {
            match self {
                Self::Local(_) => Err(local_unsupported()),
                Self::Remote(remote) => remote
                    .inspect_runtime(project, scope_id)
                    .await
                    .map_err(RuntimeError::from_provider),
            }
        })
    }

    fn list_runtimes<'a>(
        &'a self,
        project: &'a str,
    ) -> BoxFuture<'a, Result<RuntimeList, RuntimeError>> {
        Box::pin(async move {
            match self {
                Self::Local(_) => Err(local_unsupported()),
                Self::Remote(remote) => {
                    remote.list_runtimes(project).await.map_err(RuntimeError::from_provider)
                }
            }
        })
    }

    fn drain_runtime<'a>(
        &'a self,
        project: &'a str,
        scope_id: &'a str,
        request: DrainRequest,
    ) -> BoxFuture<'a, Result<DrainResponse, RuntimeError>> {
        Box::pin(async move {
            match self {
                Self::Local(_) => Err(local_unsupported()),
                Self::Remote(remote) => remote
                    .drain_runtime(project, scope_id, request)
                    .await
                    .map_err(RuntimeError::from_provider),
            }
        })
    }

    fn terminate_runtime<'a>(
        &'a self,
        project: &'a str,
        scope_id: &'a str,
        generation: Option<u64>,
    ) -> BoxFuture<'a, Result<(), RuntimeError>> {
        Box::pin(async move {
            match self {
                Self::Local(_) => Err(local_unsupported()),
                Self::Remote(remote) => remote
                    .terminate_runtime(project, scope_id, generation)
                    .await
                    .map_err(RuntimeError::from_provider),
            }
        })
    }
}

fn local_unsupported() -> RuntimeError {
    RuntimeError::Unsupported(
        "the local execution provider does not run scoped runtimes yet (migration plan T17)".into(),
    )
}
