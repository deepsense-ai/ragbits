//! Runtime lifecycle metrics and the launcher's health model (T20).
//!
//! The launcher has no metrics dependency and does not gain one here: a counter is a number in a
//! map, and what a deployment needs from this process is the numbers plus a rendering every
//! collector already reads. Scraping, retention and alerting stay the deployment's.
//!
//! **Every label value comes from a closed set declared with its family.** A placement names a
//! project, a revision, a tenant, a scope id and a scope key; none of them is a label here. The
//! scope key is the host's salted digest precisely so the identifiers behind it do not leave the
//! host ([ADR 0127](../../../docs/adr/0127-the-host-owns-persistence-and-a-conversation-session-scopes-the-runtime.md)
//! §7), and a metric label is a value that leaves — into a scrape, a time series database and
//! every dashboard built on it. Project names are left off for the same reason in the other
//! direction: a deployment's project list is unbounded, and per-project detail already exists as
//! a fact at `GET /ragbits/runtime/scopes`, where it is authenticated.
//!
//! The **generation** is not a label either. It is bounded per scope but grows without limit
//! across a deployment's life, so "a generation was replaced" is counted
//! (`ragbits_runtime_generations_total{reason="replaced"}`) rather than given a series of its own.
//!
//! The health model next door keeps *the provider failing*, *the ownership store failing* and
//! *a budget being full* apart. They have different owners and different runbooks, and an
//! operator paged for one flat "unhealthy" cannot tell which of the three they are holding.

use std::collections::BTreeMap;
use std::sync::{Mutex, OnceLock};
use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::{json, Value};

/// Where a label value outside its declared set lands: one bucket, no identity. Its appearing at
/// all means a call site is wrong, which is a thing an operator can alert on.
pub const OTHER: &str = "other";

/// Seconds. One set of bounds for everything timed here — a placement that coalesces onto a
/// running runtime and a cold start that pulls an image are both in it.
const SECONDS_BUCKETS: &[f64] =
    &[0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0];

/// The execution modes, which are the one axis every runtime series carries.
pub const MODES: &[&str] = &["pooled", "conversation", "user"];

/// How a placement ended: placed, or one of the contract's six refusals ([`crate::scheduler::Refusal`]).
pub const PLACEMENT_OUTCOMES: &[&str] = &[
    "placed",
    "unsupported_mode",
    "revision_retired",
    "capacity",
    "not_ready",
    "unavailable",
    "invalid",
];

/// Why a generation was claimed. `new` is a scope nobody had, `replaced` is a runtime that failed
/// or whose host moved, `adopted` is another scheduler's newer number caught up to.
pub const GENERATION_REASONS: &[&str] = &["new", "replaced", "adopted"];

/// What a sweep did with a scope. `failed` is the acceptance criterion's failed cleanup: a drain
/// the provider refused, an ownership row that could not be written.
pub const CLEANUP_OUTCOMES: &[&str] = &["idled", "retired", "busy", "failed"];

/// What a reconcile found, in the contract's own vocabulary.
pub const RECONCILE_OUTCOMES: &[&str] = &["adopted", "caught_up", "fenced", "vanished", "failed"];

/// The provider calls the scheduler makes, and how each one came back. A provider that answers
/// `unsupported` runs no scoped runtimes and is not failing; that distinction is why these are
/// separate values rather than ok/error.
pub const PROVIDER_CALLS: &[&str] =
    &["ensure", "inspect", "list", "drain", "terminate", "capabilities"];
pub const PROVIDER_OUTCOMES: &[&str] =
    &["ok", "stale_generation", "capacity", "unsupported", "not_found", "invalid", "unavailable"];

/// A scope's lifecycle state as the gauges report it.
pub const SCOPE_STATES: &[&str] = &["active", "idle"];

/// Which budget refused a placement. Each one is raised by a different number in the
/// configuration, which is the whole reason they are not one "capacity".
pub const BUDGETS: &[&str] = &["claims", "runtimes", "active_turns", "provider"];

/// The components the readiness answer distinguishes.
pub const COMPONENTS: &[&str] = &["store", "provider", "capacity"];

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Kind {
    Counter,
    Gauge,
    Histogram,
}

impl Kind {
    fn as_str(self) -> &'static str {
        match self {
            Kind::Counter => "counter",
            Kind::Gauge => "gauge",
            Kind::Histogram => "histogram",
        }
    }
}

/// One declared family: its name, what it means, and — per label — every value it may take.
struct Family {
    name: &'static str,
    help: &'static str,
    kind: Kind,
    labels: &'static [(&'static str, &'static [&'static str])],
    buckets: &'static [f64],
}

/// What is declared. A family not in this table cannot be recorded to, which is what makes the
/// label bound a property of the module rather than of every call site.
const FAMILIES: &[Family] = &[
    Family {
        name: "ragbits_runtime_placements_total",
        help: "runtime placements by answer",
        kind: Kind::Counter,
        labels: &[("mode", MODES), ("outcome", PLACEMENT_OUTCOMES)],
        buckets: &[],
    },
    Family {
        name: "ragbits_runtime_startup_seconds",
        help: "time the provider took to settle a scope at the generation a placement claimed",
        kind: Kind::Histogram,
        labels: &[("mode", MODES), ("result", &["ready", "not_ready", "failed"])],
        buckets: SECONDS_BUCKETS,
    },
    Family {
        name: "ragbits_runtime_placement_seconds",
        help: "time a placement took end to end, as the host experienced it",
        kind: Kind::Histogram,
        labels: &[("mode", MODES), ("outcome", PLACEMENT_OUTCOMES)],
        buckets: SECONDS_BUCKETS,
    },
    Family {
        name: "ragbits_runtime_generations_total",
        help: "generations claimed, by why the number moved; the generation itself is never a label",
        kind: Kind::Counter,
        labels: &[("mode", MODES), ("reason", GENERATION_REASONS)],
        buckets: &[],
    },
    Family {
        name: "ragbits_runtime_scopes",
        help: "scopes this launcher owns, by mode and whether a turn is running in them",
        kind: Kind::Gauge,
        labels: &[("mode", MODES), ("state", SCOPE_STATES)],
        buckets: &[],
    },
    Family {
        name: "ragbits_runtime_active_turns",
        help: "turns admitted across every scope of every project this launcher schedules",
        kind: Kind::Gauge,
        labels: &[],
        buckets: &[],
    },
    Family {
        name: "ragbits_runtime_claim_budget",
        help: "the deployment's record-store claim budget, summed over scheduled projects",
        kind: Kind::Gauge,
        labels: &[],
        buckets: &[],
    },
    Family {
        name: "ragbits_runtime_capacity_refusals_total",
        help: "placements refused by a budget, by which budget was full",
        kind: Kind::Counter,
        labels: &[("budget", BUDGETS)],
        buckets: &[],
    },
    Family {
        name: "ragbits_runtime_cleanup_total",
        help: "what idle cleanup did with each scope it looked at; failed is a drain that did not happen",
        kind: Kind::Counter,
        labels: &[("outcome", CLEANUP_OUTCOMES)],
        buckets: &[],
    },
    Family {
        name: "ragbits_runtime_reconcile_total",
        help: "what reconciliation found when comparing the provider with this launcher's record",
        kind: Kind::Counter,
        labels: &[("outcome", RECONCILE_OUTCOMES)],
        buckets: &[],
    },
    Family {
        name: "ragbits_runtime_dispatch_failures_total",
        help: "runtimes a host was given and could not use",
        kind: Kind::Counter,
        labels: &[],
        buckets: &[],
    },
    Family {
        name: "ragbits_provider_calls_total",
        help: "execution-provider calls by call and answer",
        kind: Kind::Counter,
        labels: &[("call", PROVIDER_CALLS), ("outcome", PROVIDER_OUTCOMES)],
        buckets: &[],
    },
    Family {
        name: "ragbits_provider_call_seconds",
        help: "time one execution-provider call took",
        kind: Kind::Histogram,
        labels: &[("call", PROVIDER_CALLS)],
        buckets: SECONDS_BUCKETS,
    },
    Family {
        name: "ragbits_scheduler_store_failures_total",
        help: "reads or writes of the launcher's own runtime-ownership store that failed",
        kind: Kind::Counter,
        labels: &[("operation", &["load", "list", "update", "remove"])],
        buckets: &[],
    },
];

enum Series {
    Value(f64),
    Histogram { counts: Vec<u64>, sum: f64, count: u64 },
}

struct FamilyState {
    family: &'static Family,
    series: BTreeMap<Vec<&'static str>, Series>,
}

/// Every declared family of this process.
pub struct Metrics {
    inner: Mutex<BTreeMap<&'static str, FamilyState>>,
}

static METRICS: OnceLock<Metrics> = OnceLock::new();

/// The launcher's metrics. One per process, built on first use.
pub fn metrics() -> &'static Metrics {
    METRICS.get_or_init(Metrics::new)
}

impl Default for Metrics {
    fn default() -> Self {
        Self::new()
    }
}

impl Metrics {
    pub fn new() -> Self {
        let mut families = BTreeMap::new();
        for family in FAMILIES {
            families.insert(family.name, FamilyState { family, series: BTreeMap::new() });
        }
        Self { inner: Mutex::new(families) }
    }

    /// Add to a counter. A name or a label this module has not declared is logged and dropped: a
    /// metric must never be the reason a placement fails.
    pub fn inc(&self, name: &'static str, labels: &[(&str, &str)]) {
        self.add(name, labels, 1.0);
    }

    pub fn add(&self, name: &'static str, labels: &[(&str, &str)], amount: f64) {
        self.with(name, labels, |series, _| match series {
            Series::Value(value) => *value += amount,
            Series::Histogram { .. } => {}
        });
    }

    /// Set a gauge — a level, not an increment.
    pub fn set(&self, name: &'static str, labels: &[(&str, &str)], value: f64) {
        self.with(name, labels, |series, _| match series {
            Series::Value(current) => *current = value,
            Series::Histogram { .. } => {}
        });
    }

    /// Record one observation in a histogram.
    pub fn observe(&self, name: &'static str, labels: &[(&str, &str)], value: f64) {
        self.with(name, labels, |series, bounds| {
            if let Series::Histogram { counts, sum, count } = series {
                let bounds_len = counts.len() - 1;
                let mut index = bounds_len;
                for (position, bound) in bounds.iter().take(bounds_len).enumerate() {
                    if value <= *bound {
                        index = position;
                        break;
                    }
                }
                counts[index] += 1;
                *sum += value;
                *count += 1;
            }
        });
    }

    /// Read one series back — what the tests assert on. Nothing in the serving path reads a
    /// series yet; the scrape renders them all.
    #[cfg_attr(not(test), allow(dead_code))]
    pub fn value(&self, name: &str, labels: &[(&str, &str)]) -> f64 {
        let inner = self.inner.lock().expect("metrics mutex");
        let Some(state) = inner.get(name) else { return 0.0 };
        let Some(key) = resolve(state.family, labels) else { return 0.0 };
        match state.series.get(&key) {
            Some(Series::Value(value)) => *value,
            Some(Series::Histogram { count, .. }) => *count as f64,
            None => 0.0,
        }
    }

    fn with(
        &self,
        name: &'static str,
        labels: &[(&str, &str)],
        change: impl FnOnce(&mut Series, &'static [f64]),
    ) {
        let mut inner = self.inner.lock().expect("metrics mutex");
        let Some(state) = inner.get_mut(name) else {
            tracing::warn!(metric = name, "no such metric family; the observation is dropped");
            return;
        };
        let Some(key) = resolve(state.family, labels) else {
            tracing::warn!(
                metric = name,
                "metric was given the wrong labels; the observation is dropped"
            );
            return;
        };
        let kind = state.family.kind;
        let bounds = state.family.buckets;
        let buckets = bounds.len();
        let series = state.series.entry(key).or_insert_with(|| match kind {
            Kind::Histogram => {
                Series::Histogram { counts: vec![0; buckets + 1], sum: 0.0, count: 0 }
            }
            _ => Series::Value(0.0),
        });
        change(series, bounds);
    }

    /// The text exposition format.
    pub fn render(&self) -> String {
        let inner = self.inner.lock().expect("metrics mutex");
        let mut out = String::new();
        for state in inner.values() {
            out.push_str(&format!("# HELP {} {}\n", state.family.name, state.family.help));
            out.push_str(&format!("# TYPE {} {}\n", state.family.name, state.family.kind.as_str()));
            for (key, series) in &state.series {
                let base = render_labels(state.family, key, None);
                match series {
                    Series::Value(value) => {
                        out.push_str(&format!("{}{} {}\n", state.family.name, base, value));
                    }
                    Series::Histogram { counts, sum, count } => {
                        let mut running = 0u64;
                        for (position, bound) in
                            state.family.buckets.iter().enumerate().take(counts.len() - 1)
                        {
                            running += counts[position];
                            let labels =
                                render_labels(state.family, key, Some(("le", &bound.to_string())));
                            out.push_str(&format!(
                                "{}_bucket{} {}\n",
                                state.family.name, labels, running
                            ));
                        }
                        running += counts[counts.len() - 1];
                        let labels = render_labels(state.family, key, Some(("le", "+Inf")));
                        out.push_str(&format!(
                            "{}_bucket{} {}\n",
                            state.family.name, labels, running
                        ));
                        out.push_str(&format!("{}_sum{} {}\n", state.family.name, base, sum));
                        out.push_str(&format!("{}_count{} {}\n", state.family.name, base, count));
                    }
                }
            }
        }
        out
    }

    /// The same numbers as JSON — the baseline form the cutover comparison keeps (T29).
    pub fn snapshot(&self) -> Value {
        let inner = self.inner.lock().expect("metrics mutex");
        let mut families = serde_json::Map::new();
        for state in inner.values() {
            let mut samples = Vec::new();
            for (key, series) in &state.series {
                let labels: serde_json::Map<String, Value> = state
                    .family
                    .labels
                    .iter()
                    .zip(key.iter())
                    .map(|((name, _), value)| ((*name).to_string(), json!(value)))
                    .collect();
                match series {
                    Series::Value(value) => samples.push(json!({"labels": labels, "value": value})),
                    Series::Histogram { sum, count, .. } => {
                        samples.push(json!({"labels": labels, "count": count, "sum": sum}))
                    }
                }
            }
            families.insert(
                state.family.name.to_string(),
                json!({"type": state.family.kind.as_str(), "help": state.family.help, "samples": samples}),
            );
        }
        json!({ "metrics": families })
    }
}

/// One call's labels, resolved against the family's declared sets. `None` when the family takes
/// other labels than the ones given; a *value* outside its set is folded into [`OTHER`] rather
/// than opening the label up.
fn resolve(family: &'static Family, labels: &[(&str, &str)]) -> Option<Vec<&'static str>> {
    if labels.len() != family.labels.len() {
        return None;
    }
    let mut key = Vec::with_capacity(family.labels.len());
    for (name, allowed) in family.labels {
        let given = labels.iter().find(|(label, _)| label == name)?.1;
        match allowed.iter().find(|value| **value == given) {
            Some(value) => key.push(*value),
            None => key.push(OTHER),
        }
    }
    Some(key)
}

fn render_labels(
    family: &'static Family,
    key: &[&'static str],
    extra: Option<(&str, &str)>,
) -> String {
    let mut parts: Vec<String> = family
        .labels
        .iter()
        .zip(key.iter())
        .map(|((name, _), value)| format!("{name}=\"{value}\""))
        .collect();
    if let Some((name, value)) = extra {
        parts.push(format!("{name}=\"{value}\""));
    }
    if parts.is_empty() {
        String::new()
    } else {
        format!("{{{}}}", parts.join(","))
    }
}

// --- the routes ---------------------------------------------------------------------------------

/// Set to `1`/`true` to serve `/ragbits/metrics` without a console session — for a deployment whose
/// collector scrapes this process directly. The probes are open either way; the metrics are not,
/// by default, because a deployment's placement and refusal rates are operational detail even
/// when they name nobody.
pub const OPEN_METRICS_ENV: &str = "RAGBITS_METRICS_OPEN";

/// The Prometheus content type every collector expects.
pub const TEXT_FORMAT: &str = "text/plain; version=0.0.4; charset=utf-8";

pub fn metrics_are_open() -> bool {
    matches!(
        std::env::var(OPEN_METRICS_ENV).unwrap_or_default().trim().to_ascii_lowercase().as_str(),
        "1" | "true" | "yes" | "on"
    )
}

/// `/ragbits/metrics` and `/ragbits/metrics/snapshot`. Mounted behind the console's `projects:read`
/// permission, or openly when [`OPEN_METRICS_ENV`] says the deployment scrapes this port itself.
pub fn routes() -> axum::Router<crate::server::AppState> {
    axum::Router::new()
        .route("/ragbits/metrics", axum::routing::get(render_text))
        .route("/ragbits/metrics/snapshot", axum::routing::get(render_snapshot))
}

/// `/ragbits/readyz` and `/ragbits/livez`. Always open: a probe carries no credential, and the answer
/// is three component names and three statuses.
pub fn probes() -> axum::Router<crate::server::AppState> {
    axum::Router::new()
        .route("/ragbits/readyz", axum::routing::get(readyz))
        .route("/ragbits/livez", axum::routing::get(livez))
}

async fn render_text() -> axum::response::Response {
    use axum::response::IntoResponse;
    ([(axum::http::header::CONTENT_TYPE, TEXT_FORMAT)], metrics().render()).into_response()
}

async fn render_snapshot() -> axum::Json<Value> {
    axum::Json(metrics().snapshot())
}

async fn readyz() -> axum::response::Response {
    use axum::response::IntoResponse;
    let (ready, body) = health().readiness();
    let code = if ready {
        axum::http::StatusCode::OK
    } else {
        // Not ready sheds load without a restart; which of the three it is, is in the body.
        axum::http::StatusCode::SERVICE_UNAVAILABLE
    };
    (code, axum::Json(body)).into_response()
}

async fn livez() -> axum::Json<Value> {
    // A launcher whose provider is down or whose budgets are full is still alive: restarting it
    // would drop every proxied stream and fix neither.
    axum::Json(json!({"live": true}))
}

// --- health -------------------------------------------------------------------------------------

/// How long a failure keeps a component out of readiness with nothing further heard. Long enough
/// that a quiet launcher does not flap, short enough that a recovered one comes back without a
/// restart.
pub const FAILURE_TTL_S: u64 = 60;

#[derive(Clone, Debug)]
struct ComponentState {
    status: &'static str,
    reason: String,
    since: u64,
    failures: u64,
}

/// Whether to send this launcher work, and — when not — **which** of the three things is wrong.
///
/// Collapsing a provider outage, a broken ownership store and a full budget into one flag is the
/// failure this type exists to prevent. The first is the execution platform's, the second is this
/// process's own file, and the third is a number in the deployment's configuration; they are
/// three different pages for three different people.
pub struct Health {
    components: Mutex<BTreeMap<&'static str, ComponentState>>,
}

static HEALTH: OnceLock<Health> = OnceLock::new();

pub fn health() -> &'static Health {
    HEALTH.get_or_init(Health::new)
}

impl Default for Health {
    fn default() -> Self {
        Self::new()
    }
}

impl Health {
    pub fn new() -> Self {
        let now = now_s();
        let mut components = BTreeMap::new();
        for name in COMPONENTS {
            components.insert(
                *name,
                ComponentState { status: "ok", reason: "ok".to_string(), since: now, failures: 0 },
            );
        }
        Self { components: Mutex::new(components) }
    }

    pub fn provider_failed(&self, reason: impl Into<String>) {
        self.fail("provider", reason.into());
    }

    pub fn provider_ok(&self) {
        self.recover("provider");
    }

    pub fn store_failed(&self, reason: impl Into<String>) {
        self.fail("store", reason.into());
    }

    pub fn store_ok(&self) {
        self.recover("store");
    }

    /// A budget refused a placement. Not a failure of anything: the launcher is doing exactly what
    /// it was configured to do, so it stays live and reports not-ready, which sheds load.
    pub fn capacity_exhausted(&self, reason: impl Into<String>) {
        self.fail("capacity", reason.into());
    }

    pub fn capacity_ok(&self) {
        self.recover("capacity");
    }

    fn fail(&self, component: &'static str, reason: String) {
        let mut components = self.components.lock().expect("health mutex");
        if let Some(state) = components.get_mut(component) {
            if state.status == "ok" {
                state.since = now_s();
            }
            state.status = "failed";
            state.reason = reason;
            state.failures += 1;
        }
    }

    fn recover(&self, component: &'static str) {
        let mut components = self.components.lock().expect("health mutex");
        if let Some(state) = components.get_mut(component) {
            if state.status != "ok" {
                state.since = now_s();
            }
            state.status = "ok";
            state.reason = "ok".to_string();
        }
    }

    /// `(ready, body)`. The body names every component, so a dashboard sees the two that are
    /// well as well as the one that is not.
    pub fn readiness(&self) -> (bool, Value) {
        let now = now_s();
        let components = {
            let mut components = self.components.lock().expect("health mutex");
            for state in components.values_mut() {
                if state.status == "failed" && now.saturating_sub(state.since) > FAILURE_TTL_S {
                    // Old, and nothing has failed since: degraded, which stays on a dashboard
                    // without shedding load for ever.
                    state.status = "degraded";
                }
            }
            components.clone()
        };
        let status = COMPONENTS
            .iter()
            .find(|name| components.get(**name).map(|state| state.status) == Some("failed"))
            .map(|name| match *name {
                "store" => "store_unavailable",
                "provider" => "provider_unavailable",
                _ => "capacity_exhausted",
            })
            .unwrap_or("ok");
        let body = json!({
            "ready": status == "ok",
            "status": status,
            "components": components
                .iter()
                .map(|(name, state)| {
                    (
                        (*name).to_string(),
                        json!({
                            "status": state.status,
                            "reason": state.reason,
                            "since": state.since,
                            "failures": state.failures,
                        }),
                    )
                })
                .collect::<serde_json::Map<String, Value>>(),
        });
        (status == "ok", body)
    }
}

fn now_s() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or_default()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_label_outside_its_declared_set_becomes_other_rather_than_a_new_series() {
        let metrics = Metrics::new();
        metrics.inc(
            "ragbits_runtime_placements_total",
            &[("mode", "conversation-42a9f"), ("outcome", "placed")],
        );
        let text = metrics.render();
        assert!(text.contains("mode=\"other\""), "{text}");
        assert!(!text.contains("42a9f"), "a scope-shaped value reached a label: {text}");
    }

    #[test]
    fn an_undeclared_family_is_dropped_rather_than_recorded() {
        let metrics = Metrics::new();
        metrics.inc("ragbits_runtime_not_a_metric", &[]);
        assert!(!metrics.render().contains("not_a_metric"));
    }

    #[test]
    fn counters_gauges_and_histograms_render_in_the_text_format() {
        let metrics = Metrics::new();
        metrics.inc("ragbits_runtime_placements_total", &[("mode", "pooled"), ("outcome", "placed")]);
        metrics.set("ragbits_runtime_active_turns", &[], 3.0);
        metrics.observe(
            "ragbits_runtime_startup_seconds",
            &[("mode", "pooled"), ("result", "ready")],
            0.3,
        );
        let text = metrics.render();
        assert!(
            text.contains("ragbits_runtime_placements_total{mode=\"pooled\",outcome=\"placed\"} 1")
        );
        assert!(text.contains("ragbits_runtime_active_turns 3"));
        assert!(text.contains(
            "ragbits_runtime_startup_seconds_bucket{mode=\"pooled\",result=\"ready\",le=\"0.5\"} 1"
        ));
        assert!(text
            .contains("ragbits_runtime_startup_seconds_count{mode=\"pooled\",result=\"ready\"} 1"));
    }

    #[test]
    fn a_snapshot_carries_every_series_for_the_cutover_comparison() {
        let metrics = Metrics::new();
        metrics.inc("ragbits_runtime_cleanup_total", &[("outcome", "failed")]);
        let snapshot = metrics.snapshot();
        let samples = snapshot["metrics"]["ragbits_runtime_cleanup_total"]["samples"]
            .as_array()
            .expect("samples");
        assert_eq!(samples.len(), 1);
        assert_eq!(samples[0]["labels"]["outcome"], "failed");
        assert_eq!(samples[0]["value"], 1.0);
    }

    #[test]
    fn the_three_failures_are_told_apart_and_capacity_is_not_a_store_outage() {
        let health = Health::new();
        assert!(health.readiness().0);

        health.capacity_exhausted("claim budget full");
        let (ready, body) = health.readiness();
        assert!(!ready);
        assert_eq!(body["status"], "capacity_exhausted");
        assert_eq!(body["components"]["store"]["status"], "ok");
        assert_eq!(body["components"]["provider"]["status"], "ok");

        health.provider_failed("no answer");
        assert_eq!(health.readiness().1["status"], "provider_unavailable");

        health.store_failed("ownership table");
        // The store is the one that makes every other answer wrong, so it is named first.
        assert_eq!(health.readiness().1["status"], "store_unavailable");

        health.store_ok();
        health.provider_ok();
        assert_eq!(health.readiness().1["status"], "capacity_exhausted");
        health.capacity_ok();
        assert!(health.readiness().0);
    }

    #[test]
    fn a_failure_names_what_failed_without_quoting_a_scope() {
        let health = Health::new();
        health.provider_failed("ensure_runtime timed out");
        let (_, body) = health.readiness();
        assert_eq!(body["components"]["provider"]["reason"], "ensure_runtime timed out");
        assert_eq!(body["components"]["provider"]["failures"], 1);
    }
}
