//! An in-memory execution provider that obeys contract version 3's runtime calls, so the
//! scheduler's behaviour can be driven without a process, a pod or a socket.
//!
//! It is a fake rather than a mock: it keeps the scopes it was asked for, enforces the generation
//! fence exactly as the contract's error table does, serializes creation per scope, and counts
//! every call — which is what the acceptance criteria are about. The real server sides are the
//! local and the Kubernetes providers'; nothing here is one of them.

use std::collections::BTreeMap;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use crate::config::ExecutionMode;
use crate::provider::contract_v3::{
    runtime_id, DrainRequest, DrainResponse, EnsureRuntimeRequest, RuntimeList, RuntimeReport,
    RuntimeStatus, ScopeStatus,
};
use crate::scheduler::provider::{BoxFuture, RuntimeError, RuntimeProvider};
use crate::scheduler::{Clock, HostFleet};

/// A clock a test moves by hand, so a 900-second idle timeout costs no seconds.
#[derive(Default)]
pub struct TestClock(AtomicU64);

impl TestClock {
    pub fn new(now: u64) -> Self {
        Self(AtomicU64::new(now))
    }

    pub fn advance(&self, seconds: u64) {
        self.0.fetch_add(seconds, Ordering::SeqCst);
    }
}

impl Clock for TestClock {
    fn now_s(&self) -> u64 {
        self.0.load(Ordering::SeqCst)
    }
}

/// One ready host for every revision, which is the uninteresting case; `None` reproduces a
/// revision whose hosts are all down.
pub struct OneHost(pub Option<String>);

impl HostFleet for OneHost {
    fn host_endpoint<'a>(
        &'a self,
        _project: &'a str,
        _revision: &'a str,
    ) -> BoxFuture<'a, Option<String>> {
        Box::pin(async move { self.0.clone() })
    }

    fn ready_hosts<'a>(&'a self, _project: &'a str) -> BoxFuture<'a, u32> {
        Box::pin(async move { u32::from(self.0.is_some()) })
    }
}

/// What a fake provider was asked to do, in order.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Call {
    Ensure { scope_id: String, generation: u64 },
    Inspect { scope_id: String },
    List { project: String },
    Drain { scope_id: String, generation: u64 },
    Terminate { scope_id: String, generation: Option<u64> },
}

#[derive(Debug, Clone)]
struct Scope {
    status: ScopeStatus,
    draining: bool,
}

#[derive(Default)]
struct Inner {
    scopes: BTreeMap<String, Scope>,
    calls: Vec<Call>,
}

/// The fake. Knobs are set before the scheduler is driven and read afterwards.
pub struct FakeProvider {
    inner: Mutex<Inner>,
    /// How many members a pooled scope answers with.
    pub pool_size: u32,
    /// Runtimes come up ready immediately unless this is set, in which case the first answer for a
    /// scope is `pending` and the next one is ready.
    pub slow_start: bool,
    /// Refuse every ensure for a scope that does not exist yet with `capacity_exhausted`.
    pub at_capacity: bool,
    /// Fail the next N ensures with a transport error, as a provider being retried does.
    pub flaky_ensures: AtomicU64,
    /// Make every ensure answer `stale_generation` naming this generation, once.
    pub pretend_generation: Mutex<Option<u64>>,
    /// Pause every ensure for this long, so concurrent placements really overlap.
    pub ensure_delay: Option<std::time::Duration>,
}

impl Default for FakeProvider {
    fn default() -> Self {
        Self {
            inner: Mutex::new(Inner::default()),
            pool_size: 1,
            slow_start: false,
            at_capacity: false,
            flaky_ensures: AtomicU64::new(0),
            pretend_generation: Mutex::new(None),
            ensure_delay: None,
        }
    }
}

impl FakeProvider {
    pub fn shared() -> Arc<Self> {
        Arc::new(Self::default())
    }

    /// A provider whose ensures take a while, so two placements for one scope really overlap.
    pub fn slow(delay: std::time::Duration) -> Arc<Self> {
        Arc::new(Self { ensure_delay: Some(delay), ..Self::default() })
    }

    /// A provider that answers a pooled scope with this many members.
    pub fn pooled(pool_size: u32) -> Arc<Self> {
        Arc::new(Self { pool_size, ..Self::default() })
    }

    pub fn calls(&self) -> Vec<Call> {
        self.inner.lock().expect("fake provider").calls.clone()
    }

    pub fn ensures(&self) -> Vec<(String, u64)> {
        self.calls()
            .into_iter()
            .filter_map(|call| match call {
                Call::Ensure { scope_id, generation } => Some((scope_id, generation)),
                _ => None,
            })
            .collect()
    }

    /// Every scope the fake currently runs, draining ones included.
    pub fn live(&self) -> Vec<ScopeStatus> {
        self.inner
            .lock()
            .expect("fake provider")
            .scopes
            .values()
            .map(|scope| scope.status.clone())
            .collect()
    }

    /// Put a scope there without the scheduler having asked — what a restarted launcher finds.
    pub fn preload(&self, status: ScopeStatus) {
        self.inner
            .lock()
            .expect("fake provider")
            .scopes
            .insert(status.scope_id.clone(), Scope { status, draining: false });
    }

    /// Forget a scope without being asked, as a provider does when a node goes away.
    pub fn terminate_forget(&self, scope_id: &str) {
        self.inner.lock().expect("fake provider").scopes.remove(scope_id);
    }

    /// Report a scope's runtime as `failed`, as a provider does for a process that died.
    pub fn fail_scope(&self, scope_id: &str) {
        let mut inner = self.inner.lock().expect("fake provider");
        if let Some(scope) = inner.scopes.get_mut(scope_id) {
            scope.status.status = RuntimeStatus::Failed;
            scope.status.ready = false;
            for runtime in &mut scope.status.runtimes {
                runtime.status = RuntimeStatus::Failed;
                runtime.ready = false;
            }
        }
    }

    fn members(&self, mode: ExecutionMode) -> u32 {
        if mode.is_dedicated() {
            1
        } else {
            self.pool_size
        }
    }

    fn build(&self, scope_id: &str, request: &EnsureRuntimeRequest, ready: bool) -> ScopeStatus {
        let members = self.members(request.scope.mode);
        let runtimes = (0..members)
            .map(|member| RuntimeReport {
                runtime_id: runtime_id(scope_id, request.generation, member),
                member,
                endpoint: ready
                    .then(|| format!("http://runtime/{scope_id}/g{}/{member}", request.generation)),
                ready,
                status: if ready { RuntimeStatus::Ready } else { RuntimeStatus::Pending },
            })
            .collect();
        ScopeStatus {
            scope_id: scope_id.to_string(),
            revision_id: request.revision_id.clone(),
            mode: request.scope.mode,
            generation: request.generation,
            created: Some(false),
            status: if ready { RuntimeStatus::Ready } else { RuntimeStatus::Pending },
            ready,
            runtimes,
            started_at: None,
            last_transition_at: None,
        }
    }
}

impl RuntimeProvider for FakeProvider {
    fn ensure_runtime<'a>(
        &'a self,
        _project: &'a str,
        scope_id: &'a str,
        request: &'a EnsureRuntimeRequest,
    ) -> BoxFuture<'a, Result<ScopeStatus, RuntimeError>> {
        Box::pin(async move {
            if let Some(delay) = self.ensure_delay {
                tokio::time::sleep(delay).await;
            }
            let mut inner = self.inner.lock().expect("fake provider");
            inner.calls.push(Call::Ensure {
                scope_id: scope_id.to_string(),
                generation: request.generation,
            });
            if self.flaky_ensures.load(Ordering::SeqCst) > 0 {
                self.flaky_ensures.fetch_sub(1, Ordering::SeqCst);
                return Err(RuntimeError::Unavailable(anyhow::anyhow!("connection reset")));
            }
            if let Some(current) = self.pretend_generation.lock().expect("fake provider").take() {
                return Err(RuntimeError::StaleGeneration { current: Some(current) });
            }
            let existing = inner.scopes.get(scope_id).cloned();
            match existing {
                Some(scope) if scope.status.generation > request.generation => {
                    Err(RuntimeError::StaleGeneration { current: Some(scope.status.generation) })
                }
                // Same generation: idempotent. The scope the first caller created is the scope
                // every later caller is told about, and `created` is true exactly once.
                Some(scope) if scope.status.generation == request.generation && !scope.draining => {
                    let mut status = scope.status.clone();
                    if self.slow_start && !status.ready {
                        status = self.build(scope_id, request, true);
                        inner.scopes.insert(
                            scope_id.to_string(),
                            Scope { status: status.clone(), draining: false },
                        );
                    }
                    status.created = Some(false);
                    Ok(status)
                }
                // A higher generation replaces; a drained scope is brought back at the new one.
                Some(_) | None => {
                    let created = !inner.scopes.contains_key(scope_id);
                    if created && self.at_capacity {
                        return Err(RuntimeError::CapacityExhausted(
                            "max_runtimes reached".to_string(),
                        ));
                    }
                    let mut status = self.build(scope_id, request, !self.slow_start);
                    inner.scopes.insert(
                        scope_id.to_string(),
                        Scope { status: status.clone(), draining: false },
                    );
                    status.created = Some(created);
                    Ok(status)
                }
            }
        })
    }

    fn inspect_runtime<'a>(
        &'a self,
        _project: &'a str,
        scope_id: &'a str,
    ) -> BoxFuture<'a, Result<ScopeStatus, RuntimeError>> {
        Box::pin(async move {
            let mut inner = self.inner.lock().expect("fake provider");
            inner.calls.push(Call::Inspect { scope_id: scope_id.to_string() });
            match inner.scopes.get(scope_id) {
                Some(scope) => Ok(scope.status.clone()),
                None => Err(RuntimeError::NotFound),
            }
        })
    }

    fn list_runtimes<'a>(
        &'a self,
        project: &'a str,
    ) -> BoxFuture<'a, Result<RuntimeList, RuntimeError>> {
        Box::pin(async move {
            let mut inner = self.inner.lock().expect("fake provider");
            inner.calls.push(Call::List { project: project.to_string() });
            let runtimes = inner.scopes.values().map(|scope| scope.status.clone()).collect();
            Ok(RuntimeList { runtimes })
        })
    }

    fn drain_runtime<'a>(
        &'a self,
        _project: &'a str,
        scope_id: &'a str,
        request: DrainRequest,
    ) -> BoxFuture<'a, Result<DrainResponse, RuntimeError>> {
        Box::pin(async move {
            let mut inner = self.inner.lock().expect("fake provider");
            inner.calls.push(Call::Drain {
                scope_id: scope_id.to_string(),
                generation: request.generation,
            });
            match inner.scopes.get_mut(scope_id) {
                Some(scope) if scope.status.generation > request.generation => {
                    Err(RuntimeError::StaleGeneration { current: Some(scope.status.generation) })
                }
                Some(scope) => {
                    scope.draining = true;
                    scope.status.status = RuntimeStatus::Draining;
                    scope.status.ready = false;
                    let response = DrainResponse {
                        scope_id: scope_id.to_string(),
                        generation: scope.status.generation,
                        status: RuntimeStatus::Draining,
                        deadline_at: "2026-09-16T00:01:00Z".to_string(),
                    };
                    // A drained scope is gone afterwards, as the contract says.
                    inner.scopes.remove(scope_id);
                    Ok(response)
                }
                // Draining a scope already gone is `202` again.
                None => Ok(DrainResponse {
                    scope_id: scope_id.to_string(),
                    generation: request.generation,
                    status: RuntimeStatus::Terminating,
                    deadline_at: "2026-09-16T00:01:00Z".to_string(),
                }),
            }
        })
    }

    fn terminate_runtime<'a>(
        &'a self,
        _project: &'a str,
        scope_id: &'a str,
        generation: Option<u64>,
    ) -> BoxFuture<'a, Result<(), RuntimeError>> {
        Box::pin(async move {
            let mut inner = self.inner.lock().expect("fake provider");
            inner.calls.push(Call::Terminate { scope_id: scope_id.to_string(), generation });
            if let (Some(scope), Some(guard)) = (inner.scopes.get(scope_id), generation) {
                if scope.status.generation > guard {
                    return Err(RuntimeError::StaleGeneration {
                        current: Some(scope.status.generation),
                    });
                }
            }
            inner.scopes.remove(scope_id);
            Ok(())
        })
    }
}
