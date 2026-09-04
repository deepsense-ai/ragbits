//! Project analytics read from the aggregate (ADR 0031, ADR 0022).
//!
//! Before the aggregate, the console's analytics and pulse were relayed to one healthy instance of
//! each project, which scanned its own embedded database — N unindexed scans over the network every
//! time the cards refreshed, each one describing only the instance that happened to answer. With an
//! aggregate on, the launcher already holds every instance's record of every project, so the same
//! questions are answered here, in process, from one read of that record, and a project that is
//! stopped still has analytics.
//!
//! **This is a port, not a second opinion.** `rb2.analytics` (`scan.py`, `turns.py`,
//! `conversations.py`, `facts.py`, `pulse.py`) keeps the pricing, token-composition, message and
//! latency rules as the reference this module must agree with; the payload shapes are the same so
//! the console cannot tell which side answered. When a rule changes there, it changes here.
//!
//! Reads go through [`AggregateStore::read_range`] — the generic range read, engine-agnostic — in
//! bounded pages, merge-scanned in key order exactly as the Python scan merges redb ranges. The
//! deadline and row limit survive the port for the same reason they exist there: an aggregation job
//! must have a deterministic teardown path, and a truncated table that says so is useful.

use std::collections::{BTreeMap, BTreeSet, HashMap, VecDeque};
use std::time::{Duration, Instant};

use anyhow::{anyhow, Result};
use chrono::{DateTime, Duration as ChronoDuration, TimeZone, Utc};
use serde_json::{json, Map, Value};

use crate::aggregate::{AggregateStore, ReadRefused, RowRead};

/// Rows fetched per page from the store.
const PAGE_SIZE: usize = 1024;

/// Fact rows returned when the caller names no limit — `ragbits_analytics.router.DEFAULT_LIMIT`.
pub const DEFAULT_LIMIT: usize = 10_000;
/// The most any one request may ask for — `ragbits_analytics.router.MAX_LIMIT`.
pub const MAX_LIMIT: usize = 100_000;
/// Wall-clock bound on one scan — `ragbits_analytics.router.DEADLINE_SECONDS`.
pub const DEADLINE: Duration = Duration::from_secs(10);

pub(crate) const USER_MESSAGE_EVENT: &str = "ragbits.user_message";
const SUBAGENTS_ACTIVITY: &str = "SUBAGENTS";
const LABEL_COLUMN_PREFIX: &str = "ann_";

// ---------------------------------------------------------------------------------------------
// Pricing — `rb2.history.pricing`, the same seed under the same versioning rule.
// ---------------------------------------------------------------------------------------------

/// One price version for one (provider, model): USD per million tokens. `None` cache rates bill
/// at the plain input rate.
struct ModelPrice {
    provider: &'static str,
    model: &'static str,
    effective_from: DateTime<Utc>,
    input: f64,
    output: f64,
    cached_input: Option<f64>,
    cache_write: Option<f64>,
}

fn seed_prices() -> Vec<ModelPrice> {
    let since = Utc.with_ymd_and_hms(2026, 1, 1, 0, 0, 0).unwrap();
    let price = |provider, model, input, output, cached_input, cache_write| ModelPrice {
        provider,
        model,
        effective_from: since,
        input,
        output,
        cached_input,
        cache_write,
    };
    vec![
        price("openai", "gpt-4o-mini", 0.15, 0.60, Some(0.075), None),
        price("openai", "gpt-4o-mini-2024-07-18", 0.15, 0.60, Some(0.075), None),
        price("anthropic", "claude-haiku-4-5", 1.00, 5.00, Some(0.10), Some(1.25)),
        price("anthropic", "claude-haiku-4-5-20251001", 1.00, 5.00, Some(0.10), Some(1.25)),
    ]
}

/// The newest price whose `effective_from` is not newer than `at`; `None` means cost unknown,
/// visibly, never zero.
fn resolve_price<'a>(
    prices: &'a [ModelPrice],
    provider: Option<&str>,
    model: Option<&str>,
    at: DateTime<Utc>,
) -> Option<&'a ModelPrice> {
    let (provider, model) = (provider?, model?);
    prices
        .iter()
        .filter(|p| p.provider == provider && p.model == model && p.effective_from <= at)
        .max_by_key(|p| p.effective_from)
}

fn call_cost_usd(prices: &[ModelPrice], call: &Value) -> Option<f64> {
    let at = datetime(call, "created_at")?;
    let price = resolve_price(prices, string(call, "provider"), string(call, "model"), at)?;
    let input = int(call, "input_tokens") as f64;
    let output = int(call, "output_tokens") as f64;
    let cached = int(call, "cached_tokens") as f64;
    let cache_write = int(call, "cache_write_tokens") as f64;
    Some(
        (input * price.input
            + output * price.output
            + cached * price.cached_input.unwrap_or(price.input)
            + cache_write * price.cache_write.unwrap_or(price.input))
            / 1e6,
    )
}

// ---------------------------------------------------------------------------------------------
// Row helpers — the wire JSON a drain ships: ISO-8601 strings under `*_at`.
// ---------------------------------------------------------------------------------------------

fn string<'a>(row: &'a Value, field: &str) -> Option<&'a str> {
    row.get(field).and_then(Value::as_str)
}

fn int(row: &Value, field: &str) -> i64 {
    row.get(field).and_then(Value::as_i64).unwrap_or(0)
}

fn opt_int(row: &Value, field: &str) -> Option<i64> {
    row.get(field).and_then(Value::as_i64)
}

/// An aware ISO-8601 timestamp; a naive one is read as UTC, as `ragbits_analytics.pulse` does.
fn datetime(row: &Value, field: &str) -> Option<DateTime<Utc>> {
    let text = string(row, field)?;
    if let Ok(aware) = DateTime::parse_from_rfc3339(text) {
        return Some(aware.with_timezone(&Utc));
    }
    text.parse::<chrono::NaiveDateTime>().ok().map(|naive| Utc.from_utc_datetime(&naive))
}

/// Python's `isoformat()` for an aware UTC datetime: microseconds when non-zero, `+00:00`.
fn iso(at: DateTime<Utc>) -> String {
    if at.timestamp_subsec_micros() == 0 {
        at.format("%Y-%m-%dT%H:%M:%S+00:00").to_string()
    } else {
        at.format("%Y-%m-%dT%H:%M:%S%.6f+00:00").to_string()
    }
}

fn iso_opt(at: Option<DateTime<Utc>>) -> Value {
    at.map(|at| Value::String(iso(at))).unwrap_or(Value::Null)
}

fn key_str(row: &RowRead, index: usize) -> &str {
    row.key.get(index).and_then(Value::as_str).unwrap_or("")
}

fn key_int(row: &RowRead, index: usize) -> i64 {
    row.key.get(index).and_then(Value::as_i64).unwrap_or(0)
}

/// `COALESCE(total_tokens, input_tokens + output_tokens)` — `rb2.history.aggregate.total_tokens`.
fn total_tokens(row: &Value) -> i64 {
    opt_int(row, "total_tokens")
        .unwrap_or_else(|| int(row, "input_tokens") + int(row, "output_tokens"))
}

fn one(values: &BTreeSet<String>) -> Option<String> {
    (values.len() == 1).then(|| values.iter().next().cloned().unwrap())
}

// ---------------------------------------------------------------------------------------------
// Paged, merge-scanned reads.
// ---------------------------------------------------------------------------------------------

struct Control {
    started: Instant,
    deadline: Duration,
    reason: Option<&'static str>,
}

impl Control {
    fn stopped(&mut self) -> bool {
        if self.reason.is_none() && self.started.elapsed() >= self.deadline {
            self.reason = Some("deadline");
        }
        self.reason.is_some()
    }
}

/// One table of one project, read page by page in key order.
struct Pager<'a> {
    store: &'a dyn AggregateStore,
    project: &'a str,
    table: &'static str,
    after: Option<Vec<Value>>,
    buffer: VecDeque<RowRead>,
    exhausted: bool,
}

impl<'a> Pager<'a> {
    fn new(store: &'a dyn AggregateStore, project: &'a str, table: &'static str) -> Self {
        Self { store, project, table, after: None, buffer: VecDeque::new(), exhausted: false }
    }

    fn next(&mut self, control: &mut Control) -> Result<Option<RowRead>> {
        if self.buffer.is_empty() && !self.exhausted {
            if control.stopped() {
                return Ok(None);
            }
            let page = self.store.read_range(
                self.project,
                "core",
                self.table,
                &[],
                self.after.as_deref(),
                PAGE_SIZE,
            )?;
            self.after = page.next.clone();
            self.exhausted = page.next.is_none();
            self.buffer.extend(page.rows);
        }
        Ok(self.buffer.pop_front())
    }
}

type ConversationKey = (String, String);

/// Rows of one table grouped by conversation, in key order.
struct Groups<'a> {
    pager: Pager<'a>,
    pending: Option<RowRead>,
    current: Option<(ConversationKey, Vec<RowRead>)>,
}

impl<'a> Groups<'a> {
    fn new(pager: Pager<'a>) -> Self {
        Self { pager, pending: None, current: None }
    }

    fn next_group(
        &mut self,
        control: &mut Control,
    ) -> Result<Option<(ConversationKey, Vec<RowRead>)>> {
        let first = match self.pending.take() {
            Some(row) => row,
            None => match self.pager.next(control)? {
                Some(row) => row,
                None => return Ok(None),
            },
        };
        let key = (key_str(&first, 0).to_string(), key_str(&first, 1).to_string());
        let mut rows = vec![first];
        while let Some(row) = self.pager.next(control)? {
            if key_str(&row, 0) == key.0 && key_str(&row, 1) == key.1 {
                rows.push(row);
            } else {
                self.pending = Some(row);
                break;
            }
        }
        Ok(Some((key, rows)))
    }

    /// The rows of `conversation`, skipping groups before it; groups are never revisited.
    fn advance(
        &mut self,
        conversation: &ConversationKey,
        control: &mut Control,
    ) -> Result<Vec<RowRead>> {
        loop {
            if self.current.is_none() {
                self.current = self.next_group(control)?;
            }
            match &self.current {
                None => return Ok(Vec::new()),
                Some((key, _)) if key < conversation => self.current = None,
                Some((key, _)) if key == conversation => {
                    return Ok(self.current.take().map(|(_, rows)| rows).unwrap_or_default());
                }
                Some(_) => return Ok(Vec::new()),
            }
        }
    }
}

// ---------------------------------------------------------------------------------------------
// The fact model — one row per turn, per conversation, per annotation label, per sub-agent.
// ---------------------------------------------------------------------------------------------

struct TurnFact {
    turn_index: i64,
    /// Who drove this turn — the conversation's owner in the ordinary case, and the *other*
    /// participant on a shared conversation. This, not the conversation's `user_id`, is the grain
    /// per-user spend attributes to: folding by the owner would bill them for a guest's tokens.
    /// `None` for a turn no person drove (a runner), a row predating the column, or — on the
    /// single-value-or-nothing rule the other scalars use — a turn whose rows disagree.
    actor_user_id: Option<String>,
    provider: Option<String>,
    model: Option<String>,
    status: Option<String>,
    created_at: DateTime<Utc>,
    duration_ms: Option<i64>,
    source_rows: usize,
    failed: i64,
    user_messages: i64,
    assistant_messages: i64,
    tool_calls: i64,
    input_tokens: i64,
    output_tokens: i64,
    cached_tokens: i64,
    total_tokens: i64,
    billed_calls: i64,
    billed_input_tokens: i64,
    billed_output_tokens: i64,
    billed_cached_tokens: i64,
    billed_cache_write_tokens: i64,
    priced_calls: i64,
    unpriced_calls: i64,
    cost_usd: Option<f64>,
    latency_ms_total: i64,
    latency_samples: i64,
}

impl TurnFact {
    fn row(&self, tenant: &str, conversation_id: &str, agent: &str) -> Value {
        json!({
            "tenant_id": tenant,
            "conversation_id": conversation_id,
            "turn_index": self.turn_index,
            "agent": agent,
            "actor_user_id": self.actor_user_id,
            "provider": self.provider,
            "model": self.model,
            "status": self.status,
            "created_at": iso(self.created_at),
            "duration_ms": self.duration_ms,
            "source_rows": self.source_rows,
            "failed": self.failed,
            "user_messages": self.user_messages,
            "assistant_messages": self.assistant_messages,
            "messages": self.user_messages + self.assistant_messages,
            "tool_calls": self.tool_calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_tokens": self.cached_tokens,
            "total_tokens": self.total_tokens,
            "billed_calls": self.billed_calls,
            "billed_input_tokens": self.billed_input_tokens,
            "billed_output_tokens": self.billed_output_tokens,
            "billed_cached_tokens": self.billed_cached_tokens,
            "billed_cache_write_tokens": self.billed_cache_write_tokens,
            "priced_calls": self.priced_calls,
            "unpriced_calls": self.unpriced_calls,
            "cost_usd": self.cost_usd,
            "latency_ms_total": self.latency_ms_total,
            "latency_samples": self.latency_samples,
        })
    }
}

struct Subagent {
    turn_index: i64,
    label: String,
    at: DateTime<Utc>,
}

/// `ragbits_analytics.turns.turn_facts`: join the three core grains once per conversation.
fn turn_facts(
    prices: &[ModelPrice],
    turn_rows: &[RowRead],
    call_rows: &[RowRead],
    event_rows: &[RowRead],
) -> (Vec<TurnFact>, Vec<Subagent>) {
    let mut turns: BTreeMap<i64, Vec<&Value>> = BTreeMap::new();
    let mut calls: BTreeMap<i64, Vec<&Value>> = BTreeMap::new();
    let mut events: BTreeMap<i64, Vec<&Value>> = BTreeMap::new();
    for row in turn_rows {
        turns.entry(key_int(row, 2)).or_default().push(&row.value);
    }
    for row in call_rows {
        calls.entry(key_int(row, 2)).or_default().push(&row.value);
    }
    for row in event_rows {
        if let Some(index) = opt_int(&row.value, "turn_index") {
            events.entry(index).or_default().push(&row.value);
        }
    }
    let indexes: BTreeSet<i64> =
        turns.keys().chain(calls.keys()).chain(events.keys()).copied().collect();
    let empty = Vec::new();

    let mut facts = Vec::new();
    let mut subagents = Vec::new();
    for turn_index in indexes {
        let raw_turns = turns.get(&turn_index).unwrap_or(&empty);
        let raw_calls = calls.get(&turn_index).unwrap_or(&empty);
        let raw_events = events.get(&turn_index).unwrap_or(&empty);
        let Some(at) = raw_turns
            .iter()
            .chain(raw_calls.iter())
            .chain(raw_events.iter())
            .filter_map(|row| datetime(row, "created_at"))
            .min()
        else {
            continue;
        };

        let latencies: Vec<i64> =
            raw_turns.iter().filter_map(|row| opt_int(row, "latency_ms")).collect();
        let costs: Vec<Option<f64>> =
            raw_calls.iter().map(|row| call_cost_usd(prices, row)).collect();
        let mut providers = BTreeSet::new();
        let mut models = BTreeSet::new();
        for row in raw_turns.iter().chain(raw_calls.iter()) {
            if let Some(provider) = string(row, "provider") {
                providers.insert(provider.to_string());
            }
            if let Some(model) = string(row, "model") {
                models.insert(model.to_string());
            }
        }
        let actors: BTreeSet<String> = raw_turns
            .iter()
            .filter_map(|row| string(row, "actor_user_id"))
            .map(str::to_string)
            .collect();
        let statuses: BTreeSet<String> =
            raw_turns.iter().filter_map(|row| string(row, "status")).map(str::to_string).collect();
        let status =
            if statuses.contains("error") { Some("error".to_string()) } else { one(&statuses) };

        let mut user_messages = 0;
        let mut assistant_messages = 0;
        let mut seen_subagents = BTreeSet::new();
        for event_row in raw_events {
            let Some(event) = event_row.get("event").filter(|event| event.is_object()) else {
                continue;
            };
            match string(event_row, "event_type") {
                Some("TEXT_MESSAGE_START") => assistant_messages += 1,
                Some("CUSTOM") if string(event, "name") == Some(USER_MESSAGE_EVENT) => {
                    user_messages += 1
                }
                Some("ACTIVITY_SNAPSHOT")
                    if string(event, "activityType") == Some(SUBAGENTS_ACTIVITY) =>
                {
                    let entries = event.get("content").and_then(|content| content.get("subagents"));
                    if let Some(entries) = entries.and_then(Value::as_array) {
                        for entry in entries {
                            if let Some(label) = string(entry, "label") {
                                seen_subagents.insert(label.to_string());
                            }
                        }
                    }
                }
                _ => {}
            }
        }

        subagents.extend(seen_subagents.into_iter().map(|label| Subagent {
            turn_index,
            label,
            at,
        }));
        let priced: Vec<f64> = costs.iter().flatten().copied().collect();
        facts.push(TurnFact {
            turn_index,
            actor_user_id: one(&actors),
            provider: one(&providers),
            model: one(&models),
            failed: i64::from(status.as_deref() == Some("error")),
            status,
            created_at: at,
            duration_ms: latencies.iter().max().copied(),
            source_rows: raw_turns.len(),
            user_messages,
            assistant_messages,
            tool_calls: raw_turns.iter().map(|row| int(row, "tool_calls")).sum(),
            input_tokens: raw_turns.iter().map(|row| int(row, "input_tokens")).sum(),
            output_tokens: raw_turns.iter().map(|row| int(row, "output_tokens")).sum(),
            cached_tokens: raw_turns.iter().map(|row| int(row, "cached_tokens")).sum(),
            total_tokens: raw_turns.iter().map(|row| total_tokens(row)).sum(),
            billed_calls: raw_calls.len() as i64,
            billed_input_tokens: raw_calls.iter().map(|row| int(row, "input_tokens")).sum(),
            billed_output_tokens: raw_calls.iter().map(|row| int(row, "output_tokens")).sum(),
            billed_cached_tokens: raw_calls.iter().map(|row| int(row, "cached_tokens")).sum(),
            billed_cache_write_tokens: raw_calls
                .iter()
                .map(|row| int(row, "cache_write_tokens"))
                .sum(),
            priced_calls: priced.len() as i64,
            unpriced_calls: (costs.len() - priced.len()) as i64,
            cost_usd: (!priced.is_empty()).then(|| priced.iter().sum()),
            latency_ms_total: latencies.iter().sum(),
            latency_samples: latencies.len() as i64,
        });
    }
    (facts, subagents)
}

/// `ragbits_analytics.facts.labels_with_roles`: `(label, role)` pairs, each label once at its
/// strongest role.
fn labels_with_roles(record: &Value) -> Vec<(String, &'static str)> {
    let mut pairs = Vec::new();
    let mut claimed = BTreeSet::new();
    if let Some(main) = string(record, "main").filter(|main| !main.is_empty()) {
        pairs.push((main.to_string(), "main"));
        claimed.insert(main.to_string());
    }
    for (field, role) in [("additional", "additional"), ("seen", "seen_only")] {
        for label in record.get(field).and_then(Value::as_array).into_iter().flatten() {
            if let Some(label) = label.as_str().filter(|label| !label.is_empty()) {
                if claimed.insert(label.to_string()) {
                    pairs.push((label.to_string(), role));
                }
            }
        }
    }
    pairs
}

fn annotations_of(conversation: &Value) -> Vec<(String, Value)> {
    let Some(annotations) = conversation
        .get("metadata")
        .and_then(|metadata| metadata.get("annotations"))
        .and_then(Value::as_object)
    else {
        return Vec::new();
    };
    let mut sorted: Vec<(String, Value)> = annotations
        .iter()
        .filter(|(_, record)| record.is_object())
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect();
    sorted.sort_by(|a, b| a.0.cmp(&b.0));
    sorted
}

struct AnnotationFact {
    dimension: String,
    label: String,
    role: &'static str,
    version: String,
    turn_index: i64,
    at: DateTime<Utc>,
    time_exact: bool,
    dim_label_count: i64,
    dim_seen_count: i64,
}

impl AnnotationFact {
    fn is_current(&self) -> bool {
        self.role != "seen_only"
    }
}

/// `ragbits_analytics.facts.facts_for_conversation`.
fn annotation_facts(
    conversation: &Value,
    turn_time: &BTreeMap<i64, DateTime<Utc>>,
    conv_created_at: DateTime<Utc>,
) -> Vec<AnnotationFact> {
    let mut facts = Vec::new();
    for (dimension, record) in annotations_of(conversation) {
        let pairs = labels_with_roles(&record);
        if pairs.is_empty() {
            continue;
        }
        let turn_index = opt_int(&record, "turn_index").unwrap_or(0);
        let exact = turn_time.get(&turn_index).copied();
        let at = exact.unwrap_or(conv_created_at);
        let seen = record.get("seen").and_then(Value::as_array).map_or(0, Vec::len) as i64;
        let dim_label_count = pairs.iter().filter(|(_, role)| *role != "seen_only").count() as i64;
        let version = match record.get("version") {
            Some(Value::String(v)) => v.clone(),
            Some(Value::Null) | None => String::new(),
            Some(other) => other.to_string(),
        };
        for (label, role) in pairs {
            facts.push(AnnotationFact {
                dimension: dimension.clone(),
                label,
                role,
                version: version.clone(),
                turn_index,
                at,
                time_exact: exact.is_some() && role != "seen_only",
                dim_label_count,
                dim_seen_count: seen,
            });
        }
    }
    facts
}

/// `ragbits_analytics.conversations.conversation_fact`, folded straight to its JSON row.
fn conversation_row(
    tenant: &str,
    conversation_id: &str,
    conversation: &Value,
    created_at: DateTime<Utc>,
    turns: &[TurnFact],
) -> (Value, BTreeMap<String, String>) {
    let mut main_labels = BTreeMap::new();
    let (mut labels, mut dropped, mut dimensions) = (0, 0, 0);
    for (dimension, record) in annotations_of(conversation) {
        let pairs = labels_with_roles(&record);
        if pairs.is_empty() {
            continue;
        }
        dimensions += 1;
        for (label, role) in pairs {
            if role == "main" {
                main_labels.insert(dimension.clone(), label);
            }
            if role == "seen_only" {
                dropped += 1;
            } else {
                labels += 1;
            }
        }
    }
    let providers: BTreeSet<&String> =
        turns.iter().filter_map(|turn| turn.provider.as_ref()).collect();
    let models: BTreeSet<&String> = turns.iter().filter_map(|turn| turn.model.as_ref()).collect();
    let last_activity_at = turns.iter().map(|turn| turn.created_at).max();
    let priced_calls: i64 = turns.iter().map(|turn| turn.priced_calls).sum();
    let known_cost: f64 = turns.iter().filter_map(|turn| turn.cost_usd).sum();
    let max_latency_ms = turns.iter().filter_map(|turn| turn.duration_ms).max();
    let latency_ms_total: i64 = turns.iter().map(|turn| turn.latency_ms_total).sum();
    let latency_samples: i64 = turns.iter().map(|turn| turn.latency_samples).sum();
    let sum = |f: fn(&TurnFact) -> i64| turns.iter().map(f).sum::<i64>();
    let duration =
        (last_activity_at.unwrap_or(created_at) - created_at).num_milliseconds() as f64 / 1000.0;
    let row = json!({
        "tenant_id": tenant,
        "conversation_id": conversation_id,
        "agent": conversation.get("sdk").cloned().unwrap_or(Value::Null),
        "user_id": conversation.get("user_id").cloned().unwrap_or(Value::Null),
        "status": conversation.get("status").cloned().unwrap_or(Value::Null),
        "provider": if providers.len() == 1 { json!(providers.iter().next()) } else { Value::Null },
        "model": if models.len() == 1 { json!(models.iter().next()) } else { Value::Null },
        "created_at": iso(created_at),
        "last_activity_at": iso_opt(last_activity_at),
        "duration_seconds": duration.round_ties_even() as i64,
        "turns": turns.len(),
        "failed_turns": sum(|t| t.failed),
        "user_messages": sum(|t| t.user_messages),
        "assistant_messages": sum(|t| t.assistant_messages),
        "messages": sum(|t| t.user_messages + t.assistant_messages),
        "tool_calls": sum(|t| t.tool_calls),
        "input_tokens": sum(|t| t.input_tokens),
        "output_tokens": sum(|t| t.output_tokens),
        "cached_tokens": sum(|t| t.cached_tokens),
        "total_tokens": sum(|t| t.total_tokens),
        "llm_calls": sum(|t| t.billed_calls),
        "billed_input_tokens": sum(|t| t.billed_input_tokens),
        "billed_output_tokens": sum(|t| t.billed_output_tokens),
        "billed_cached_tokens": sum(|t| t.billed_cached_tokens),
        "billed_cache_write_tokens": sum(|t| t.billed_cache_write_tokens),
        "priced_calls": priced_calls,
        "unpriced_calls": sum(|t| t.unpriced_calls),
        "cost_usd": (priced_calls > 0).then_some(known_cost),
        "latency_ms_total": latency_ms_total,
        "latency_samples": latency_samples,
        "max_latency_ms": max_latency_ms,
        "providers": providers.len(),
        "models": models.len(),
        "dimensions": dimensions,
        "labels": labels,
        "dropped_labels": dropped,
        "annotated": i64::from(dimensions > 0),
    });
    (row, main_labels)
}

// ---------------------------------------------------------------------------------------------
// Accumulators — `ragbits_analytics.aggregate.SummaryAccumulator` and `project.ProjectAccumulator`.
// ---------------------------------------------------------------------------------------------

#[derive(Default)]
struct Summary {
    facts: i64,
    current_facts: i64,
    dimensions: BTreeSet<String>,
    labels: BTreeSet<(String, String)>,
    inexact_time_facts: i64,
    first_at: Option<DateTime<Utc>>,
    last_at: Option<DateTime<Utc>>,
}

impl Summary {
    fn add(&mut self, fact: &AnnotationFact) {
        self.facts += 1;
        self.current_facts += i64::from(fact.is_current());
        self.dimensions.insert(fact.dimension.clone());
        self.labels.insert((fact.dimension.clone(), fact.label.clone()));
        self.inexact_time_facts += i64::from(!fact.time_exact);
        if fact.time_exact {
            self.first_at = Some(self.first_at.map_or(fact.at, |first| first.min(fact.at)));
            self.last_at = Some(self.last_at.map_or(fact.at, |last| last.max(fact.at)));
        }
    }

    fn as_json(&self, total_conversations: Option<i64>, annotated: i64, complete: bool) -> Value {
        let mut out = json!({
            "complete": complete,
            "facts": self.facts,
            "current_facts": self.current_facts,
            "sticky_only_facts": self.facts - self.current_facts,
            "annotated_conversations": annotated,
            "dimensions": self.dimensions.len(),
            "labels": self.labels.len(),
            "inexact_time_facts": self.inexact_time_facts,
        });
        let object = out.as_object_mut().unwrap();
        if self.facts > 0 {
            object.insert("first_at".into(), iso_opt(self.first_at));
            object.insert("last_at".into(), iso_opt(self.last_at));
        }
        if let Some(total) = total_conversations {
            object.insert("total_conversations".into(), json!(total));
            let share = (total > 0).then(|| annotated as f64 / total as f64);
            object.insert("annotated_share".into(), json!(share));
        }
        out
    }
}

#[derive(Default)]
struct ProjectTotals {
    sums: BTreeMap<&'static str, i64>,
    billed_calls: i64,
    cost_total: f64,
    priced_calls: i64,
    max_latency_ms: Option<i64>,
}

const SUMMED: [&str; 19] = [
    "conversations",
    "annotated_conversations",
    "user_messages",
    "assistant_messages",
    "turns",
    "failed_turns",
    "tool_calls",
    "input_tokens",
    "output_tokens",
    "cached_tokens",
    "total_tokens",
    "billed_input_tokens",
    "billed_output_tokens",
    "billed_cached_tokens",
    "billed_cache_write_tokens",
    "priced_calls",
    "unpriced_calls",
    "latency_ms_total",
    "latency_samples",
];

impl ProjectTotals {
    fn add(&mut self, row: &Value) {
        *self.sums.entry("conversations").or_default() += 1;
        *self.sums.entry("annotated_conversations").or_default() += int(row, "annotated");
        for field in SUMMED.iter().skip(2) {
            *self.sums.entry(field).or_default() += int(row, field);
        }
        self.billed_calls += int(row, "llm_calls");
        self.priced_calls += int(row, "priced_calls");
        if let Some(cost) = row.get("cost_usd").and_then(Value::as_f64) {
            self.cost_total += cost;
        }
        if let Some(max) = opt_int(row, "max_latency_ms") {
            self.max_latency_ms = Some(self.max_latency_ms.map_or(max, |known| known.max(max)));
        }
    }

    fn as_json(&self, complete: bool) -> Value {
        let get = |field: &str| self.sums.get(field).copied().unwrap_or(0);
        let samples = get("latency_samples");
        let mut out = Map::new();
        out.insert("complete".into(), json!(complete));
        for field in SUMMED {
            out.insert(field.into(), json!(get(field)));
            if field == "assistant_messages" {
                out.insert(
                    "messages".into(),
                    json!(get("user_messages") + get("assistant_messages")),
                );
            }
        }
        out.insert("billed_calls".into(), json!(self.billed_calls));
        out.insert("cost_usd".into(), json!((self.priced_calls > 0).then_some(self.cost_total)));
        out.insert(
            "avg_latency_ms".into(),
            json!((samples > 0).then(
                || (get("latency_ms_total") as f64 / samples as f64).round_ties_even() as i64
            )),
        );
        out.insert("max_latency_ms".into(), json!(self.max_latency_ms));
        Value::Object(out)
    }
}

// ---------------------------------------------------------------------------------------------
// The scan.
// ---------------------------------------------------------------------------------------------

/// What one scan produced: the same tables and coverage `ragbits_analytics.scan.ScanResult` carries.
pub struct ScanResult {
    conversations: Vec<(Value, BTreeMap<String, String>)>,
    turns: Vec<Value>,
    /// Retained turn facts with their identity, for the pulse's window fold.
    turn_points: Vec<TurnPoint>,
    annotations: Vec<Value>,
    subagents: Vec<Value>,
    dimensions: Vec<String>,
    agents: Vec<String>,
    summary: Value,
    totals: Value,
    stats: Value,
    truncated: bool,
    summary_complete: bool,
}

struct TurnPoint {
    agent: String,
    /// The conversation's tenant. The read model is cross-tenant, so an id alone does not address
    /// the conversation this point came from — the console needs both to open it.
    tenant_id: String,
    conversation_id: String,
    status: Option<String>,
    at: DateTime<Utc>,
    total_tokens: i64,
    failed: i64,
}

/// Whether the aggregate has ever heard from this project: its `core/conversations` table exists.
/// `false` is the signal to fall back to relaying — the project replicates nowhere, so the record
/// here would be an empty lie about it.
pub fn knows_project(store: &dyn AggregateStore, project: &str) -> bool {
    match store.read_range(project, "core", "conversations", &[], None, 1) {
        Ok(_) => true,
        Err(err) => err.downcast_ref::<ReadRefused>().is_none(),
    }
}

/// One project scan over the aggregate. `limit` caps retained fact rows, whole conversations at
/// a time; the summary and totals always describe everything scanned.
pub fn scan(store: &dyn AggregateStore, project: &str, limit: usize) -> Result<ScanResult> {
    let prices = seed_prices();
    let mut control = Control { started: Instant::now(), deadline: DEADLINE, reason: None };
    let mut conversations = Pager::new(store, project, "conversations");
    let mut turns = Groups::new(Pager::new(store, project, "turns"));
    let mut calls = Groups::new(Pager::new(store, project, "llm_calls"));
    let mut events = Groups::new(Pager::new(store, project, "agui_events"));

    let mut result = ScanResult {
        conversations: Vec::new(),
        turns: Vec::new(),
        turn_points: Vec::new(),
        annotations: Vec::new(),
        subagents: Vec::new(),
        dimensions: Vec::new(),
        agents: Vec::new(),
        summary: Value::Null,
        totals: Value::Null,
        stats: Value::Null,
        truncated: false,
        summary_complete: true,
    };
    let mut summary = Summary::default();
    let mut project_totals = ProjectTotals::default();
    let mut dimensions = BTreeSet::new();
    let mut agents = BTreeSet::new();
    let (mut scanned, mut returned_conversations, mut returned_rows) = (0i64, 0i64, 0usize);
    let (mut annotated, mut annotation_fact_count, mut returned_annotation_facts, mut inexact) =
        (0i64, 0i64, 0i64, 0i64);
    let mut retaining = true;
    let mut row_limit_reached = false;

    while let Some(row) = conversations.next(&mut control)? {
        let key = (key_str(&row, 0).to_string(), key_str(&row, 1).to_string());
        let turn_rows = turns.advance(&key, &mut control)?;
        let call_rows = calls.advance(&key, &mut control)?;
        let event_rows = events.advance(&key, &mut control)?;
        if control.stopped() {
            break;
        }
        let conversation = &row.value;
        let Some(agent) = string(conversation, "sdk") else { continue };
        let Some(created_at) = datetime(conversation, "created_at") else { continue };
        agents.insert(agent.to_string());

        let (turn_facts, subagents) = turn_facts(&prices, &turn_rows, &call_rows, &event_rows);
        let mut times: BTreeMap<i64, DateTime<Utc>> = BTreeMap::new();
        for turn in &turn_rows {
            if let Some(at) = datetime(&turn.value, "created_at") {
                let entry = times.entry(key_int(turn, 2)).or_insert(at);
                *entry = (*entry).min(at);
            }
        }
        let (conversation_row, main_labels) =
            conversation_row(&key.0, &key.1, conversation, created_at, &turn_facts);
        project_totals.add(&conversation_row);
        scanned += 1;

        let annotations = annotation_facts(conversation, &times, created_at);
        for fact in &annotations {
            summary.add(fact);
            dimensions.insert(fact.dimension.clone());
            annotation_fact_count += 1;
            inexact += i64::from(!fact.time_exact);
        }
        annotated += i64::from(!annotations.is_empty());

        let conversation_rows = 1 + turn_facts.len() + annotations.len() + subagents.len();
        let keep = retaining && returned_rows + conversation_rows <= limit;
        if retaining && !keep {
            retaining = false;
            row_limit_reached = true;
        }
        if keep {
            result.turn_points.extend(turn_facts.iter().map(|turn| TurnPoint {
                agent: agent.to_string(),
                tenant_id: key.0.clone(),
                conversation_id: key.1.clone(),
                status: turn.status.clone(),
                at: turn.created_at,
                total_tokens: turn.total_tokens,
                failed: turn.failed,
            }));
            result.turns.extend(turn_facts.iter().map(|turn| turn.row(&key.0, &key.1, agent)));
            result.annotations.extend(annotations.iter().map(|fact| {
                json!({
                    "tenant_id": key.0,
                    "conversation_id": key.1,
                    "dimension": fact.dimension,
                    "label": fact.label,
                    "role": fact.role,
                    "version": fact.version,
                    "turn_index": fact.turn_index,
                    "at": iso(fact.at),
                    "time_exact": i64::from(fact.time_exact),
                    "agent": agent,
                    "user_id": conversation.get("user_id").cloned().unwrap_or(Value::Null),
                    "conv_created_at": iso(created_at),
                    "conv_turns": turn_facts.len(),
                    "dim_label_count": fact.dim_label_count,
                    "dim_seen_count": fact.dim_seen_count,
                    "is_current": i64::from(fact.is_current()),
                })
            }));
            result.subagents.extend(subagents.iter().map(|sub| {
                json!({
                    "tenant_id": key.0,
                    "conversation_id": key.1,
                    "turn_index": sub.turn_index,
                    "agent": agent,
                    "subagent": sub.label,
                    "at": iso(sub.at),
                })
            }));
            result.conversations.push((conversation_row, main_labels));
            returned_conversations += 1;
            returned_annotation_facts += annotations.len() as i64;
            returned_rows += conversation_rows;
        }
    }

    result.summary_complete = control.reason.is_none();
    result.truncated = row_limit_reached || !result.summary_complete;
    let total_conversations = result.summary_complete.then_some(scanned);
    result.dimensions = dimensions.into_iter().collect();
    result.agents = agents.into_iter().collect();
    result.summary = summary.as_json(total_conversations, annotated, result.summary_complete);
    result.totals = project_totals.as_json(result.summary_complete);
    result.stats = json!({
        "total_conversations": total_conversations,
        "scanned_conversations": scanned,
        "returned_conversations": returned_conversations,
        "returned_rows": returned_rows,
        "annotated_conversations": annotated,
        "annotation_facts": annotation_fact_count,
        "returned_annotation_facts": returned_annotation_facts,
        "inexact_time_facts": inexact,
        "truncated": result.truncated,
        "summary_complete": result.summary_complete,
        "stop_reason": control.reason,
    });
    Ok(result)
}

// ---------------------------------------------------------------------------------------------
// Payloads — byte-for-byte the shapes `ragbits_analytics.router` and `.pulse` serve.
// ---------------------------------------------------------------------------------------------

/// The facts body: every table from one scan, the dimension column set, and the scope —
/// which here says `"source": "aggregate"` so a reader knows it saw every instance's record.
pub fn facts_payload(result: &ScanResult, limit: usize) -> Value {
    let label_columns: Vec<String> = result
        .dimensions
        .iter()
        .map(|dimension| format!("{LABEL_COLUMN_PREFIX}{dimension}"))
        .collect();
    let conversations: Vec<Value> = result
        .conversations
        .iter()
        .map(|(row, main_labels)| {
            let mut row = row.clone();
            let object = row.as_object_mut().unwrap();
            for (dimension, column) in result.dimensions.iter().zip(&label_columns) {
                object.insert(column.clone(), json!(main_labels.get(dimension)));
            }
            row
        })
        .collect();
    json!({
        "scope": {
            "all_tenants": true,
            "agents": result.agents,
            "limit": limit,
            "deadline_seconds": DEADLINE.as_secs_f64(),
            "source": "aggregate",
        },
        "stats": result.stats,
        "summary": result.summary,
        "totals": result.totals,
        "dimensions": result.dimensions,
        "label_columns": label_columns,
        "conversations": conversations,
        "turns": result.turns,
        "annotations": result.annotations,
        "subagents": result.subagents,
    })
}

const WINDOW_MINUTES: i64 = 60;
const BUCKET_MINUTES: i64 = 5;
const RECENT_LIMIT: usize = 5;
const TOTAL_KEYS: [&str; 6] =
    ["conversations", "turns", "messages", "total_tokens", "cost_usd", "complete"];

/// `ragbits_analytics.pulse.pulse_payload`: the console card's rollup of one scan.
pub fn pulse_payload(result: &ScanResult, now: DateTime<Utc>) -> Value {
    let start = now - ChronoDuration::minutes(WINDOW_MINUTES);
    let span = ChronoDuration::minutes(BUCKET_MINUTES);
    let bucket_count = (WINDOW_MINUTES / BUCKET_MINUTES) as usize;
    let mut buckets: Vec<(DateTime<Utc>, i64, i64)> =
        (0..bucket_count).map(|index| (start + span * index as i32, 0, 0)).collect();
    let (mut window_turns, mut window_tokens, mut window_failed) = (0i64, 0i64, 0i64);
    let mut latest_by_agent: HashMap<&str, &TurnPoint> = HashMap::new();
    for turn in &result.turn_points {
        let previous = latest_by_agent.get(turn.agent.as_str());
        if previous.is_none_or(|previous| turn.at > previous.at) {
            latest_by_agent.insert(&turn.agent, turn);
        }
        if !(start <= turn.at && turn.at <= now) {
            continue;
        }
        window_turns += 1;
        window_tokens += turn.total_tokens;
        window_failed += turn.failed;
        let offset = (turn.at - start).num_milliseconds() / span.num_milliseconds();
        let index = (offset.max(0) as usize).min(bucket_count - 1);
        buckets[index].1 += 1;
        buckets[index].2 += turn.total_tokens;
    }
    let mut recent: Vec<&TurnPoint> = latest_by_agent.into_values().collect();
    recent.sort_by_key(|turn| std::cmp::Reverse(turn.at));
    recent.truncate(RECENT_LIMIT);
    let totals: Map<String, Value> = TOTAL_KEYS
        .iter()
        .map(|key| ((*key).to_string(), result.totals.get(*key).cloned().unwrap_or(Value::Null)))
        .collect();
    json!({
        "generated_at": iso(now),
        "window": {
            "minutes": WINDOW_MINUTES,
            "bucket_minutes": BUCKET_MINUTES,
            "start": iso(start),
            "end": iso(now),
        },
        "totals": totals,
        "window_totals": {"turns": window_turns, "total_tokens": window_tokens, "failed_turns": window_failed},
        "buckets": buckets.iter().map(|(at, turns, tokens)| json!({"start": iso(*at), "turns": turns, "total_tokens": tokens})).collect::<Vec<_>>(),
        "recent": recent.iter().map(|turn| json!({
            "agent": turn.agent,
            "at": iso(turn.at),
            "tenant_id": turn.tenant_id,
            "conversation_id": turn.conversation_id,
            "status": turn.status,
        })).collect::<Vec<_>>(),
        "exact": !result.truncated && result.summary_complete,
        "source": "aggregate",
    })
}

/// The Access tab's series covers the last month...
const USER_WINDOW_DAYS: i64 = 30;
/// ...at daily grain: a user's activity read at the grain people actually work in.
const USER_BUCKET_DAYS: i64 = 1;

/// One user's fold. Mutable by design — one per user, alive only inside `users_payload`.
#[derive(Default)]
struct UserUsage {
    conversations_owned: i64,
    /// `(tenant, conversation)` — a conversation id is unique per tenant, not per project.
    written: BTreeSet<(String, String)>,
    agents: BTreeSet<String>,
    turns: i64,
    failed_turns: i64,
    user_messages: i64,
    assistant_messages: i64,
    tool_calls: i64,
    input_tokens: i64,
    output_tokens: i64,
    cached_tokens: i64,
    total_tokens: i64,
    priced_calls: i64,
    unpriced_calls: i64,
    cost_total: f64,
    first_activity_at: Option<DateTime<Utc>>,
    last_activity_at: Option<DateTime<Utc>>,
    window_turns: i64,
    window_total_tokens: i64,
    bucket_turns: Vec<i64>,
    bucket_tokens: Vec<i64>,
}

impl UserUsage {
    fn new(buckets: usize) -> Self {
        Self { bucket_turns: vec![0; buckets], bucket_tokens: vec![0; buckets], ..Self::default() }
    }

    fn row(&self, user_id: Option<&str>, bucket_starts: &[String]) -> Value {
        let series: Vec<Value> = bucket_starts
            .iter()
            .enumerate()
            .map(|(index, start)| {
                json!({
                    "start": start,
                    "turns": self.bucket_turns[index],
                    "total_tokens": self.bucket_tokens[index],
                })
            })
            .collect();
        json!({
            "user_id": user_id,
            "conversations_owned": self.conversations_owned,
            "conversations_written": self.written.len(),
            "agents": self.agents.iter().collect::<Vec<_>>(),
            "turns": self.turns,
            "failed_turns": self.failed_turns,
            "user_messages": self.user_messages,
            "assistant_messages": self.assistant_messages,
            "messages": self.user_messages + self.assistant_messages,
            "tool_calls": self.tool_calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_tokens": self.cached_tokens,
            "total_tokens": self.total_tokens,
            "priced_calls": self.priced_calls,
            "unpriced_calls": self.unpriced_calls,
            // Unknown, not zero: a user whose calls were all unpriceable has spent an amount this
            // project cannot state. Rendering 0 would claim it knows they spent nothing.
            "cost_usd": if self.priced_calls > 0 { json!(self.cost_total) } else { Value::Null },
            "first_activity_at": iso_opt(self.first_activity_at),
            "last_activity_at": iso_opt(self.last_activity_at),
            "window_turns": self.window_turns,
            "window_total_tokens": self.window_total_tokens,
            "buckets": series,
        })
    }
}

/// Per-user usage: one row per user, folded from the same scan the facts and pulse payloads fold,
/// so the Access tab can never disagree with the analytics page about what happened.
///
/// **Attribution is at turn grain, by `actor_user_id`.** A conversation has one owner, but a shared
/// conversation's turns can be written by someone else — folding spend by the conversation's
/// `user_id` would bill the owner for another person's tokens. Ownership survives as its own count,
/// so the two questions stay apart: `conversations_owned` beside `conversations_written`.
///
/// **Turns no person drove** — a runner, or rows predating `actor_user_id` — are neither dropped nor
/// folded into somebody's row. They sum once under `unattributed`, outside `users`, because that key
/// cannot be joined to a directory row and a `user_id: null` entry in the list renders as a ghost.
///
/// **Lifetime measures, one windowed series.** Every measure covers every turn the scan saw; only
/// `buckets` and the `window_*` totals are windowed, to the last [`USER_WINDOW_DAYS`] days in daily
/// buckets aligned to the window start — not to UTC midnight, which would make the final bucket a
/// partial day and draw a dip that is an artefact of the clock rather than a drop in usage.
pub fn users_payload(result: &ScanResult, now: DateTime<Utc>) -> Value {
    let start = now - ChronoDuration::days(USER_WINDOW_DAYS);
    let span = ChronoDuration::days(USER_BUCKET_DAYS);
    let bucket_count = (USER_WINDOW_DAYS / USER_BUCKET_DAYS) as usize;
    let bucket_starts: Vec<String> =
        (0..bucket_count).map(|index| iso(start + span * index as i32)).collect();

    let mut users: BTreeMap<String, UserUsage> = BTreeMap::new();
    let mut unattributed = UserUsage::new(bucket_count);

    // A conversation with no turns still has an owner, and that owner belongs in the join with zero
    // usage rather than being absent from it.
    for (conversation, _) in &result.conversations {
        let owner = string(conversation, "user_id");
        let entry = match owner {
            Some(owner) => {
                users.entry(owner.to_string()).or_insert_with(|| UserUsage::new(bucket_count))
            }
            None => &mut unattributed,
        };
        entry.conversations_owned += 1;
    }

    for turn in &result.turns {
        let Some(at) = datetime(turn, "created_at") else { continue };
        let entry = match string(turn, "actor_user_id") {
            Some(actor) => {
                users.entry(actor.to_string()).or_insert_with(|| UserUsage::new(bucket_count))
            }
            None => &mut unattributed,
        };
        if let (Some(tenant), Some(conversation)) =
            (string(turn, "tenant_id"), string(turn, "conversation_id"))
        {
            entry.written.insert((tenant.to_string(), conversation.to_string()));
        }
        if let Some(agent) = string(turn, "agent") {
            entry.agents.insert(agent.to_string());
        }
        entry.turns += 1;
        entry.failed_turns += int(turn, "failed");
        entry.user_messages += int(turn, "user_messages");
        entry.assistant_messages += int(turn, "assistant_messages");
        entry.tool_calls += int(turn, "tool_calls");
        entry.input_tokens += int(turn, "input_tokens");
        entry.output_tokens += int(turn, "output_tokens");
        entry.cached_tokens += int(turn, "cached_tokens");
        entry.total_tokens += int(turn, "total_tokens");
        entry.priced_calls += int(turn, "priced_calls");
        entry.unpriced_calls += int(turn, "unpriced_calls");
        if let Some(cost) = turn.get("cost_usd").and_then(Value::as_f64) {
            entry.cost_total += cost;
        }
        if entry.first_activity_at.is_none_or(|first| at < first) {
            entry.first_activity_at = Some(at);
        }
        if entry.last_activity_at.is_none_or(|last| at > last) {
            entry.last_activity_at = Some(at);
        }
        // A turn outside the window is left out of the series rather than clamped into an edge
        // bucket, which would draw a spike that never happened.
        if start <= at && at <= now {
            let offset = (at - start).num_milliseconds() / span.num_milliseconds();
            let index = (offset.max(0) as usize).min(bucket_count - 1);
            entry.window_turns += 1;
            entry.window_total_tokens += int(turn, "total_tokens");
            entry.bucket_turns[index] += 1;
            entry.bucket_tokens[index] += int(turn, "total_tokens");
        }
    }

    let mut rows: Vec<Value> =
        users.iter().map(|(user_id, usage)| usage.row(Some(user_id), &bucket_starts)).collect();
    // Busiest first, then by id — a stable order, so a client that does not sort still sees the rows
    // that matter and two identical scans serve an identical payload.
    rows.sort_by(|left, right| {
        let turns = |row: &Value| row.get("turns").and_then(Value::as_i64).unwrap_or(0);
        let id = |row: &Value| string(row, "user_id").unwrap_or_default().to_string();
        turns(right).cmp(&turns(left)).then_with(|| id(left).cmp(&id(right)))
    });

    json!({
        "generated_at": iso(now),
        "window": {
            "days": USER_WINDOW_DAYS,
            "bucket_days": USER_BUCKET_DAYS,
            "start": iso(start),
            "end": iso(now),
        },
        "users": rows,
        // Kept out of `users` on purpose — see the fold's doc comment.
        "unattributed": unattributed.row(None, &bucket_starts),
        // A truncated scan retained only some rows, so every count here may undercount. Said
        // outright so the tab can mark itself approximate instead of presenting a sample as the
        // population.
        "exact": !result.truncated && result.summary_complete,
        "source": "aggregate",
    })
}

/// A `limit` query value the way the project's route validates it: `1..=MAX_LIMIT`.
pub fn parse_limit(query: Option<&str>) -> Result<usize> {
    let Some(query) = query else { return Ok(DEFAULT_LIMIT) };
    for pair in query.split('&') {
        if let Some(raw) = pair.strip_prefix("limit=") {
            let limit: usize = raw.parse().map_err(|_| anyhow!("limit must be an integer"))?;
            if !(1..=MAX_LIMIT).contains(&limit) {
                return Err(anyhow!("limit must be between 1 and {MAX_LIMIT}"));
            }
            return Ok(limit);
        }
    }
    Ok(DEFAULT_LIMIT)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn scan_of(conversations: Vec<Value>, turns: Vec<Value>) -> ScanResult {
        ScanResult {
            conversations: conversations.into_iter().map(|c| (c, BTreeMap::new())).collect(),
            turns,
            turn_points: Vec::new(),
            annotations: Vec::new(),
            subagents: Vec::new(),
            dimensions: Vec::new(),
            agents: Vec::new(),
            summary: json!({}),
            totals: json!({}),
            stats: json!({}),
            truncated: false,
            summary_complete: true,
        }
    }

    fn turn(actor: Option<&str>, at: &str, tokens: i64, cost: Option<f64>) -> Value {
        json!({
            "tenant_id": "t", "conversation_id": "c1", "agent": "billing",
            "actor_user_id": actor, "created_at": at,
            "total_tokens": tokens, "priced_calls": if cost.is_some() {1} else {0},
            "unpriced_calls": if cost.is_some() {0} else {1}, "cost_usd": cost,
        })
    }

    fn now() -> DateTime<Utc> {
        Utc.with_ymd_and_hms(2026, 8, 20, 12, 0, 0).unwrap()
    }

    fn user<'a>(payload: &'a Value, id: &str) -> &'a Value {
        payload["users"]
            .as_array()
            .unwrap()
            .iter()
            .find(|row| row["user_id"] == json!(id))
            .unwrap_or_else(|| panic!("no row for {id} in {payload}"))
    }

    /// The rule the whole fold exists for: a shared conversation's turns belong to whoever wrote
    /// them, not to the owner. Folding by the conversation's `user_id` would bill Ada for Grace's
    /// tokens, which is the difference between a usage report and an invoice for someone else.
    #[test]
    fn spend_follows_the_writer_not_the_conversations_owner() {
        let result = scan_of(
            vec![json!({"user_id": "ada"})],
            vec![
                turn(Some("ada"), "2026-08-19T10:00:00+00:00", 100, Some(0.10)),
                turn(Some("grace"), "2026-08-19T11:00:00+00:00", 400, Some(0.40)),
            ],
        );
        let payload = users_payload(&result, now());

        assert_eq!(user(&payload, "ada")["total_tokens"], json!(100));
        assert_eq!(user(&payload, "grace")["total_tokens"], json!(400));
        // Ownership is still reported — as its own measure, answering its own question.
        assert_eq!(user(&payload, "ada")["conversations_owned"], json!(1));
        assert_eq!(user(&payload, "grace")["conversations_owned"], json!(0));
        assert_eq!(user(&payload, "grace")["conversations_written"], json!(1));
    }

    /// Turns no person drove are neither dropped nor attributed to somebody. A `user_id: null` row
    /// inside `users` would render as a ghost user the console cannot manage or explain.
    #[test]
    fn turns_no_person_drove_are_summed_apart_from_every_user() {
        let result = scan_of(
            vec![],
            vec![
                turn(Some("ada"), "2026-08-19T10:00:00+00:00", 100, Some(0.10)),
                turn(None, "2026-08-19T10:05:00+00:00", 70, Some(0.07)),
            ],
        );
        let payload = users_payload(&result, now());

        assert_eq!(payload["users"].as_array().unwrap().len(), 1);
        assert_eq!(payload["unattributed"]["turns"], json!(1));
        assert_eq!(payload["unattributed"]["total_tokens"], json!(70));
        assert_eq!(payload["unattributed"]["user_id"], Value::Null);
    }

    /// Unknown is not zero: a user whose calls were all unpriceable has spent an amount this project
    /// cannot state, and `$0.00` would claim it knows they spent nothing.
    #[test]
    fn unpriceable_spend_reports_unknown_rather_than_zero() {
        let result =
            scan_of(vec![], vec![turn(Some("ada"), "2026-08-19T10:00:00+00:00", 100, None)]);
        let payload = users_payload(&result, now());

        assert_eq!(user(&payload, "ada")["cost_usd"], Value::Null);
        assert_eq!(user(&payload, "ada")["unpriced_calls"], json!(1));
    }

    /// Lifetime measures count every turn; only the series is windowed. A turn older than the window
    /// is left out of the buckets rather than clamped into the first one, which would draw a spike
    /// that never happened.
    #[test]
    fn an_old_turn_counts_for_the_lifetime_total_but_not_the_series() {
        let result = scan_of(
            vec![],
            vec![
                turn(Some("ada"), "2026-01-01T10:00:00+00:00", 500, Some(0.50)),
                turn(Some("ada"), "2026-08-19T10:00:00+00:00", 100, Some(0.10)),
            ],
        );
        let payload = users_payload(&result, now());
        let ada = user(&payload, "ada");

        assert_eq!(ada["turns"], json!(2));
        assert_eq!(ada["total_tokens"], json!(600));
        assert_eq!(ada["window_turns"], json!(1));
        assert_eq!(ada["window_total_tokens"], json!(100));
        let series: i64 =
            ada["buckets"].as_array().unwrap().iter().map(|b| b["turns"].as_i64().unwrap()).sum();
        assert_eq!(series, 1, "only the in-window turn belongs to the series");
        assert_eq!(ada["buckets"].as_array().unwrap().len(), USER_WINDOW_DAYS as usize);
        // The activity bounds are lifetime, so they still see the old turn.
        assert_eq!(ada["first_activity_at"], json!("2026-01-01T10:00:00+00:00"));
    }

    /// A truncated scan is a sample; saying so is what stops the tab presenting it as the population.
    #[test]
    fn a_truncated_scan_marks_the_answer_inexact() {
        let mut result =
            scan_of(vec![], vec![turn(Some("ada"), "2026-08-19T10:00:00+00:00", 1, None)]);
        assert_eq!(users_payload(&result, now())["exact"], json!(true));
        result.truncated = true;
        assert_eq!(users_payload(&result, now())["exact"], json!(false));
    }
}
