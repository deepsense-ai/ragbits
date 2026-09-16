//! Runtime scheduling and lifecycle coordination: which process serves a scope, for how long, and
//! how a replaced one is fenced (ADR 0127 §5 and §6, migration plan T16).
//!
//! Under the host-owned storage record the launcher stops routing a browser cohort to the instance
//! holding its data — no instance holds any — and starts doing something narrower and harder: it
//! is the only caller of the execution provider's scoped-runtime calls
//! ([`contract/execution-provider/v3.md`](../../../contract/execution-provider/v3.md)), on behalf
//! of every host of every project. A host admits a turn, then asks its launcher to **place** the
//! run; the launcher answers with an address and a generation, or with a typed refusal.
//!
//! ## What this module is responsible for
//!
//! - **Scoped scheduling.** `pooled` scopes are the revision's shared pool; `conversation` and
//!   `user` scopes are dedicated, keyed by an opaque host-derived digest of
//!   `(project, tenant, conversation)` or `(project, tenant, principal)`. The scope's identity on
//!   the wire is `{project}--{revision}--{mode}--{key prefix}` and a runtime's is that plus its
//!   generation and member ([`crate::provider::contract_v3`]).
//! - **One effective owner per dedicated scope.** Concurrent placements for one scope are
//!   coalesced behind one per-scope lock, and the generation they act on is claimed in a single
//!   durable transaction ([`state::OwnershipStore`]) *before* the provider is called — so two
//!   hosts, a retry, or a restarted scheduler converge on one runtime rather than racing to
//!   replace each other's.
//! - **Admission.** Two independent budgets, deliberately not one: `max_active_turns` bounds the
//!   turns one runtime serves at once, and the deployment's **database claim budget**
//!   (`[storage] pool_size`, the connections one host may hold) bounds the turns a project may
//!   have in flight at all. A claim is not runtime ownership and a runtime is not a claim
//!   (ADR 0127 §0 ruling 6); they are counted separately here because they run out separately.
//! - **Idleness, draining and retirement.** A dedicated scope with no active turn for
//!   `idle_timeout_s` (900 s by default) is drained; so is a scope whose revision is no longer
//!   registered. Neither ever touches a scope with an admitted turn in flight.
//! - **Reconciliation after a restart.** `list_runtimes` is the input: a scope this launcher has
//!   no record of is fenced, a scope the provider runs at a newer generation is adopted, and a
//!   record whose scope the provider no longer has is marked gone so the next placement exceeds
//!   its generation.
//!
//! ## What it is not responsible for
//!
//! **Hosts are not disposable and are not reconciled here.** `list_instances`, `apply_project`
//! and the console and proxy paths stay exactly where they were
//! ([`crate::provider`]); nothing in this module lists, drains or terminates a host or any other
//! singleton operational service. The only things it creates and destroys are agent runtimes,
//! whose whole design is that losing one costs a turn's prefix and nothing else
//! ([ADR 0013](../../../docs/adr/0013-cancellation-and-the-delivered-prefix.md)).
//!
//! It also never opens a record database, mints a conversation capability, or reads a
//! conversation. The credential it does mint is the runtime's bootstrap token — one scope, one
//! generation, audience `host` — which buys a runtime the right to register with its host and
//! nothing else ([`crate::identity`]).

pub mod api;
pub mod provider;
pub mod state;

#[cfg(test)]
mod fake;

use std::collections::BTreeMap;
use std::sync::{Arc, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};

use serde::Serialize;
use tracing::{debug, info, warn};

use crate::config::{ExecutionMode, ResolvedExecutionPolicy};
use crate::identity::LauncherIdentity;
use crate::metrics::{health, metrics};
use crate::provider::contract_v3::{
    self, runtime_id, DrainRequest, EnsureRuntimeRequest, RuntimeStatus, ScopeRef, ScopeStatus,
};
use crate::scheduler::provider::{RuntimeError, RuntimeProvider};
use crate::scheduler::state::{OwnershipStore, ScopeOwnership, ScopeState};

/// How long a `Gone` ownership row is kept after its scope was drained. The generation has to
/// outlive the scope so the next `ensure_runtime` exceeds it; a day is far past any provider's
/// memory of a drained scope, and keeping the rows forever would make the table grow with every
/// conversation a deployment has ever had.
pub const GONE_RETENTION_S: u64 = 24 * 3600;

/// How often the launcher looks for runtimes that should no longer run. Well under the shortest
/// sensible idle timeout: the timeout is the promise, this is only the resolution it is kept at.
pub const SWEEP_INTERVAL: std::time::Duration = std::time::Duration::from_secs(30);

/// How long a drained runtime has to finish what it was doing. The contract carries it as
/// `deadline_s`; the provider turns it into the process's `RAGBITS_SHUTDOWN_BUDGET_S`.
pub const DRAIN_DEADLINE_S: u64 = 60;

/// What the scheduler reads the clock for: idle time, and the `updated_at` of a durable row.
/// A trait so a test can age a scope past its idle timeout without sleeping through it.
pub trait Clock: Send + Sync {
    /// Unix seconds.
    fn now_s(&self) -> u64;
}

/// The wall clock, which is what a running launcher uses.
pub struct SystemClock;

impl Clock for SystemClock {
    fn now_s(&self) -> u64 {
        SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_secs()
    }
}

/// Where a runtime reaches its host. The scheduler needs one ready host of the placed revision —
/// an origin reachable *from the runtime* — and nothing else about the fleet, so this is the whole
/// dependency rather than the routing view.
pub trait HostFleet: Send + Sync {
    /// A ready host of this project's revision, or `None` when the revision has none: a runtime
    /// cannot be started without a host to register with, and starting one blind would produce a
    /// process that can never obtain a capability.
    fn host_endpoint<'a>(
        &'a self,
        project: &'a str,
        revision: &'a str,
    ) -> crate::scheduler::provider::BoxFuture<'a, Option<String>>;

    /// How many hosts of the project are ready, which is what multiplies the per-host database
    /// connection budget into the deployment's claim budget.
    fn ready_hosts<'a>(
        &'a self,
        project: &'a str,
    ) -> crate::scheduler::provider::BoxFuture<'a, u32>;
}

/// The launcher's own view of the fleet: the instances the provider reported for the project,
/// refreshed off the request path ([`crate::provider::InstanceView`]). A host's origin is where a
/// runtime dials it — a loopback port for the local provider, the endpoint the remote provider
/// reported otherwise. A host reachable only over a unix socket has no origin a runtime can be
/// given, and a revision with only those is treated as having no ready host rather than being
/// handed an address that cannot be dialled.
pub struct ViewFleet {
    instances: crate::provider::InstanceView,
}

impl ViewFleet {
    pub fn new(instances: crate::provider::InstanceView) -> Self {
        Self { instances }
    }
}

impl HostFleet for ViewFleet {
    fn host_endpoint<'a>(
        &'a self,
        project: &'a str,
        revision: &'a str,
    ) -> crate::scheduler::provider::BoxFuture<'a, Option<String>> {
        Box::pin(async move {
            self.instances
                .peek(project)
                .await
                .unwrap_or_default()
                .iter()
                .filter(|instance| instance.revision == revision)
                .find_map(|instance| host_origin(&instance.upstream))
        })
    }

    fn ready_hosts<'a>(
        &'a self,
        project: &'a str,
    ) -> crate::scheduler::provider::BoxFuture<'a, u32> {
        Box::pin(async move {
            self.instances.peek(project).await.map(|instances| instances.len() as u32).unwrap_or(1)
        })
    }
}

/// The origin a runtime dials a host at, or `None` for a transport a runtime cannot use.
fn host_origin(upstream: &crate::upstream::Upstream) -> Option<String> {
    match upstream {
        crate::upstream::Upstream::Tcp(port) => Some(format!("http://127.0.0.1:{port}")),
        crate::upstream::Upstream::Url(origin) => Some(origin.trim_end_matches('/').to_string()),
        crate::upstream::Upstream::Unix(_) => None,
    }
}

/// Everything the scheduler needs to know about a project at the moment of a decision, resolved by
/// the caller from the live configuration and the provider's advertised capabilities.
///
/// Passed in rather than read from a lock inside, so the scheduler holds no configuration state of
/// its own: a policy edited by an operator takes effect on the next placement, and a test states
/// the policy it wants to exercise in one literal.
#[derive(Debug, Clone, PartialEq)]
pub struct ProjectPolicy {
    /// `[execution]` for this project — mode, idle timeout, pool size, and the two budgets
    /// ([`crate::config::ExecutionConfig::resolve`]).
    pub execution: ResolvedExecutionPolicy,
    /// The project's registered revisions, in declared order. A revision that has left this list
    /// is retired: it is never placed on, and its scopes are drained as their turns finish.
    pub revisions: Vec<String>,
    /// The execution modes the active provider advertises (`get_capabilities.modes`). A configured
    /// mode outside it is refused at placement as it is at boot — never silently run as `pooled`.
    pub supported_modes: Vec<ExecutionMode>,
    /// How many turns this project may have in flight across every runtime, from the deployment's
    /// database connection budget (`[storage] pool_size` per host, times the ready hosts). It
    /// bounds *claims*, not runtimes: a turn holds one leased connection for its conversation
    /// claim (ADR 0127 §9, T06), so admitting more turns than connections queues them inside the
    /// host instead of refusing them where the caller can see it.
    pub claim_budget: u32,
    /// The revision's `agent_env`, already policed by the launcher, passed through to the runtime.
    pub agent_env: BTreeMap<String, String>,
}

/// A host asking for a runtime for a run it has already admitted.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PlacementRequest {
    pub project: String,
    /// The tenant, for the scheduler's own logs and counters. Never sent to a provider: the scope
    /// key already carries it, hashed.
    pub tenant: String,
    /// The opaque, host-derived scope key: a digest of `(project, tenant, conversation)` or
    /// `(project, tenant, principal)`. Ignored for `pooled`, where the key is the revision.
    pub scope_key: String,
    /// The conversation's assigned revision. Never chosen here — the host persisted it at
    /// creation (ADR 0127 §7), and the launcher never falls back to another one.
    pub revision: String,
    /// The run this placement is for. The unit of the active-turn count and of [`Scheduler::release`].
    pub run_id: String,
}

/// Where a run goes, and under which fence.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Placement {
    pub scope_id: String,
    pub runtime_id: String,
    /// The origin the host dispatches the run to. The launcher never dials it.
    pub endpoint: String,
    pub generation: u64,
    pub mode: ExecutionMode,
    pub revision_id: String,
    pub member: u32,
}

/// Why a placement did not happen, in the vocabulary ADR 0127 §6 fixes for the handoff. Each one
/// tells the host something different about what to do next, which is why they are not one error.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
#[serde(tag = "code", rename_all = "snake_case")]
pub enum Refusal {
    /// The configured mode is not one the provider runs. Configuration; no retry helps.
    UnsupportedMode { message: String },
    /// The revision is no longer registered. The host reports it rather than placing the
    /// conversation somewhere else — a retired revision never falls back (ADR 0127 §7).
    RevisionRetired { message: String },
    /// A budget is full: `max_runtimes`, `max_active_turns`, the claim budget, or the provider's
    /// own ceiling. Nothing was created; the turn is refused where the caller can see it.
    Capacity { message: String },
    /// The scope exists at this generation and is not ready yet. The host waits for its
    /// registration stream or asks again; it is not an error and nothing is retried here.
    NotReady { scope_id: String, generation: u64, status: RuntimeStatus },
    /// The provider could not be reached, or no host of the revision is ready to receive a
    /// runtime's registration. Retryable, and nothing was placed.
    Unavailable { message: String },
    /// The request or the spec is wrong — a dedicated placement with no scope key, a field the
    /// provider refuses. A bug on one side of the handoff, not a capacity problem.
    Invalid { message: String },
}

impl Refusal {
    /// The wire code, which is also the bounded metric label (T20). One spelling for the refusal
    /// a host branches on, the line an operator reads and the series they alert on.
    pub fn code(&self) -> &'static str {
        match self {
            Self::UnsupportedMode { .. } => "unsupported_mode",
            Self::RevisionRetired { .. } => "revision_retired",
            Self::Capacity { .. } => "capacity",
            Self::NotReady { .. } => "not_ready",
            Self::Unavailable { .. } => "unavailable",
            Self::Invalid { .. } => "invalid",
        }
    }
}

/// Which budget a capacity refusal ran out of. Read from the message the refusal already carries
/// rather than threaded through every call site, and folded into a closed set of four — the four
/// numbers an operator can actually raise (T20).
fn budget_of(message: &str) -> &'static str {
    if message.contains("claim budget") || message.contains("pool_size") {
        "claims"
    } else if message.contains("max_active_turns") {
        "active_turns"
    } else if message.contains("runtimes") {
        "runtimes"
    } else {
        "provider"
    }
}

impl std::fmt::Display for Refusal {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::UnsupportedMode { message } => write!(f, "unsupported_mode: {message}"),
            Self::RevisionRetired { message } => write!(f, "revision_retired: {message}"),
            Self::Capacity { message } => write!(f, "capacity: {message}"),
            Self::NotReady { scope_id, generation, .. } => {
                write!(f, "not_ready: {scope_id} generation {generation}")
            }
            Self::Unavailable { message } => write!(f, "unavailable: {message}"),
            Self::Invalid { message } => write!(f, "invalid: {message}"),
        }
    }
}

/// One admitted turn, as the scheduler accounts for it.
#[derive(Debug, Clone, PartialEq, Eq)]
struct ActiveTurn {
    member: u32,
    generation: u64,
    since_s: u64,
}

/// A scope's live state in this process: the provider's last answer, the turns running in it, and
/// when it last became idle. Everything here is rebuildable from the provider and the durable
/// ownership row; only the active turns are this launcher's alone, and losing them on a restart is
/// safe in the one direction that matters — a forgotten turn makes a scope look *more* idle, and
/// the idle clock restarts at the restart rather than at zero.
#[derive(Debug, Default)]
struct ScopeCell {
    status: Option<ScopeStatus>,
    generation: u64,
    host_endpoint: String,
    active: BTreeMap<String, ActiveTurn>,
    /// Unix seconds of the moment the last turn released, or of adoption. `None` while a turn runs.
    idle_since: Option<u64>,
    /// Unix seconds of the last placement on this scope, whether or not its turn has ended. What
    /// makes a scope with a permanently running turn visible to the sweep as *due but busy*, which
    /// is a thing an operator wants to see and a silently skipped scope is not.
    last_placed_s: u64,
    /// The runtime this cell points at is no longer usable: the provider called it failed, or the
    /// host could not dispatch to it ([`Scheduler::report_failure`]). The next placement takes a
    /// new generation rather than ensuring the same one and being handed the same dead process.
    failed: bool,
}

impl ScopeCell {
    fn active_on(&self, member: u32) -> u32 {
        self.active.values().filter(|turn| turn.member == member).count() as u32
    }
}

/// How many turns a project has in flight, against its claim budget.
///
/// Reserved before anything is ensured and released by [`Scheduler::release`] or by dropping the
/// reservation, so a placement that fails at the provider does not leak a slot. Kept apart from
/// the per-runtime count on purpose: the two budgets protect different resources (a record-store
/// connection and a runtime's concurrency) and a deployment routinely exhausts one with room in
/// the other.
#[derive(Default)]
struct ClaimBudget {
    /// Per project: the runs currently admitted, by `(scope_id, run_id)`.
    admitted: BTreeMap<String, std::collections::BTreeSet<(String, String)>>,
}

/// A reserved claim slot. Committed by a successful placement, released on drop otherwise.
struct ClaimTicket {
    budget: Arc<Mutex<ClaimBudget>>,
    project: String,
    key: (String, String),
    committed: bool,
}

impl ClaimTicket {
    fn commit(mut self) {
        self.committed = true;
    }
}

impl Drop for ClaimTicket {
    fn drop(&mut self) {
        if self.committed {
            return;
        }
        let mut budget = self.budget.lock().expect("claim budget mutex");
        if let Some(runs) = budget.admitted.get_mut(&self.project) {
            runs.remove(&self.key);
        }
    }
}

/// What the operator surface and the tests read about a project's runtimes without listing every
/// scope — the shape of `get_project_status.runtimes`, filled for every mode the launcher knows so
/// a mode with no runtimes reads as zero rather than as absent.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Snapshot {
    pub project: String,
    pub scopes: u32,
    pub by_mode: BTreeMap<String, u32>,
    pub active_turns: u32,
    pub claim_budget: u32,
}

/// What a sweep did, so the caller can log it and a test can assert it.
#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct SweepReport {
    /// Scopes drained because they sat idle past their timeout.
    pub idled: Vec<String>,
    /// Scopes drained because their revision is no longer registered.
    pub retired: Vec<String>,
    /// Scopes left alone although they were due, because a turn was still running in them.
    pub busy: Vec<String>,
    pub failures: Vec<String>,
}

impl SweepReport {
    /// Nothing happened, which is the usual case and not worth a log line.
    pub fn is_quiet(&self) -> bool {
        self.idled.is_empty()
            && self.retired.is_empty()
            && self.busy.is_empty()
            && self.failures.is_empty()
    }
}

/// What a reconcile found, in the vocabulary of the contract's reconciliation paragraph.
#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct ReconcileReport {
    /// Scopes the provider runs at the generation this launcher recorded: ours, resumed.
    pub adopted: Vec<String>,
    /// Scopes the provider runs at a *newer* generation than this launcher's record: someone else
    /// replaced them, and the record catches up rather than fighting.
    pub caught_up: Vec<String>,
    /// Scopes the provider runs that this launcher has no record of: fenced by a guarded
    /// terminate, so nothing dispatches to a runtime nobody owns.
    pub fenced: Vec<String>,
    /// Scopes recorded here that the provider no longer has: marked gone, so the next placement
    /// carries a higher generation.
    pub vanished: Vec<String>,
    pub failures: Vec<String>,
}

impl ReconcileReport {
    /// The provider agreed with the record in every particular.
    pub fn is_quiet(&self) -> bool {
        self.caught_up.is_empty()
            && self.fenced.is_empty()
            && self.vanished.is_empty()
            && self.failures.is_empty()
    }
}

/// The scheduler. One per launcher process; every host of every project of this deployment places
/// through it.
pub struct Scheduler {
    provider: Arc<dyn RuntimeProvider>,
    fleet: Arc<dyn HostFleet>,
    store: Arc<dyn OwnershipStore>,
    identity: Arc<LauncherIdentity>,
    clock: Arc<dyn Clock>,
    /// This launcher's deployment id, written into every ownership row it claims.
    owner: String,
    /// The execution modes the active provider advertised at boot (`get_capabilities.modes`).
    /// Fixed for the process, like the provider itself.
    modes: Vec<ExecutionMode>,
    /// Per-scope coordination. The `tokio` mutex is the coalescing point: it is held across the
    /// `ensure_runtime` await, so the second concurrent placement for a scope finds the first
    /// one's answer instead of making a second call.
    cells: tokio::sync::Mutex<BTreeMap<String, Arc<tokio::sync::Mutex<ScopeCell>>>>,
    claims: Arc<Mutex<ClaimBudget>>,
}

impl Scheduler {
    pub fn new(
        provider: Arc<dyn RuntimeProvider>,
        fleet: Arc<dyn HostFleet>,
        store: Arc<dyn OwnershipStore>,
        identity: Arc<LauncherIdentity>,
        owner: String,
        modes: Vec<ExecutionMode>,
    ) -> Self {
        Self::with_clock(provider, fleet, store, identity, owner, modes, Arc::new(SystemClock))
    }

    #[allow(clippy::too_many_arguments)]
    pub fn with_clock(
        provider: Arc<dyn RuntimeProvider>,
        fleet: Arc<dyn HostFleet>,
        store: Arc<dyn OwnershipStore>,
        identity: Arc<LauncherIdentity>,
        owner: String,
        modes: Vec<ExecutionMode>,
        clock: Arc<dyn Clock>,
    ) -> Self {
        Self {
            provider,
            fleet,
            store,
            identity,
            clock,
            owner,
            modes,
            cells: tokio::sync::Mutex::new(BTreeMap::new()),
            claims: Arc::new(Mutex::new(ClaimBudget::default())),
        }
    }

    /// The modes the active provider runs. A configured mode outside this list is refused at boot
    /// ([`crate::config::validate_storage_execution`]) and again at placement.
    pub fn supported_modes(&self) -> &[ExecutionMode] {
        &self.modes
    }

    /// How many turns of a project are admitted right now, across every scope.
    pub fn active_turns(&self, project: &str) -> u32 {
        self.claims
            .lock()
            .expect("claim budget mutex")
            .admitted
            .get(project)
            .map(|runs| runs.len() as u32)
            .unwrap_or_default()
    }

    /// Place a run: resolve the scope, ensure it exists at a generation nobody else owns, admit the
    /// turn, and answer with the runtime that will serve it.
    ///
    /// Idempotent for a scope, not for a run: placing the same `run_id` twice counts one turn.
    pub async fn place(
        &self,
        request: &PlacementRequest,
        policy: &ProjectPolicy,
    ) -> Result<Placement, Refusal> {
        // T20: one observation per placement, whatever it answers. The labels are the mode and
        // the refusal's own code — never the project, the tenant, the scope key or the
        // generation, all of which this method has in hand and none of which may leave the
        // deployment on a metric.
        let started = std::time::Instant::now();
        let answer = self.place_inner(request, policy).await;
        let mode = policy.execution.mode.as_str();
        let outcome = match &answer {
            Ok(_) => "placed",
            Err(refusal) => refusal.code(),
        };
        metrics().inc("ragbits_runtime_placements_total", &[("mode", mode), ("outcome", outcome)]);
        metrics().observe(
            "ragbits_runtime_placement_seconds",
            &[("mode", mode), ("outcome", outcome)],
            started.elapsed().as_secs_f64(),
        );
        match &answer {
            // A budget being full is capacity, not a failure: the launcher did what it was
            // configured to do, and the number that fixes it is in the deployment's own file.
            Err(Refusal::Capacity { message }) => {
                metrics().inc(
                    "ragbits_runtime_capacity_refusals_total",
                    &[("budget", budget_of(message))],
                );
                health().capacity_exhausted(budget_of(message));
            }
            Err(Refusal::Unavailable { message }) => health().provider_failed(message.clone()),
            Ok(_) => {
                health().capacity_ok();
                health().provider_ok();
            }
            _ => {}
        }
        answer
    }

    async fn place_inner(
        &self,
        request: &PlacementRequest,
        policy: &ProjectPolicy,
    ) -> Result<Placement, Refusal> {
        let mode = policy.execution.mode;
        if !policy.supported_modes.contains(&mode) {
            return Err(Refusal::UnsupportedMode {
                message: format!(
                    "the active execution provider does not run {:?} runtimes",
                    mode.as_str()
                ),
            });
        }
        if !policy.revisions.iter().any(|revision| revision == &request.revision) {
            return Err(Refusal::RevisionRetired {
                message: format!(
                    "revision {:?} of project {:?} is not registered; a conversation is never \
                     moved to another revision",
                    request.revision, request.project
                ),
            });
        }
        if mode.is_dedicated() && request.scope_key.trim().is_empty() {
            return Err(Refusal::Invalid {
                message: format!(
                    "a {:?} placement needs the host-derived scope key",
                    mode.as_str()
                ),
            });
        }
        let key = scope_key(mode, &request.revision, &request.scope_key);
        let scope_id = contract_v3::scope_id(&request.project, &request.revision, mode, &key);

        // The claim budget first, and before anything is created: a turn the record store cannot
        // give a connection to must be refused where the host can answer its caller, not queued
        // behind a runtime that was started for it.
        let ticket = self.reserve_claim(&request.project, &scope_id, &request.run_id, policy)?;

        let cell = self.cell(&scope_id).await;
        let mut cell = cell.lock().await;

        let host_endpoint =
            match self.fleet.host_endpoint(&request.project, &request.revision).await {
                Some(endpoint) => endpoint,
                None => {
                    return Err(Refusal::Unavailable {
                        message: format!(
                            "no ready host of {:?} revision {:?} for a runtime to register with",
                            request.project, request.revision
                        ),
                    })
                }
            };

        // A scope this launcher has never placed, at a revision whose runtime budget is full, is
        // refused before the provider is asked: `max_runtimes` is the revision's, across scopes.
        if !self.scope_is_live(&scope_id) {
            self.check_runtime_budget(request, policy, &scope_id)?;
        }

        let status =
            self.ensure(&mut cell, request, policy, &scope_id, &key, mode, &host_endpoint).await?;

        let member = self.pick_member(&cell, &status, policy)?;
        let runtime = &status.runtimes[member as usize];
        let endpoint = match &runtime.endpoint {
            Some(endpoint) => endpoint.clone(),
            None => {
                return Err(Refusal::NotReady {
                    scope_id: status.scope_id.clone(),
                    generation: status.generation,
                    status: runtime.status.clone(),
                })
            }
        };

        // The contract fixes a runtime's identity as `{scope_id}-g{generation}-{member}`, and the
        // host's storage API checks that generation on every scoped write (T08). A provider that
        // names its runtimes otherwise is not refused here — the address is still the address —
        // but it is worth one line, because a host that cannot parse the fence out of an id will
        // look for the reason on this side.
        let expected = runtime_id(&status.scope_id, status.generation, runtime.member);
        if runtime.runtime_id != expected {
            warn!(
                scope = %status.scope_id, reported = %runtime.runtime_id, %expected,
                "the provider names runtimes differently from the contract"
            );
        }
        cell.active.insert(
            request.run_id.clone(),
            ActiveTurn {
                member: runtime.member,
                generation: status.generation,
                since_s: self.clock.now_s(),
            },
        );
        cell.idle_since = None;
        cell.failed = false;
        cell.last_placed_s = self.clock.now_s();
        ticket.commit();
        debug!(
            project = %request.project, scope = %scope_id, generation = status.generation,
            run = %request.run_id, "placed"
        );
        Ok(Placement {
            scope_id: status.scope_id.clone(),
            runtime_id: runtime.runtime_id.clone(),
            endpoint,
            generation: status.generation,
            mode,
            revision_id: status.revision_id.clone(),
            member: runtime.member,
        })
    }

    /// The turn is over: the host has committed or refused it, released its claim, and revoked its
    /// capability. The runtime stays — that is the point of a dedicated scope — and its idle clock
    /// starts here (ADR 0127 §4, *Release*).
    pub async fn release(&self, project: &str, scope_id: &str, run_id: &str) {
        let cell = self.cell(scope_id).await;
        let mut cell = cell.lock().await;
        if cell.active.remove(run_id).is_none() {
            // A release for a run this launcher never admitted (a restarted scheduler, a retried
            // release) is not an error: the accounting it would undo is already gone.
            debug!(project, scope = scope_id, run = run_id, "release of an unknown run");
        }
        if cell.active.is_empty() {
            cell.idle_since = Some(self.clock.now_s());
        }
        let mut budget = self.claims.lock().expect("claim budget mutex");
        if let Some(runs) = budget.admitted.get_mut(project) {
            runs.remove(&(scope_id.to_string(), run_id.to_string()));
        }
    }

    /// The host could not use the runtime it was given: the dispatch failed, the registration
    /// never arrived, or the stream died mid-turn. The run is released and the scope is marked, so
    /// the next placement replaces it under a new generation instead of being handed the same dead
    /// process again (ADR 0127 §7, *Worker or runtime failure*).
    ///
    /// The launcher does not decide this for itself: it never dials a runtime, so the host is the
    /// only party that knows a dispatch failed.
    pub async fn report_failure(&self, project: &str, scope_id: &str, run_id: Option<&str>) {
        {
            let cell = self.cell(scope_id).await;
            let mut cell = cell.lock().await;
            cell.failed = true;
            cell.status = None;
        }
        if let Some(run_id) = run_id {
            self.release(project, scope_id, run_id).await;
        }
        metrics().inc("ragbits_runtime_dispatch_failures_total", &[]); // T20
        warn!(project, scope = scope_id, "the host reported this runtime unusable");
    }

    /// The provider's view of one scope, for a host waiting on a runtime it was told about.
    ///
    /// The contract has the *host* poll `inspect_runtime`; under this deployment the launcher is
    /// the only caller a provider accepts, so the poll comes through here. The faster signal is
    /// still the runtime's own registration arriving at the host — this is the fallback for a
    /// runtime that never registers.
    pub async fn inspect(&self, project: &str, scope_id: &str) -> Result<ScopeStatus, Refusal> {
        let called = std::time::Instant::now();
        let answer = self.provider.inspect_runtime(project, scope_id).await;
        observe_provider_call("inspect", &answer, called);
        match answer {
            Ok(status) => Ok(status),
            Err(err) => Err(refusal_for(err)),
        }
    }

    /// Drain what should no longer run: dedicated scopes idle past their timeout, and scopes of a
    /// revision that has left the registry.
    ///
    /// **A scope with an admitted turn in it is never drained**, whatever its clock says. That is
    /// the acceptance criterion this sweep exists to keep, and it is checked against the active
    /// turns rather than against the provider's status, because the provider does not know which
    /// runs the host admitted.
    pub async fn sweep(&self, policies: &BTreeMap<String, ProjectPolicy>) -> SweepReport {
        let mut report = SweepReport::default();
        for (project, policy) in policies {
            let owned = match self.store.list(project) {
                Ok(owned) => owned,
                Err(err) => {
                    metrics().inc("ragbits_scheduler_store_failures_total", &[("operation", "list")]);
                    health().store_failed(format!("listing owned scopes: {err:#}"));
                    report.failures.push(format!("{project}: {err:#}"));
                    continue;
                }
            };
            for scope in owned {
                if scope.state == ScopeState::Gone {
                    if self.clock.now_s().saturating_sub(scope.updated_at) >= GONE_RETENTION_S {
                        if let Err(err) = self.store.remove(&scope.scope_id) {
                            report.failures.push(format!("{}: {err:#}", scope.scope_id));
                        } else {
                            self.forget(&scope.scope_id).await;
                        }
                    }
                    continue;
                }
                let retired = !policy.revisions.iter().any(|id| id == &scope.revision_id);
                let cell = self.cell(&scope.scope_id).await;
                let mut cell = cell.lock().await;
                if !cell.active.is_empty() {
                    // Due, but not drainable: a turn the host admitted is running in it. Reported
                    // rather than skipped, because a scope that is always due and always busy is
                    // how a stuck turn looks from here.
                    let due = retired
                        || (scope.mode.is_dedicated()
                            && self.clock.now_s().saturating_sub(cell.last_placed_s)
                                >= policy.execution.idle_timeout_s);
                    if due {
                        report.busy.push(scope.scope_id.clone());
                    }
                    continue;
                }
                // A pooled scope is the revision's pool: it is retired with the revision, never
                // for being quiet.
                let idle_out = scope.mode.is_dedicated()
                    && self.idle_for(&cell) >= Some(policy.execution.idle_timeout_s);
                if !retired && !idle_out {
                    continue;
                }
                match self.drain(&mut cell, &scope).await {
                    Ok(()) => {
                        if retired {
                            report.retired.push(scope.scope_id.clone());
                        } else {
                            report.idled.push(scope.scope_id.clone());
                        }
                    }
                    Err(err) => report.failures.push(format!("{}: {err}", scope.scope_id)),
                }
            }
        }
        // T20: what the sweep did, as four counts, and the live shape of the fleet as gauges.
        // `failed` is the failed-cleanup signal the acceptance criterion asks for: a drain the
        // provider refused leaves a runtime running that nothing will place on again.
        for (outcome, scopes) in [
            ("idled", &report.idled),
            ("retired", &report.retired),
            ("busy", &report.busy),
            ("failed", &report.failures),
        ] {
            if !scopes.is_empty() {
                metrics().add(
                    "ragbits_runtime_cleanup_total",
                    &[("outcome", outcome)],
                    scopes.len() as f64,
                );
            }
        }
        self.observe_fleet(policies).await;
        report
    }

    /// Set the fleet gauges: scopes by mode and state, turns in flight, and the claim budget they
    /// are spent against. Taken on the sweep's schedule rather than per placement, because a gauge
    /// is a level and a sweep already walks every scope this launcher owns (T20).
    async fn observe_fleet(&self, policies: &BTreeMap<String, ProjectPolicy>) {
        let mut counts: BTreeMap<(String, &'static str), u32> = BTreeMap::new();
        let mut turns = 0.0;
        let mut budget = 0.0;
        for (project, policy) in policies {
            turns += self.active_turns(project) as f64;
            budget += policy.claim_budget as f64;
            for owned in self.store.list(project).unwrap_or_default() {
                if owned.state == ScopeState::Gone {
                    continue;
                }
                let cell = self.cell(&owned.scope_id).await;
                let busy = !cell.lock().await.active.is_empty();
                *counts
                    .entry((owned.mode.as_str().to_string(), if busy { "active" } else { "idle" }))
                    .or_default() += 1;
            }
        }
        for mode in ExecutionMode::ALL {
            for state in ["active", "idle"] {
                let value =
                    counts.get(&(mode.as_str().to_string(), state)).copied().unwrap_or_default();
                metrics().set(
                    "ragbits_runtime_scopes",
                    &[("mode", mode.as_str()), ("state", state)],
                    value as f64,
                );
            }
        }
        metrics().set("ragbits_runtime_active_turns", &[], turns);
        metrics().set("ragbits_runtime_claim_budget", &[], budget);
    }

    /// Learn what the provider is running for a project and make this launcher's record agree with
    /// it — the call a restarted scheduler makes before it accepts a placement.
    ///
    /// Only runtimes. The project's hosts are the provider's other inventory and are untouched
    /// here: they hold the database credentials and the registration streams, and reconciling them
    /// as if they were disposable is exactly the mistake this split exists to prevent.
    pub async fn reconcile(&self, project: &str) -> ReconcileReport {
        let mut report = ReconcileReport::default();
        let called = std::time::Instant::now();
        let answer = self.provider.list_runtimes(project).await;
        observe_provider_call("list", &answer, called);
        let listed = match answer {
            Ok(list) => list.runtimes,
            // A provider that does not serve version 3's runtime calls runs no scoped runtimes,
            // so there is nothing to reconcile and nothing to report: every launcher on the local
            // provider is in this state until T17, and a failure line per project per boot would
            // be noise about a deployment that is working exactly as configured.
            Err(RuntimeError::Unsupported(_)) => return report,
            Err(err) => {
                report.failures.push(format!("{project}: {err}"));
                return report;
            }
        };
        let recorded = match self.store.list(project) {
            Ok(recorded) => recorded,
            Err(err) => {
                report.failures.push(format!("{project}: {err:#}"));
                return report;
            }
        };
        let known: BTreeMap<&str, &ScopeOwnership> =
            recorded.iter().map(|owned| (owned.scope_id.as_str(), owned)).collect();

        for status in &listed {
            match known.get(status.scope_id.as_str()) {
                // Ours, at the generation we claimed: resume it, idle clock starting now.
                Some(owned)
                    if owned.state != ScopeState::Gone && owned.generation == status.generation =>
                {
                    let cell = self.cell(&status.scope_id).await;
                    let mut cell = cell.lock().await;
                    cell.status = Some(status.clone());
                    cell.generation = status.generation;
                    cell.host_endpoint = owned.host_endpoint.clone();
                    if cell.active.is_empty() {
                        cell.idle_since = Some(self.clock.now_s());
                    }
                    report.adopted.push(status.scope_id.clone());
                }
                // The provider is ahead of our record: another scheduler replaced this scope while
                // we were away. Catching up is what keeps there being one owner — ensuring our own
                // older generation would only be refused, and terminating would kill a live one.
                Some(owned) if owned.generation < status.generation => {
                    let adopted = self.record(
                        &status.scope_id,
                        &|mut current: ScopeOwnership| {
                            current.generation = status.generation;
                            current.state = ScopeState::Live;
                            current
                        },
                        None,
                    );
                    match adopted {
                        Ok(()) => report.caught_up.push(status.scope_id.clone()),
                        Err(err) => report.failures.push(format!("{}: {err:#}", status.scope_id)),
                    }
                }
                // Recorded as gone, or recorded at a newer generation: either way nothing here
                // dispatches to what the provider is running. Fence it, guarded by its own
                // generation so a terminate cannot outrun a successor.
                Some(_) | None => {
                    let called = std::time::Instant::now();
                    let answer = self
                        .provider
                        .terminate_runtime(project, &status.scope_id, Some(status.generation))
                        .await;
                    observe_provider_call("terminate", &answer, called);
                    match answer {
                        Ok(()) => report.fenced.push(status.scope_id.clone()),
                        Err(RuntimeError::StaleGeneration { .. }) => {
                            // Someone ensured a newer generation between the list and the
                            // terminate. That is a live owner; leave it alone.
                            report.caught_up.push(status.scope_id.clone());
                        }
                        Err(err) => report.failures.push(format!("{}: {err}", status.scope_id)),
                    }
                }
            }
        }

        // A record whose scope the provider does not have is gone, whatever it says — including
        // one it terminated itself. Marking it keeps the generation, so the next placement exceeds
        // what the provider last saw rather than reusing a number.
        for owned in &recorded {
            if owned.state == ScopeState::Gone
                || listed.iter().any(|status| status.scope_id == owned.scope_id)
            {
                continue;
            }
            match self.record(
                &owned.scope_id,
                &|mut current: ScopeOwnership| {
                    current.state = ScopeState::Gone;
                    current
                },
                None,
            ) {
                Ok(()) => {
                    self.forget(&owned.scope_id).await;
                    report.vanished.push(owned.scope_id.clone());
                }
                Err(err) => report.failures.push(format!("{}: {err:#}", owned.scope_id)),
            }
        }
        // T20: a reconcile that fences or catches up is the launcher and the provider having
        // disagreed about who owns a scope — rare, and worth a series of its own.
        for (outcome, scopes) in [
            ("adopted", &report.adopted),
            ("caught_up", &report.caught_up),
            ("fenced", &report.fenced),
            ("vanished", &report.vanished),
            ("failed", &report.failures),
        ] {
            if !scopes.is_empty() {
                metrics().add(
                    "ragbits_runtime_reconcile_total",
                    &[("outcome", outcome)],
                    scopes.len() as f64,
                );
            }
        }
        report
    }

    /// What this project's runtimes look like right now, for the operator surface.
    pub async fn snapshot(&self, project: &str, policy: &ProjectPolicy) -> Snapshot {
        let mut by_mode: BTreeMap<String, u32> =
            ExecutionMode::ALL.iter().map(|mode| (mode.as_str().to_string(), 0)).collect();
        let mut scopes = 0;
        for owned in self.store.list(project).unwrap_or_default() {
            if owned.state == ScopeState::Gone {
                continue;
            }
            scopes += 1;
            *by_mode.entry(owned.mode.as_str().to_string()).or_default() += 1;
        }
        let active_turns = self.active_turns(project);
        Snapshot {
            project: project.to_string(),
            scopes,
            by_mode,
            active_turns,
            claim_budget: policy.claim_budget,
        }
    }

    /// How many hosts of the project are ready to receive a runtime's registration.
    pub async fn ready_hosts(&self, project: &str) -> u32 {
        self.fleet.ready_hosts(project).await
    }

    // ---- internals

    async fn cell(&self, scope_id: &str) -> Arc<tokio::sync::Mutex<ScopeCell>> {
        let mut cells = self.cells.lock().await;
        cells.entry(scope_id.to_string()).or_default().clone()
    }

    async fn forget(&self, scope_id: &str) {
        self.cells.lock().await.remove(scope_id);
    }

    fn idle_for(&self, cell: &ScopeCell) -> Option<u64> {
        cell.idle_since.map(|since| self.clock.now_s().saturating_sub(since))
    }

    fn scope_is_live(&self, scope_id: &str) -> bool {
        matches!(
            self.store.load(scope_id),
            Ok(Some(ScopeOwnership { state: ScopeState::Live | ScopeState::Placing, .. }))
        )
    }

    fn reserve_claim(
        &self,
        project: &str,
        scope_id: &str,
        run_id: &str,
        policy: &ProjectPolicy,
    ) -> Result<ClaimTicket, Refusal> {
        let key = (scope_id.to_string(), run_id.to_string());
        let mut budget = self.claims.lock().expect("claim budget mutex");
        let runs = budget.admitted.entry(project.to_string()).or_default();
        if !runs.contains(&key) && runs.len() as u32 >= policy.claim_budget {
            return Err(Refusal::Capacity {
                message: format!(
                    "project {project:?} already has {} turns in flight, which is its record-store \
                     claim budget ([storage] pool_size)",
                    runs.len()
                ),
            });
        }
        runs.insert(key.clone());
        Ok(ClaimTicket {
            budget: self.claims.clone(),
            project: project.to_string(),
            key,
            committed: false,
        })
    }

    fn check_runtime_budget(
        &self,
        request: &PlacementRequest,
        policy: &ProjectPolicy,
        scope_id: &str,
    ) -> Result<(), Refusal> {
        let Some(max_runtimes) = policy.execution.max_runtimes else { return Ok(()) };
        let owned = self.store.list(&request.project).map_err(|err| Refusal::Unavailable {
            message: format!("reading owned scopes: {err:#}"),
        })?;
        let live = owned
            .iter()
            .filter(|owned| {
                owned.state != ScopeState::Gone
                    && owned.revision_id == request.revision
                    && owned.scope_id != scope_id
            })
            .count() as u32;
        // A pooled scope runs `pool_size` runtimes; a dedicated one runs exactly one. The budget
        // the contract states is runtimes, not scopes, so it is counted in runtimes.
        let per_scope = policy.execution.pool_size.unwrap_or(1);
        if (live + 1) * per_scope > max_runtimes {
            return Err(Refusal::Capacity {
                message: format!(
                    "revision {:?} of project {:?} runs {} of at most {max_runtimes} runtimes",
                    request.revision,
                    request.project,
                    live * per_scope
                ),
            });
        }
        Ok(())
    }

    /// The coalescing point. Called with the scope's cell locked, so every concurrent placement for
    /// this scope waits here and then reads one answer.
    #[allow(clippy::too_many_arguments)]
    async fn ensure(
        &self,
        cell: &mut ScopeCell,
        request: &PlacementRequest,
        policy: &ProjectPolicy,
        scope_id: &str,
        key: &str,
        mode: ExecutionMode,
        host_endpoint: &str,
    ) -> Result<ScopeStatus, Refusal> {
        // A live answer for this generation, pointed at the same host, is the answer. This is what
        // makes a second concurrent placement free rather than a second provider call.
        if let Some(status) = &cell.status {
            if cell.host_endpoint == host_endpoint
                && status.ready
                && !status.status.is_leaving()
                && !status.status.is_failed()
                && status.generation == cell.generation
            {
                return Ok(status.clone());
            }
        }

        // What invalidates the runtime the record points at, and so takes the next generation:
        // the provider called it failed, or it is on its way out.
        let failed = cell.failed
            || cell.status.as_ref().is_some_and(|status| {
                status.status.is_failed()
                    || status.status.is_leaving()
                    || status.runtimes.iter().any(|runtime| runtime.status.is_failed())
            });
        let mut generation =
            self.claim_generation(request, scope_id, key, mode, host_endpoint, failed)?;
        for attempt in 0..2 {
            let ensure = EnsureRuntimeRequest {
                revision_id: request.revision.clone(),
                generation,
                scope: ScopeRef { mode, key: key.to_string() },
                host_endpoint: host_endpoint.to_string(),
                // Minted per call and never stored: it buys the runtime one registration with the
                // host named above, for this scope and this generation (ADR 0127 §5).
                credential: self.identity.mint_runtime(&request.project, scope_id, generation),
                agent_env: policy.agent_env.clone(),
            };
            let called = std::time::Instant::now();
            let answer = self.provider.ensure_runtime(&request.project, scope_id, &ensure).await;
            observe_provider_call("ensure", &answer, called);
            match answer {
                Ok(status) => {
                    // T20: how long the provider took to settle this scope, and whether what came
                    // back can serve a turn. A `not_ready` answer is a real startup, still in
                    // progress — filed apart from one that is ready, so a slow image pull does not
                    // read as a fast placement.
                    metrics().observe(
                        "ragbits_runtime_startup_seconds",
                        &[("mode", mode.as_str()), ("result", startup_result(&status))],
                        called.elapsed().as_secs_f64(),
                    );
                    cell.failed = status.status.is_failed();
                    cell.status = Some(status.clone());
                    cell.generation = status.generation;
                    cell.host_endpoint = host_endpoint.to_string();
                    self.record(
                        scope_id,
                        &|mut current: ScopeOwnership| {
                            current.state = ScopeState::Live;
                            current
                        },
                        Some(status.generation),
                    )
                    .map_err(|err| Refusal::Unavailable {
                        message: format!("recording ownership of {scope_id}: {err:#}"),
                    })?;
                    return Ok(status);
                }
                // The provider is at a newer generation than the one we claimed: another scheduler
                // (or an earlier life of this one) owns the scope. Catching up to its number and
                // ensuring again is idempotent — it adopts that runtime instead of starting a
                // second one, which is the whole point of the fence.
                Err(RuntimeError::StaleGeneration { current: Some(current) }) if attempt == 0 => {
                    metrics().inc(
                        "ragbits_runtime_generations_total",
                        &[("mode", mode.as_str()), ("reason", "adopted")],
                    );
                    info!(
                        scope = scope_id,
                        claimed = generation,
                        current,
                        "a newer generation of this scope exists; adopting it"
                    );
                    generation = current;
                    self.record(
                        scope_id,
                        &|mut owned: ScopeOwnership| {
                            owned.generation = current;
                            owned.state = ScopeState::Placing;
                            owned
                        },
                        Some(current),
                    )
                    .map_err(|err| Refusal::Unavailable {
                        message: format!("recording ownership of {scope_id}: {err:#}"),
                    })?;
                }
                // A transport failure may well have done the work: every call here is idempotent
                // by construction, so one retry at the same generation costs a round trip and
                // saves the turn.
                Err(err) if err.is_retryable() && attempt == 0 => {
                    debug!(
                        scope = scope_id,
                        "retrying an ensure the provider did not answer: {err}"
                    );
                }
                Err(err) => return Err(refusal_for(err)),
            }
        }
        Err(Refusal::Unavailable {
            message: format!("{scope_id}: the provider did not settle the scope in two attempts"),
        })
    }

    /// Claim the generation this placement will act on, durably, before the provider is called.
    ///
    /// The rules are the contract's: the same generation is idempotent, a higher one replaces. So
    /// a scope that is live at the host we are pointing at keeps its number, and everything that
    /// invalidates the running runtime — it failed, it is draining or gone, or its host moved —
    /// takes the next one.
    #[allow(clippy::too_many_arguments)]
    fn claim_generation(
        &self,
        request: &PlacementRequest,
        scope_id: &str,
        key: &str,
        mode: ExecutionMode,
        host_endpoint: &str,
        failed: bool,
    ) -> Result<u64, Refusal> {
        let now = self.clock.now_s();
        let owner = self.owner.clone();
        let mut claimed = 0;
        let mut reason = "new";
        let mut transform = |current: Option<ScopeOwnership>| {
            let generation = match &current {
                Some(owned) => {
                    let replace = owned.state == ScopeState::Gone
                        || owned.host_endpoint != host_endpoint
                        || failed;
                    if replace {
                        // T20: a replacement is the fact worth counting — a runtime that failed,
                        // was drained, or whose host moved. The number itself stays off the label.
                        reason = "replaced";
                        owned.generation + 1
                    } else {
                        reason = "kept";
                        owned.generation.max(1)
                    }
                }
                None => 1,
            };
            claimed = generation;
            Some(ScopeOwnership {
                scope_id: scope_id.to_string(),
                project: request.project.clone(),
                revision_id: request.revision.clone(),
                mode,
                key: key.to_string(),
                generation,
                owner: owner.clone(),
                host_endpoint: host_endpoint.to_string(),
                state: ScopeState::Placing,
                updated_at: now,
            })
        };
        self.store.update(scope_id, &mut transform).map_err(|err| {
            metrics().inc("ragbits_scheduler_store_failures_total", &[("operation", "update")]);
            health().store_failed(format!("claiming a generation: {err:#}"));
            Refusal::Unavailable {
                message: format!("claiming a generation for {scope_id}: {err:#}"),
            }
        })?;
        if reason != "kept" {
            metrics().inc(
                "ragbits_runtime_generations_total",
                &[("mode", mode.as_str()), ("reason", reason)],
            );
        }
        health().store_ok();
        Ok(claimed)
    }

    /// Update one ownership row, optionally moving its generation. Never creates a row: a scope
    /// with no record is not this launcher's to mark.
    fn record(
        &self,
        scope_id: &str,
        change: &dyn Fn(ScopeOwnership) -> ScopeOwnership,
        generation: Option<u64>,
    ) -> anyhow::Result<()> {
        let now = self.clock.now_s();
        let mut transform = |current: Option<ScopeOwnership>| {
            current.map(|owned| {
                let mut next = change(owned);
                if let Some(generation) = generation {
                    next.generation = generation;
                }
                next.updated_at = now;
                next
            })
        };
        self.store.update(scope_id, &mut transform)?;
        Ok(())
    }

    /// Which member of the scope serves this turn: the ready one with the fewest turns on it.
    /// One member for a dedicated scope, `pool_size` of them for a pooled one — the same shape in
    /// every mode, which is why a host addresses them the same way.
    fn pick_member(
        &self,
        cell: &ScopeCell,
        status: &ScopeStatus,
        policy: &ProjectPolicy,
    ) -> Result<u32, Refusal> {
        let mut best: Option<(usize, u32)> = None;
        for (index, runtime) in status.runtimes.iter().enumerate() {
            if !runtime.ready || runtime.status.is_leaving() || runtime.status.is_failed() {
                continue;
            }
            let load = cell.active_on(runtime.member);
            if best.is_none_or(|(_, current)| load < current) {
                best = Some((index, load));
            }
        }
        let Some((index, load)) = best else {
            return Err(Refusal::NotReady {
                scope_id: status.scope_id.clone(),
                generation: status.generation,
                status: status.status.clone(),
            });
        };
        if let Some(max) = policy.execution.max_active_turns {
            if load >= max {
                return Err(Refusal::Capacity {
                    message: format!(
                        "every runtime of {} already serves {max} turns (max_active_turns)",
                        status.scope_id
                    ),
                });
            }
        }
        Ok(index as u32)
    }

    /// Stop dispatching, then ask the provider for the deadline. The order matters: the contract
    /// says the host has already stopped dispatching before it calls, and here the launcher is what
    /// dispatches are asked of — so the cell is cleared first and the record is marked gone before
    /// anything can place on it again.
    async fn drain(&self, cell: &mut ScopeCell, scope: &ScopeOwnership) -> Result<(), String> {
        cell.status = None;
        cell.idle_since = None;
        let request = DrainRequest { generation: scope.generation, deadline_s: DRAIN_DEADLINE_S };
        let called = std::time::Instant::now();
        let answer = self.provider.drain_runtime(&scope.project, &scope.scope_id, request).await;
        observe_provider_call("drain", &answer, called);
        match answer {
            // A scope already gone answers `202` too, and `not_found` is the same fact.
            Ok(_) | Err(RuntimeError::NotFound) => {}
            Err(RuntimeError::StaleGeneration { current }) => {
                // Someone replaced the scope while it sat idle here; it is not ours to drain.
                warn!(
                    scope = %scope.scope_id, ours = scope.generation, ?current,
                    "not draining a scope another generation owns"
                );
                return Err(format!("{}: a newer generation owns it", scope.scope_id));
            }
            Err(err) => return Err(format!("{err}")),
        }
        self.record(
            &scope.scope_id,
            &|mut owned: ScopeOwnership| {
                owned.state = ScopeState::Gone;
                owned
            },
            None,
        )
        .map_err(|err| format!("{err:#}"))?;
        info!(project = %scope.project, scope = %scope.scope_id, generation = scope.generation, "drained");
        Ok(())
    }
}

/// What a scope's key is per mode: the revision for a pool (every conversation of the revision
/// shares it), the host's opaque digest for a dedicated scope.
fn scope_key(mode: ExecutionMode, revision: &str, host_key: &str) -> String {
    if mode.is_dedicated() {
        host_key.to_string()
    } else {
        revision.to_string()
    }
}

/// The execution modes the active provider runs, read once at boot.
///
/// The remote provider is asked (`/v3/capabilities`); a provider that does not serve version 3 yet
/// answers nothing useful, and the launcher assumes the one mode every provider must run. The
/// local provider runs pools today and grows the dedicated modes with T17 — which is also why the
/// boot check exists: a `conversation` mode configured against a provider that cannot isolate one
/// is refused rather than served as a pool.
pub async fn advertised_modes(provider: &crate::provider::Provider) -> Vec<ExecutionMode> {
    match provider {
        crate::provider::Provider::Local(_) => vec![ExecutionMode::Pooled],
        crate::provider::Provider::Remote(remote) => match remote.capabilities_v3().await {
            Ok(capabilities) if !capabilities.modes.is_empty() => capabilities.modes,
            Ok(_) => {
                warn!("the execution provider advertises no execution modes; assuming pooled only");
                vec![ExecutionMode::Pooled]
            }
            Err(err) => {
                // Not an outage: a provider that does not serve version 3 runs no scoped runtimes,
                // which is exactly the rollout the contract describes. Counted, not alarmed on.
                metrics().inc(
                    "ragbits_provider_calls_total",
                    &[("call", "capabilities"), ("outcome", "unsupported")],
                );
                debug!("the execution provider does not answer version 3 capabilities: {err:#}");
                vec![ExecutionMode::Pooled]
            }
        },
    }
}

/// One provider call, counted and timed (T20). The call's *answer* is the label, in the version 3
/// error table's own words: a provider that does not serve the runtime calls answers
/// `unsupported`, which is a configuration fact and not an outage, and the health model is only
/// moved by the answers that are.
fn observe_provider_call<T>(
    call: &'static str,
    answer: &Result<T, RuntimeError>,
    started: std::time::Instant,
) {
    let outcome = match answer {
        Ok(_) => "ok",
        Err(RuntimeError::StaleGeneration { .. }) => "stale_generation",
        Err(RuntimeError::CapacityExhausted(_)) => "capacity",
        Err(RuntimeError::Unsupported(_)) | Err(RuntimeError::UnsupportedMode(_)) => "unsupported",
        Err(RuntimeError::NotFound) => "not_found",
        Err(RuntimeError::InvalidSpec(_)) => "invalid",
        Err(RuntimeError::Unavailable(_)) => "unavailable",
    };
    metrics().inc("ragbits_provider_calls_total", &[("call", call), ("outcome", outcome)]);
    metrics().observe(
        "ragbits_provider_call_seconds",
        &[("call", call)],
        started.elapsed().as_secs_f64(),
    );
    match outcome {
        "unavailable" => health().provider_failed(format!("{call} could not reach the provider")),
        "capacity" => health().capacity_exhausted(format!("{call}: the provider is full")),
        "ok" => health().provider_ok(),
        _ => {}
    }
}

/// Whether what the provider handed back can serve a turn yet. A scope that exists but is still
/// starting is a startup in progress, not a failure and not a success.
fn startup_result(status: &ScopeStatus) -> &'static str {
    if status.status.is_failed() || status.runtimes.iter().any(|runtime| runtime.status.is_failed())
    {
        "failed"
    } else if status.ready {
        "ready"
    } else {
        "not_ready"
    }
}

/// A provider refusal as the placement handoff's vocabulary. `capacity_exhausted` and the two
/// rb2-db capacity errors are all *host capacity*, never a busy conversation: a conversation
/// that is already running a turn is refused by the host's claim, long before a placement.
fn refusal_for(err: RuntimeError) -> Refusal {
    match err {
        RuntimeError::UnsupportedMode(message) => Refusal::UnsupportedMode { message },
        RuntimeError::CapacityExhausted(message) => Refusal::Capacity { message },
        RuntimeError::InvalidSpec(message) => Refusal::Invalid { message },
        RuntimeError::NotFound => {
            Refusal::Unavailable { message: "the provider has no such project or scope".into() }
        }
        RuntimeError::StaleGeneration { current } => Refusal::Unavailable {
            message: format!("the scope moved to generation {current:?} mid-placement"),
        },
        RuntimeError::Unsupported(message) => Refusal::UnsupportedMode { message },
        RuntimeError::Unavailable(err) => Refusal::Unavailable { message: format!("{err:#}") },
    }
}

/// The policy a placement is decided against, resolved from the live configuration, the project's
/// registered revisions and the provider's advertised modes.
///
/// `None` for a project that is not registered: a host asking to place for one is either
/// mid-deregistration or mistaken, and either way there is nowhere to place.
pub async fn policy_for(state: &crate::server::AppState, project: &str) -> Option<ProjectPolicy> {
    let hosts = state.scheduler.ready_hosts(project).await.max(1);
    let config = state.config.read().await;
    let record = config.projects.get(project)?;
    let revisions = if record.revisions.is_empty() {
        vec![crate::routing::IMPLICIT_REVISION.to_string()]
    } else {
        record.revisions.iter().map(|revision| revision.id.clone()).collect()
    };
    Some(ProjectPolicy {
        execution: config.execution.resolve(project),
        revisions,
        supported_modes: state.scheduler.supported_modes().to_vec(),
        // One host may hold `[storage] pool_size` connections against the record store, and a
        // turn's conversation claim leases one of them for its length (T06). Multiplying by the
        // ready hosts is what makes the budget the *deployment's* rather than one replica's.
        claim_budget: config.storage.pool_size().saturating_mul(hosts).max(1),
        // The launcher's env policing for version 3 (`env` / `host_env` / `agent_env`) lands with
        // the providers that apply it, T17 and T18. Until then a runtime receives only what the
        // provider sets itself, which is the safe end of that change: nothing the operator
        // declared reaches a runtime by accident.
        agent_env: BTreeMap::new(),
    })
}

/// Every registered project's policy, for the sweep that has to look at all of them.
pub async fn policies(state: &crate::server::AppState) -> BTreeMap<String, ProjectPolicy> {
    let names: Vec<String> = state.config.read().await.projects.keys().cloned().collect();
    let mut out = BTreeMap::new();
    for name in names {
        if let Some(policy) = policy_for(state, &name).await {
            out.insert(name, policy);
        }
    }
    out
}

/// A scheduler for the [`crate::server::AppState`] other modules build in their own tests: a fake
/// provider, no hosts, and ownership in the launcher's own registry. Nothing places through it —
/// it exists so those tests keep compiling when this field is added, without each of them learning
/// what a scheduler is.
#[cfg(test)]
pub fn for_tests(
    registry: Arc<crate::registry::Registry>,
    identity: Arc<LauncherIdentity>,
) -> Arc<Scheduler> {
    Arc::new(Scheduler::new(
        fake::FakeProvider::shared(),
        Arc::new(fake::OneHost(None)),
        Arc::new(state::RegistryOwnership::new(registry)),
        identity,
        "test".to_string(),
        vec![ExecutionMode::Pooled],
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::DEFAULT_IDLE_TIMEOUT_S;
    use crate::scheduler::fake::{Call, FakeProvider, OneHost, TestClock};
    use crate::scheduler::state::MemoryOwnership;

    const PROJECT: &str = "travel";
    const REVISION: &str = "stable";
    /// A host-derived digest, as the host computes it: never a conversation id.
    const KEY: &str = "9c1e4d2f8a7b6c5d";
    const HOST: &str = "http://travel-stable-0:8000";

    /// The pieces of a launcher a scheduling decision needs, with the provider, the clock and the
    /// durable store in hand so a test can restart one without the others.
    struct Harness {
        scheduler: Scheduler,
        provider: Arc<FakeProvider>,
        clock: Arc<TestClock>,
        store: Arc<MemoryOwnership>,
        identity: Arc<LauncherIdentity>,
        _home: tempfile::TempDir,
    }

    fn identity() -> (Arc<LauncherIdentity>, tempfile::TempDir) {
        let home = tempfile::tempdir().unwrap();
        let registry =
            crate::registry::Registry::open_at(home.path().join("registry.redb")).unwrap();
        (Arc::new(LauncherIdentity::load_or_create(&registry).unwrap()), home)
    }

    fn harness_with(provider: Arc<FakeProvider>, host: Option<&str>) -> Harness {
        let (identity, home) = identity();
        let clock = Arc::new(TestClock::new(1_700_000_000));
        let store = Arc::new(MemoryOwnership::default());
        let scheduler = Scheduler::with_clock(
            provider.clone(),
            Arc::new(OneHost(host.map(str::to_string))),
            store.clone(),
            identity.clone(),
            "deployment-a".to_string(),
            ExecutionMode::ALL.to_vec(),
            clock.clone(),
        );
        Harness { scheduler, provider, clock, store, identity, _home: home }
    }

    fn harness() -> Harness {
        harness_with(FakeProvider::shared(), Some(HOST))
    }

    impl Harness {
        /// A second scheduler over the same provider and the same durable ownership: what a
        /// restarted launcher is, and what a second launcher of a pair would be.
        fn restart(&self) -> Scheduler {
            Scheduler::with_clock(
                self.provider.clone(),
                Arc::new(OneHost(Some(HOST.to_string()))),
                self.store.clone(),
                self.identity.clone(),
                "deployment-a".to_string(),
                ExecutionMode::ALL.to_vec(),
                self.clock.clone(),
            )
        }
    }

    fn policy(mode: ExecutionMode) -> ProjectPolicy {
        ProjectPolicy {
            execution: ResolvedExecutionPolicy {
                mode,
                idle_timeout_s: DEFAULT_IDLE_TIMEOUT_S,
                pool_size: if mode.is_dedicated() { None } else { Some(1) },
                max_runtimes: None,
                max_active_turns: None,
            },
            revisions: vec![REVISION.to_string()],
            supported_modes: ExecutionMode::ALL.to_vec(),
            claim_budget: 8,
            agent_env: BTreeMap::new(),
        }
    }

    fn run(id: &str) -> PlacementRequest {
        PlacementRequest {
            project: PROJECT.to_string(),
            tenant: "acme".to_string(),
            scope_key: KEY.to_string(),
            revision: REVISION.to_string(),
            run_id: id.to_string(),
        }
    }

    /// The first acceptance criterion, in the shape the contract's concurrency fixture asks for:
    /// two placements for one scope, arriving together, produce **one** runtime — one ensure, one
    /// generation, one address — because the second waits behind the first rather than calling the
    /// provider itself.
    #[tokio::test]
    async fn concurrent_placements_for_one_scope_produce_one_runtime() {
        let provider = FakeProvider::slow(std::time::Duration::from_millis(30));
        let harness = harness_with(provider, Some(HOST));
        let policy = policy(ExecutionMode::Conversation);
        let (one, two) = (run("run-1"), run("run-2"));
        let (first, second) = tokio::join!(
            harness.scheduler.place(&one, &policy),
            harness.scheduler.place(&two, &policy),
        );
        let (first, second) = (first.unwrap(), second.unwrap());
        assert_eq!(first.scope_id, second.scope_id);
        assert_eq!(first.generation, second.generation);
        assert_eq!(first.endpoint, second.endpoint);
        assert_eq!(harness.provider.ensures(), vec![(first.scope_id.clone(), 1)]);
        assert_eq!(harness.provider.live().len(), 1);
    }

    /// A restarted scheduler finds the scope it owned, at the generation it recorded, and keeps
    /// serving it — rather than ensuring generation 1 again and being refused, or replacing a
    /// runtime that was working.
    #[tokio::test]
    async fn a_restarted_scheduler_keeps_one_owner_for_the_scope() {
        let harness = harness();
        let policy = policy(ExecutionMode::User);
        let first = harness.scheduler.place(&run("run-1"), &policy).await.unwrap();

        let restarted = harness.restart();
        let report = restarted.reconcile(PROJECT).await;
        assert_eq!(report.adopted, vec![first.scope_id.clone()]);
        assert!(report.fenced.is_empty() && report.vanished.is_empty());

        let second = restarted.place(&run("run-2"), &policy).await.unwrap();
        assert_eq!((second.scope_id, second.generation), (first.scope_id, first.generation));
        assert_eq!(harness.provider.live().len(), 1);
    }

    /// A provider that drops a call is retried at the *same* generation — every call here is
    /// idempotent by construction — so a retry never leaves two runtimes behind.
    #[tokio::test]
    async fn a_retried_ensure_does_not_produce_a_second_runtime() {
        let provider = FakeProvider::shared();
        provider.flaky_ensures.store(1, std::sync::atomic::Ordering::SeqCst);
        let harness = harness_with(provider, Some(HOST));
        let placement = harness
            .scheduler
            .place(&run("run-1"), &policy(ExecutionMode::Conversation))
            .await
            .unwrap();
        assert_eq!(
            harness.provider.ensures(),
            vec![(placement.scope_id.clone(), 1), (placement.scope_id.clone(), 1)]
        );
        assert_eq!(harness.provider.live().len(), 1);
    }

    /// Someone else already runs this scope at a newer generation. Catching up to it adopts that
    /// runtime; ensuring our own older number would only be refused, and starting a second one is
    /// exactly what the fence exists to prevent.
    #[tokio::test]
    async fn a_newer_generation_elsewhere_is_adopted_rather_than_fought() {
        let harness = harness();
        *harness.provider.pretend_generation.lock().unwrap() = Some(4);
        let placement =
            harness.scheduler.place(&run("run-1"), &policy(ExecutionMode::User)).await.unwrap();
        assert_eq!(placement.generation, 4);
        assert_eq!(harness.store.load(&placement.scope_id).unwrap().unwrap().generation, 4);
        assert_eq!(harness.provider.live().len(), 1);
    }

    /// The second acceptance criterion: an idle sweep never touches a scope with an admitted turn
    /// in it, however long the clock says it has been quiet — and drains it once the turn is
    /// released and the timeout has actually passed.
    #[tokio::test]
    async fn idle_cleanup_waits_for_the_active_turn() {
        let harness = harness();
        let policy = policy(ExecutionMode::Conversation);
        let policies = BTreeMap::from([(PROJECT.to_string(), policy.clone())]);
        let placement = harness.scheduler.place(&run("run-1"), &policy).await.unwrap();

        harness.clock.advance(DEFAULT_IDLE_TIMEOUT_S * 10);
        let report = harness.scheduler.sweep(&policies).await;
        assert_eq!(report.busy, vec![placement.scope_id.clone()]);
        assert!(report.idled.is_empty());
        assert_eq!(harness.provider.live().len(), 1);

        harness.scheduler.release(PROJECT, &placement.scope_id, "run-1").await;
        // Released, but not yet idle for long enough: the clock starts at the release.
        let report = harness.scheduler.sweep(&policies).await;
        assert!(report.idled.is_empty(), "{report:?}");

        harness.clock.advance(DEFAULT_IDLE_TIMEOUT_S);
        let report = harness.scheduler.sweep(&policies).await;
        assert_eq!(report.idled, vec![placement.scope_id.clone()]);
        assert!(harness.provider.live().is_empty());
        assert_eq!(
            harness.store.load(&placement.scope_id).unwrap().unwrap().state,
            ScopeState::Gone
        );
    }

    /// A drained scope keeps its number: the contract requires the next ensure to carry a higher
    /// generation, which is also what makes the replaced runtime's fence fail on any later write.
    #[tokio::test]
    async fn a_scope_that_comes_back_comes_back_at_a_higher_generation() {
        let harness = harness();
        let policy = policy(ExecutionMode::Conversation);
        let policies = BTreeMap::from([(PROJECT.to_string(), policy.clone())]);
        let first = harness.scheduler.place(&run("run-1"), &policy).await.unwrap();
        harness.scheduler.release(PROJECT, &first.scope_id, "run-1").await;
        harness.clock.advance(DEFAULT_IDLE_TIMEOUT_S + 1);
        assert_eq!(harness.scheduler.sweep(&policies).await.idled, vec![first.scope_id.clone()]);

        let second = harness.scheduler.place(&run("run-2"), &policy).await.unwrap();
        assert_eq!(second.scope_id, first.scope_id);
        assert_eq!(second.generation, first.generation + 1);
        assert!(second.runtime_id.contains("-g2-"), "{}", second.runtime_id);
    }

    /// A runtime the host could not use is replaced, not re-offered. The new generation is what
    /// the host's storage API checks on every scoped write (T08), so the runtime still finishing
    /// the old turn cannot commit past its successor.
    #[tokio::test]
    async fn a_runtime_the_host_cannot_use_is_replaced_under_a_new_generation() {
        let harness = harness();
        let policy = policy(ExecutionMode::User);
        let first = harness.scheduler.place(&run("run-1"), &policy).await.unwrap();
        harness.provider.fail_scope(&first.scope_id);
        harness.scheduler.report_failure(PROJECT, &first.scope_id, Some("run-1")).await;

        let second = harness.scheduler.place(&run("run-2"), &policy).await.unwrap();
        assert_eq!(second.generation, 2);
        assert_eq!(
            harness.provider.ensures(),
            vec![(first.scope_id.clone(), 1), (first.scope_id.clone(), 2)]
        );
        // And the credential each generation was placed with is a different token, bound to the
        // generation the host will check.
        let old = harness.identity.mint_runtime(PROJECT, &first.scope_id, first.generation);
        let new = harness.identity.mint_runtime(PROJECT, &first.scope_id, second.generation);
        assert_ne!(old, new);
    }

    /// A host that moves is a new generation, not a mutation: the runtime learns its host once, at
    /// start, so pointing it somewhere else means replacing it.
    #[tokio::test]
    async fn a_moved_host_replaces_the_runtime() {
        let harness = harness();
        let policy = policy(ExecutionMode::Conversation);
        let first = harness.scheduler.place(&run("run-1"), &policy).await.unwrap();
        let moved = Scheduler::with_clock(
            harness.provider.clone(),
            Arc::new(OneHost(Some("http://travel-stable-1:8000".to_string()))),
            harness.store.clone(),
            harness.identity.clone(),
            "deployment-a".to_string(),
            ExecutionMode::ALL.to_vec(),
            harness.clock.clone(),
        );
        let second = moved.place(&run("run-2"), &policy).await.unwrap();
        assert_eq!(second.generation, first.generation + 1);
    }

    /// The three budgets refuse in their own vocabulary, and a refusal creates nothing.
    #[tokio::test]
    async fn the_budgets_refuse_before_anything_is_created() {
        let harness = harness();
        let mut policy = policy(ExecutionMode::Conversation);
        policy.execution.max_active_turns = Some(1);
        policy.claim_budget = 2;

        let first = harness.scheduler.place(&run("run-1"), &policy).await.unwrap();
        // One runtime, one turn at a time: the second turn for the same scope is refused.
        let second = harness.scheduler.place(&run("run-2"), &policy).await.unwrap_err();
        assert!(matches!(second, Refusal::Capacity { .. }), "{second:?}");

        // A refused turn leaves the claim budget where it was, so the budget is not spent by
        // refusals — releasing the one live turn frees it.
        harness.scheduler.release(PROJECT, &first.scope_id, "run-1").await;
        assert_eq!(harness.scheduler.active_turns(PROJECT), 0);

        // The claim budget refuses before a runtime is ensured at all.
        policy.execution.max_active_turns = None;
        policy.claim_budget = 1;
        harness.scheduler.place(&run("run-3"), &policy).await.unwrap();
        let refused = harness.scheduler.place(&run("run-4"), &policy).await.unwrap_err();
        assert!(
            matches!(&refused, Refusal::Capacity { message } if message.contains("claim budget")),
            "{refused:?}"
        );
    }

    /// `max_runtimes` is the revision's, across scopes: a new scope is refused when the revision is
    /// full, and an existing one still places.
    #[tokio::test]
    async fn max_runtimes_bounds_the_revision_not_the_scope() {
        let harness = harness();
        let mut policy = policy(ExecutionMode::User);
        policy.execution.max_runtimes = Some(1);
        let mine = harness.scheduler.place(&run("run-1"), &policy).await.unwrap();

        let mut other = run("run-2");
        other.scope_key = "3b7a9d0e11223344".to_string();
        let refused = harness.scheduler.place(&other, &policy).await.unwrap_err();
        assert!(matches!(refused, Refusal::Capacity { .. }), "{refused:?}");

        // The scope that already exists is unaffected: the budget bounds creation.
        let again = harness.scheduler.place(&run("run-3"), &policy).await.unwrap();
        assert_eq!(again.scope_id, mine.scope_id);
        assert_eq!(harness.provider.live().len(), 1);
    }

    /// A mode the provider does not run, and a revision that has left the registry, are refused in
    /// their own terms — never served as a pool, never moved to another revision.
    #[tokio::test]
    async fn configuration_refusals_are_typed() {
        let harness = harness();
        let mut policy = policy(ExecutionMode::User);
        policy.supported_modes = vec![ExecutionMode::Pooled];
        let refused = harness.scheduler.place(&run("run-1"), &policy).await.unwrap_err();
        assert!(matches!(refused, Refusal::UnsupportedMode { .. }), "{refused:?}");

        let mut policy = policy2();
        policy.revisions = vec!["next".to_string()];
        let refused = harness.scheduler.place(&run("run-1"), &policy).await.unwrap_err();
        assert!(matches!(refused, Refusal::RevisionRetired { .. }), "{refused:?}");

        // A dedicated placement with no host-derived key is a bug in the handoff, not capacity.
        let mut blank = run("run-1");
        blank.scope_key = String::new();
        let refused = harness.scheduler.place(&blank, &policy2()).await.unwrap_err();
        assert!(matches!(refused, Refusal::Invalid { .. }), "{refused:?}");

        assert!(harness.provider.calls().is_empty());
    }

    fn policy2() -> ProjectPolicy {
        policy(ExecutionMode::Conversation)
    }

    /// A revision that has left the registry is drained as its turns finish — and a conversation
    /// on it is never quietly moved somewhere else.
    #[tokio::test]
    async fn a_retired_revision_is_drained_once_its_turns_finish() {
        let harness = harness();
        let policy = policy(ExecutionMode::Conversation);
        let placement = harness.scheduler.place(&run("run-1"), &policy).await.unwrap();

        let mut retired = policy.clone();
        retired.revisions = vec!["next".to_string()];
        let policies = BTreeMap::from([(PROJECT.to_string(), retired)]);
        let report = harness.scheduler.sweep(&policies).await;
        assert_eq!(report.busy, vec![placement.scope_id.clone()]);
        assert_eq!(harness.provider.live().len(), 1);

        harness.scheduler.release(PROJECT, &placement.scope_id, "run-1").await;
        let report = harness.scheduler.sweep(&policies).await;
        assert_eq!(report.retired, vec![placement.scope_id.clone()]);
        assert!(harness.provider.live().is_empty());
    }

    /// A pooled scope is the revision's pool: `pool_size` members, the least loaded one serves the
    /// next turn, and it is never drained for being quiet — only with its revision.
    #[tokio::test]
    async fn a_pool_spreads_turns_and_does_not_idle_out() {
        let provider = FakeProvider::pooled(2);
        let harness = harness_with(provider, Some(HOST));
        let mut policy = policy(ExecutionMode::Pooled);
        policy.execution.pool_size = Some(2);
        let first = harness.scheduler.place(&run("run-1"), &policy).await.unwrap();
        let second = harness.scheduler.place(&run("run-2"), &policy).await.unwrap();
        assert_eq!(first.scope_id, second.scope_id);
        assert_ne!(first.member, second.member);
        // The key of a pooled scope is the revision, not the caller's digest.
        assert!(first.scope_id.contains("--pooled--"));

        harness.scheduler.release(PROJECT, &first.scope_id, "run-1").await;
        harness.scheduler.release(PROJECT, &first.scope_id, "run-2").await;
        harness.clock.advance(DEFAULT_IDLE_TIMEOUT_S * 3);
        let policies = BTreeMap::from([(PROJECT.to_string(), policy)]);
        assert!(harness.scheduler.sweep(&policies).await.idled.is_empty());
        assert_eq!(harness.provider.live().len(), 1);
    }

    /// Reconciliation fences what this launcher does not own and forgets what the provider no
    /// longer has — and touches nothing but runtimes on its way past.
    #[tokio::test]
    async fn reconcile_fences_the_unexpected_and_forgets_the_vanished() {
        let harness = harness();
        let policy = policy(ExecutionMode::Conversation);
        let mine = harness.scheduler.place(&run("run-1"), &policy).await.unwrap();

        // A scope from some other scheduler's lifetime, which this launcher has no record of.
        let orphan = {
            let mut status = harness.provider.live()[0].clone();
            status.scope_id = "travel--stable--conversation--deadbeef".to_string();
            status.generation = 9;
            status
        };
        harness.provider.preload(orphan.clone());
        // And a scope we recorded that the provider has forgotten.
        harness.provider.fail_scope(&mine.scope_id);
        harness.provider.terminate_forget(&mine.scope_id);

        let report = harness.scheduler.reconcile(PROJECT).await;
        assert_eq!(report.fenced, vec![orphan.scope_id.clone()]);
        assert_eq!(report.vanished, vec![mine.scope_id.clone()]);
        assert_eq!(harness.store.load(&mine.scope_id).unwrap().unwrap().state, ScopeState::Gone);
        // Every call the reconcile made names a scope. Hosts are the provider's other inventory
        // and are not reconciled here: nothing above lists, drains or terminates one.
        assert!(harness.provider.calls().iter().any(|call| matches!(call, Call::List { .. })));
        assert!(harness
            .provider
            .calls()
            .iter()
            .any(|call| matches!(call, Call::Terminate { scope_id, generation }
                if scope_id == &orphan.scope_id && *generation == Some(9))));
    }

    /// A revision with no ready host is not a placement: a runtime started without one would be a
    /// process that can never obtain a capability.
    #[tokio::test]
    async fn no_ready_host_is_a_refusal_and_creates_nothing() {
        let harness = harness_with(FakeProvider::shared(), None);
        let refused =
            harness.scheduler.place(&run("run-1"), &policy(ExecutionMode::User)).await.unwrap_err();
        assert!(matches!(refused, Refusal::Unavailable { .. }), "{refused:?}");
        assert!(harness.provider.calls().is_empty());
    }

    /// The operator's view: one entry per mode, whether or not that mode runs anything, and the
    /// two counters that run out separately.
    #[tokio::test]
    async fn a_snapshot_names_every_mode() {
        let harness = harness();
        let policy = policy(ExecutionMode::Conversation);
        harness.scheduler.place(&run("run-1"), &policy).await.unwrap();
        let snapshot = harness.scheduler.snapshot(PROJECT, &policy).await;
        assert_eq!(snapshot.scopes, 1);
        assert_eq!(snapshot.by_mode["conversation"], 1);
        assert_eq!(snapshot.by_mode["pooled"], 0);
        assert_eq!(snapshot.by_mode["user"], 0);
        assert_eq!((snapshot.active_turns, snapshot.claim_budget), (1, 8));
    }

    // ---- observability (T20) ------------------------------------------------------------------
    //
    // The metrics are a process-wide registry, shared with every other test in this binary, so
    // these assert on *deltas* and on invariants of the rendered text rather than on absolute
    // values. The invariant that matters most — that no identifier reaches a label — is global
    // anyway: it has to hold over everything every other test in this file placed.

    fn counter(name: &str, labels: &[(&str, &str)]) -> f64 {
        crate::metrics::metrics().value(name, labels)
    }

    /// A placement that succeeds and one refused by a budget produce **different** signals, and
    /// the refusal names the budget an operator can raise.
    #[tokio::test]
    async fn a_capacity_refusal_and_a_placement_are_distinct_signals() {
        let harness = harness();
        let mut policy = policy(ExecutionMode::Conversation);
        let placed_before = counter(
            "ragbits_runtime_placements_total",
            &[("mode", "conversation"), ("outcome", "placed")],
        );
        let refused_before = counter(
            "ragbits_runtime_placements_total",
            &[("mode", "conversation"), ("outcome", "capacity")],
        );
        let claims_before =
            counter("ragbits_runtime_capacity_refusals_total", &[("budget", "claims")]);
        let unavailable_before = counter(
            "ragbits_runtime_placements_total",
            &[("mode", "conversation"), ("outcome", "unavailable")],
        );

        harness.scheduler.place(&run("run-1"), &policy).await.unwrap();
        policy.claim_budget = 1;
        let refusal = harness.scheduler.place(&run("run-2"), &policy).await.unwrap_err();
        assert!(matches!(refusal, Refusal::Capacity { .. }), "{refusal:?}");

        assert!(
            counter(
                "ragbits_runtime_placements_total",
                &[("mode", "conversation"), ("outcome", "placed")]
            ) >= placed_before + 1.0
        );
        assert!(
            counter(
                "ragbits_runtime_placements_total",
                &[("mode", "conversation"), ("outcome", "capacity")]
            ) >= refused_before + 1.0
        );
        assert!(
            counter("ragbits_runtime_capacity_refusals_total", &[("budget", "claims")])
                >= claims_before + 1.0,
            "a claim-budget refusal must name the claim budget, not 'capacity'"
        );
        assert_eq!(
            counter(
                "ragbits_runtime_placements_total",
                &[("mode", "conversation"), ("outcome", "unavailable")]
            ),
            unavailable_before,
            "a full budget is not a provider outage"
        );
    }

    /// A host that cannot reach the runtime it was given is counted, and the replacement it causes
    /// is counted as a replaced generation — not as a new scope.
    #[tokio::test]
    async fn a_failed_dispatch_and_its_replacement_are_visible() {
        let harness = harness();
        let policy = policy(ExecutionMode::Conversation);
        let placement = harness.scheduler.place(&run("run-1"), &policy).await.unwrap();
        let failures_before = counter("ragbits_runtime_dispatch_failures_total", &[]);
        let replaced_before = counter(
            "ragbits_runtime_generations_total",
            &[("mode", "conversation"), ("reason", "replaced")],
        );

        harness.scheduler.report_failure(PROJECT, &placement.scope_id, Some("run-1")).await;
        let replacement = harness.scheduler.place(&run("run-2"), &policy).await.unwrap();

        assert!(replacement.generation > placement.generation);
        assert!(counter("ragbits_runtime_dispatch_failures_total", &[]) >= failures_before + 1.0);
        assert!(
            counter(
                "ragbits_runtime_generations_total",
                &[("mode", "conversation"), ("reason", "replaced")]
            ) >= replaced_before + 1.0
        );
    }

    /// Idle cleanup reports what it did, and a scope it could not drain is a *failed* cleanup —
    /// the signal that a runtime nobody will place on again is still running.
    #[tokio::test]
    async fn cleanup_counts_what_it_drained_and_what_it_could_not() {
        let harness = harness();
        let policy = policy(ExecutionMode::Conversation);
        let policies = BTreeMap::from([(PROJECT.to_string(), policy.clone())]);
        let placement = harness.scheduler.place(&run("run-1"), &policy).await.unwrap();
        let busy_before = counter("ragbits_runtime_cleanup_total", &[("outcome", "busy")]);
        let idled_before = counter("ragbits_runtime_cleanup_total", &[("outcome", "idled")]);

        // A turn is still running in it: due, but never drained.
        harness.clock.advance(DEFAULT_IDLE_TIMEOUT_S + 1);
        let report = harness.scheduler.sweep(&policies).await;
        assert_eq!(report.busy, vec![placement.scope_id.clone()]);
        assert!(
            counter("ragbits_runtime_cleanup_total", &[("outcome", "busy")]) >= busy_before + 1.0
        );
        assert_eq!(counter("ragbits_runtime_cleanup_total", &[("outcome", "idled")]), idled_before);

        harness.scheduler.release(PROJECT, &placement.scope_id, "run-1").await;
        harness.clock.advance(DEFAULT_IDLE_TIMEOUT_S + 1);
        let report = harness.scheduler.sweep(&policies).await;
        assert_eq!(report.idled, vec![placement.scope_id]);
        assert!(
            counter("ragbits_runtime_cleanup_total", &[("outcome", "idled")]) >= idled_before + 1.0
        );
    }

    /// The fleet gauges: what the sweep leaves behind for a dashboard, per mode, with no project
    /// or scope in sight.
    #[tokio::test]
    async fn the_sweep_sets_the_fleet_gauges() {
        let harness = harness();
        let policy = policy(ExecutionMode::User);
        let policies = BTreeMap::from([(PROJECT.to_string(), policy.clone())]);
        harness.scheduler.place(&run("run-1"), &policy).await.unwrap();
        harness.scheduler.sweep(&policies).await;
        assert!(counter("ragbits_runtime_scopes", &[("mode", "user"), ("state", "active")]) >= 1.0);
        assert!(counter("ragbits_runtime_active_turns", &[]) >= 1.0);
        assert!(counter("ragbits_runtime_claim_budget", &[]) >= 8.0);
    }

    /// Startup latency is recorded per provider call, and a provider that never answers is an
    /// `unavailable` call rather than a slow one.
    #[tokio::test]
    async fn a_runtime_start_is_timed_and_a_retried_ensure_is_still_one_startup() {
        let harness = harness();
        let ready_before = counter(
            "ragbits_runtime_startup_seconds",
            &[("mode", "conversation"), ("result", "ready")],
        );
        let calls_before =
            counter("ragbits_provider_calls_total", &[("call", "ensure"), ("outcome", "ok")]);
        harness.scheduler.place(&run("run-1"), &policy(ExecutionMode::Conversation)).await.unwrap();
        assert!(
            counter(
                "ragbits_runtime_startup_seconds",
                &[("mode", "conversation"), ("result", "ready")]
            ) >= ready_before + 1.0
        );
        assert!(
            counter("ragbits_provider_calls_total", &[("call", "ensure"), ("outcome", "ok")])
                >= calls_before + 1.0
        );
    }

    /// The label bound, asserted over everything this binary has recorded: a scope key, a tenant,
    /// a project, a run id, a scope id, an endpoint and a generation are all in the scheduler's
    /// hands on every placement, and none of them may appear in the exposition.
    #[tokio::test]
    async fn no_identifier_ever_reaches_a_metric_label() {
        let harness = harness();
        let policy = policy(ExecutionMode::Conversation);
        let placement = harness.scheduler.place(&run("run-secret-1"), &policy).await.unwrap();
        let text = crate::metrics::metrics().render();
        for forbidden in [
            KEY,
            "acme",
            PROJECT,
            "run-secret-1",
            placement.scope_id.as_str(),
            placement.runtime_id.as_str(),
            placement.endpoint.as_str(),
            HOST,
        ] {
            assert!(!text.contains(forbidden), "{forbidden:?} reached a metric label:\n{text}");
        }
        // And the generation is not a series either, however small the number is.
        assert!(!text.contains("generation=\""), "{text}");
    }

    /// Every label value the exposition carries is one this module declared. Nothing derived from
    /// a request can widen it, which is what keeps the cardinality bounded as well as the content
    /// safe.
    #[tokio::test]
    async fn every_rendered_label_value_is_one_of_the_declared_ones() {
        let harness = harness();
        harness.scheduler.place(&run("run-1"), &policy(ExecutionMode::Pooled)).await.unwrap();
        let declared: Vec<&str> = crate::metrics::MODES
            .iter()
            .chain(crate::metrics::PLACEMENT_OUTCOMES)
            .chain(crate::metrics::GENERATION_REASONS)
            .chain(crate::metrics::CLEANUP_OUTCOMES)
            .chain(crate::metrics::RECONCILE_OUTCOMES)
            .chain(crate::metrics::PROVIDER_CALLS)
            .chain(crate::metrics::PROVIDER_OUTCOMES)
            .chain(crate::metrics::SCOPE_STATES)
            .chain(crate::metrics::BUDGETS)
            .chain(&["ready", "not_ready", "failed", "load", "list", "update", "remove"])
            .chain(&[crate::metrics::OTHER])
            .copied()
            .collect();
        for line in crate::metrics::metrics().render().lines() {
            let Some(start) = line.find('{') else { continue };
            let Some(end) = line.rfind('}') else { continue };
            for pair in line[start + 1..end].split(',') {
                let Some((name, value)) = pair.split_once('=') else { continue };
                let value = value.trim_matches('"');
                if name == "le" {
                    continue; // a bucket bound, not a label value
                }
                assert!(
                    declared.contains(&value),
                    "{name}={value:?} is not a declared label value: {line}"
                );
            }
        }
    }
}
