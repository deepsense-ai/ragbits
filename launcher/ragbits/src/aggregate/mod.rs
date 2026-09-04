//! The launcher-hosted aggregate (ADR 0031): the one durable record every instance of every
//! project replicates its turns into, and reads evicted history back from.
//!
//! Three layers, shallow to deep. The **routes** under `/ragbits/aggregate/*` are the contract an
//! instance codes against — a schema registration, a lease, a turn envelope, a generic range read
//! — and they are the only thing an instance ever sees. Behind them the [`AggregateStore`] seam
//! is what an *engine* implements; [`sqlite::SqliteStore`] is the only implementation today and
//! Postgres is the anticipated second, which is why nothing in the route layer speaks SQL. The
//! engine's job is the one-transaction rule: a turn's generation check, every row it carries, and
//! its idempotency record land together or not at all.
//!
//! Who may call: an instance presents a token the launcher minted for its *project* when it
//! started the instance (`RAGBITS_AGGREGATE_TOKEN`, see [`crate::identity::LauncherIdentity::
//! mint_aggregate`]). The launcher verifies its own signature, so a restart invalidates nothing
//! and no credential store is needed; the token names the project, and every row and lease the
//! aggregate holds is scoped by that name, so one project's instances can never read or touch
//! another's record. Within a project the envelope names its instance for the lease — the fence
//! of ADR 0027 guards against two honest appenders racing, not against a project attacking
//! itself.

pub mod blobs;
pub mod postgres;
pub mod sqlite;

use std::collections::BTreeMap;
use std::sync::Arc;

use anyhow::{bail, Result};
use axum::body::Body;
use axum::body::Bytes;
use axum::extract::{DefaultBodyLimit, Path, Query, State};
use axum::http::{header, Request, StatusCode};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post, put};
use axum::{Json, Router};
use blobs::{BlobStore, PutOutcome, PutRefused};
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::brand;
use crate::identity::LauncherIdentity;

/// Where the aggregate routes live on the launcher; every path below is relative to it.
pub const ROUTE_PREFIX: &str = "/ragbits/aggregate";

/// A lease that is not renewed is free for another instance after this long. Long enough that a
/// drain under ADR 0030's 60 s retry ceiling keeps it; short enough that a dead owner does not
/// hold a conversation hostage for much longer than a user would wait.
pub const DEFAULT_LEASE_TTL_S: u64 = 120;

/// Upper bound on one range read, so a client that asks for "everything" gets a page and a
/// cursor rather than the launcher materializing a tenant's whole history in one response.
pub const MAX_PAGE: usize = 1000;

// ---------------------------------------------------------------------------------------------
// Schema: what an instance declares so its tables can be generated.
// ---------------------------------------------------------------------------------------------

/// The kinds `rb2.db.keys` packs, and therefore the only column types a generated key has.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum KeyKind {
    Str,
    Int,
    Bytes,
}

/// One key column of a replicating table: `TableSpec.key[i]` on the Python side.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct KeyColumn {
    pub name: String,
    pub kind: KeyKind,
}

/// One replicating `TableSpec`, as the instance registers it: the module that owns it, its bare
/// name, its key columns in key order. The generated table is `<module>__<table>`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TableSchema {
    pub module: String,
    pub table: String,
    pub key: Vec<KeyColumn>,
}

/// Column names the generated table reserves for itself, which a key column may not shadow.
const RESERVED_COLUMNS: [&str; 3] = ["project", "value", "turn_id"];

fn is_identifier(s: &str) -> bool {
    !s.is_empty()
        && s.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_')
        && !s.as_bytes()[0].is_ascii_digit()
}

impl TableSchema {
    /// The SQL table name. Two identifiers joined by a double underscore cannot collide with the
    /// bookkeeping tables, which carry none.
    pub fn sql_name(&self) -> String {
        format!("{}__{}", self.module, self.table)
    }

    /// Refuse anything that could not become a table: identifiers are validated rather than
    /// quoted, because a name that needs quoting is a name analytics would have to quote too.
    pub fn validate(&self) -> Result<()> {
        if !is_identifier(&self.module) || !is_identifier(&self.table) {
            bail!(
                "{}/{}: module and table must be lower_snake identifiers",
                self.module,
                self.table
            );
        }
        if self.key.is_empty() {
            bail!("{}/{}: a table declares at least one key column", self.module, self.table);
        }
        let mut seen = std::collections::BTreeSet::new();
        for column in &self.key {
            if !is_identifier(&column.name) {
                bail!(
                    "{}/{}: key column {:?} is not an identifier",
                    self.module,
                    self.table,
                    column.name
                );
            }
            if RESERVED_COLUMNS.contains(&column.name.as_str()) {
                bail!("{}/{}: key column {:?} is reserved", self.module, self.table, column.name);
            }
            if !seen.insert(column.name.as_str()) {
                bail!("{}/{}: key column {:?} repeats", self.module, self.table, column.name);
            }
        }
        Ok(())
    }
}

// ---------------------------------------------------------------------------------------------
// The wire: what a turn envelope and a range read carry.
// ---------------------------------------------------------------------------------------------

/// One row of a turn. `table` is the namespaced `"<module>/<table>"` the instance's own store
/// uses (ADR 0014); `key` is the tuple key as a JSON array, each element in its column's wire
/// form (`str` → string, `int` → number, `bytes` → unpadded base64url string); `value` is the
/// row's JSON, or `null` for a deletion — a retention erase replicates like anything else.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RowWrite {
    pub table: String,
    pub key: Vec<Value>,
    pub value: Option<Value>,
}

/// The generation an envelope carries before any lease exists for its conversation
/// (ADR 0032): a backfill's, and a drain's until it has taken the lease.
pub const PRE_LEASE_GENERATION: i64 = 0;

/// What an envelope is (ADR 0033). One route, one order, three kinds.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum EnvelopeKind {
    /// The rows of one `HistoryStore.turn()` transaction, fenced by the conversation lease
    /// (ADR 0031). The default, so envelopes written before 0038 stay valid.
    #[default]
    Turn,
    /// The rows of one non-turn transaction — a sign-in, a setting, a share, an archive.
    /// `conversation_id` may be carried but is informational: never checked against the lease.
    Change,
    /// No rows: a command to delete every row of the scope `(tenant, conversation_id?)` across
    /// every table, its leases and its `replicated_turns`, drop the blob bytes nothing references
    /// any more, and keep a tombstone so a later envelope for an erased conversation is `invalid`.
    Erase,
}

/// The replication unit (ADR 0027): everything one transaction wrote — a turn under the lease
/// it wrote under, a change, or an erase command (ADR 0033).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TurnEnvelope {
    pub turn_id: String,
    #[serde(default)]
    pub kind: EnvelopeKind,
    pub tenant: String,
    /// `None` is a **conversation-less envelope** (ADR 0032): rows that belong to no
    /// conversation — users, settings, blob metadata — which have no lease to check against.
    #[serde(default)]
    pub conversation_id: Option<String>,
    /// The appending instance — the lease's owner, or the turn is refused.
    pub instance_id: String,
    /// The generation the sender holds the conversation's lease under. **0 is the pre-lease
    /// generation** (ADR 0032): accepted while no lease row exists for the conversation —
    /// a backfill, or a drain that has not taken a lease yet — and refused once any instance
    /// has taken one.
    pub lease_generation: i64,
    /// The outbox sequence the turn left the instance under, when it has one; recorded on the
    /// lease as `last_replicated_seq` so a handover can tell how far the previous owner got.
    #[serde(default)]
    pub seq: Option<i64>,
    #[serde(default)]
    pub rows: Vec<RowWrite>,
    /// Blobs the turn references, as `blob://<sha256>` refs. Their bytes travel ahead of the
    /// turn (ADR 0031): the route refuses the envelope with `blobs_missing` until every one
    /// is present in the [`BlobStore`], so an acknowledged turn is a complete one.
    #[serde(default)]
    pub blob_refs: Vec<String>,
}

/// A row as a range read returns it: the key in wire form, the value, and the turn that wrote it.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RowRead {
    pub key: Vec<Value>,
    pub value: Value,
    pub turn_id: String,
}

/// One page of a range read. `next` is the last key returned when more rows follow — feed it back
/// as `after` — and absent on the final page.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Page {
    pub rows: Vec<RowRead>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub next: Option<Vec<Value>>,
}

/// What applying one turn came to. Every variant is a *result*, not an error: the batch route
/// reports each turn's own outcome and proceeds with the rest (ADR 0030).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ApplyOutcome {
    /// Applied and committed. `dropped_blobs` are the digests an `erase` left unreferenced — the
    /// route removes their bytes once the record has committed, as it does for a deleted
    /// `core/blobs` row.
    Applied { dropped_blobs: Vec<String> },
    /// The turn id was already acknowledged — at-least-once delivery retrying. Acked as a no-op.
    Duplicate,
    /// The envelope's lease is not the current one: another instance owns the conversation now,
    /// or the generation moved on. The owner is reported so the sender can stop trying.
    StaleLease { owner_instance: Option<String>, lease_generation: Option<i64> },
    /// A row named a table this project never registered, or a key that does not fit its shape —
    /// or the envelope names a conversation an `erase` tombstoned (ADR 0033): dropped and
    /// logged by the sender, never a resurrection.
    Invalid(String),
}

/// What a lease request came to.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum LeaseOutcome {
    /// The caller holds the lease under this generation until this unix second.
    Granted { lease_generation: i64, lease_until: i64 },
    /// Another instance holds it, and its lease has not expired.
    Held { owner_instance: String, lease_until: i64 },
}

/// The engine seam. One implementation today ([`sqlite::SqliteStore`]); an instance never learns
/// which. Methods are synchronous and blocking — the route layer moves them off the runtime — so
/// an engine is free to be a plain embedded database.
pub trait AggregateStore: Send + Sync {
    /// Create (idempotently) every table a project's instance declares. A table already known
    /// under a *different* key shape is refused: the record is not silently retyped.
    fn ensure_tables(&self, project: &str, tables: &[TableSchema]) -> Result<()>;

    /// Every project this record holds something for, whether or not the launcher still has it
    /// registered. Deleting a registration removes the *project*, not what its users said: the
    /// record outlives it, and a reader that enumerated only the registry could never reach it.
    fn projects(&self) -> Result<Vec<String>>;

    /// Acquire or renew the conversation lease for `instance` (ADR 0027): free or expired →
    /// granted under a new generation; already the caller's → renewed under the same one;
    /// someone else's and live → held.
    fn acquire_lease(
        &self,
        project: &str,
        tenant: &str,
        conversation_id: &str,
        instance: &str,
        ttl_s: u64,
    ) -> Result<LeaseOutcome>;

    /// Give a lease up early — the previous owner "has finished replicating" in 0032's words — so
    /// the next claimant need not wait out the TTL. A lease the caller does not own is left alone.
    fn release_lease(
        &self,
        project: &str,
        tenant: &str,
        conversation_id: &str,
        instance: &str,
    ) -> Result<()>;

    /// The one-transaction rule: generation check, every row, the idempotency record.
    fn apply_turn(&self, project: &str, turn: &TurnEnvelope) -> Result<ApplyOutcome>;

    /// The generic read: rows of one table whose key starts with `prefix`, in key order, starting
    /// strictly after `after`, at most `limit`. Mirrors redb's prefix scan so every module's store
    /// gains aggregate fallback with no per-module route.
    fn read_range(
        &self,
        project: &str,
        module: &str,
        table: &str,
        prefix: &[Value],
        after: Option<&[Value]>,
        limit: usize,
    ) -> Result<Page>;
}

// ---------------------------------------------------------------------------------------------
// Handing the aggregate to an instance.
// ---------------------------------------------------------------------------------------------

/// What a provider puts in an instance's environment so it can find and call the aggregate: the
/// launcher URL reachable *from the instance*, and a project-scoped token.
#[derive(Clone)]
pub struct AggregateHandoff {
    pub url: String,
    identity: Arc<LauncherIdentity>,
}

impl AggregateHandoff {
    pub fn new(url: String, identity: Arc<LauncherIdentity>) -> Self {
        Self { url, identity }
    }

    /// The two variables, applied after every other env source like the rest of the launcher's
    /// facts about a deployment.
    pub fn env_for(&self, project: &str) -> [(&'static str, String); 2] {
        [
            (brand::ENV_AGGREGATE_URL, self.url.clone()),
            (brand::ENV_AGGREGATE_TOKEN, self.identity.mint_aggregate(project)),
        ]
    }
}

// ---------------------------------------------------------------------------------------------
// Routes.
// ---------------------------------------------------------------------------------------------

/// The running aggregate, as the server holds it: the record, the bytes beside it, and the key
/// that says who may call.
#[derive(Clone)]
pub struct AggregateService {
    store: Arc<dyn AggregateStore>,
    blobs: Arc<dyn BlobStore>,
    identity: Arc<LauncherIdentity>,
    /// The largest body `PUT /blobs` accepts; an instance's own upload limit should sit below it.
    max_blob_bytes: usize,
}

/// The project a verified token names, attached to the request for the handlers.
#[derive(Clone, Debug)]
struct Caller {
    project: String,
}

#[derive(Serialize)]
struct ErrorEnvelope<'a> {
    error: ErrorBody<'a>,
}

#[derive(Serialize)]
struct ErrorBody<'a> {
    code: &'a str,
    message: String,
}

fn error(status: StatusCode, code: &str, message: impl Into<String>) -> Response {
    (status, Json(ErrorEnvelope { error: ErrorBody { code, message: message.into() } }))
        .into_response()
}

fn internal(err: anyhow::Error) -> Response {
    tracing::error!("aggregate: {err:#}");
    error(StatusCode::INTERNAL_SERVER_ERROR, "aggregate_error", format!("{err:#}"))
}

impl AggregateService {
    pub fn new(
        store: Arc<dyn AggregateStore>,
        blobs: Arc<dyn BlobStore>,
        identity: Arc<LauncherIdentity>,
        max_blob_bytes: usize,
    ) -> Self {
        Self { store, blobs, identity, max_blob_bytes }
    }

    /// Every route under [`ROUTE_PREFIX`], behind the bearer check. Mounted on the launcher
    /// *before* the `/{agent}` proxy routes, and outside the operator console's auth: an instance
    /// is not an administrator, and the console's edge never sees these calls.
    pub fn router<S: Clone + Send + Sync + 'static>(self) -> Router<S> {
        let routes = Router::new()
            .route("/schema", put(register_schema))
            .route("/leases", post(acquire_lease).delete(release_lease))
            .route("/turns", post(apply_turns))
            .route("/rows", get(read_rows))
            .route(
                "/blobs/{tenant}/{digest}",
                put(put_blob).get(get_blob).layer(DefaultBodyLimit::max(self.max_blob_bytes)),
            )
            .route_layer(middleware::from_fn_with_state(self.clone(), require_instance))
            .with_state(self);
        Router::new().nest(ROUTE_PREFIX, routes)
    }

    async fn blocking<T: Send + 'static>(
        &self,
        f: impl FnOnce(&dyn AggregateStore) -> Result<T> + Send + 'static,
    ) -> Result<T> {
        let store = self.store.clone();
        tokio::task::spawn_blocking(move || f(store.as_ref())).await?
    }

    async fn blocking_blobs<T: Send + 'static>(
        &self,
        f: impl FnOnce(&dyn BlobStore) -> Result<T> + Send + 'static,
    ) -> Result<T> {
        let blobs = self.blobs.clone();
        tokio::task::spawn_blocking(move || f(blobs.as_ref())).await?
    }
}

/// `Authorization: Bearer <token>`, the token one the launcher minted for a project. Fail-closed
/// on anything else; the project it names travels to the handler as [`Caller`].
async fn require_instance(
    State(service): State<AggregateService>,
    mut request: Request<Body>,
    next: Next,
) -> Response {
    let token = request
        .headers()
        .get(header::AUTHORIZATION)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.strip_prefix("Bearer "))
        .map(str::trim);
    match token.and_then(|token| service.identity.verify_aggregate(token)) {
        Some(project) => {
            request.extensions_mut().insert(Caller { project });
            next.run(request).await
        }
        None => error(
            StatusCode::UNAUTHORIZED,
            "unauthorized",
            "the aggregate accepts only a project token minted by this launcher",
        ),
    }
}

#[derive(Deserialize)]
struct SchemaBody {
    tables: Vec<TableSchema>,
}

/// `PUT /ragbits/aggregate/schema` — idempotent; an instance sends every replicating `TableSpec`
/// of every module it loads, at boot and again whenever it likes.
async fn register_schema(
    State(service): State<AggregateService>,
    axum::Extension(who): axum::Extension<Caller>,
    Json(body): Json<SchemaBody>,
) -> Response {
    let project = who.project;
    for table in &body.tables {
        if let Err(err) = table.validate() {
            return error(StatusCode::BAD_REQUEST, "invalid_schema", format!("{err:#}"));
        }
    }
    match service.blocking(move |store| store.ensure_tables(&project, &body.tables)).await {
        Ok(()) => StatusCode::NO_CONTENT.into_response(),
        Err(err) => match err.downcast_ref::<SchemaConflict>() {
            Some(conflict) => error(StatusCode::CONFLICT, "schema_conflict", conflict.to_string()),
            None => internal(err),
        },
    }
}

/// An engine raises this when a table is re-registered under a different key shape; the route
/// turns it into `409 schema_conflict` rather than a server error.
#[derive(Debug)]
pub struct SchemaConflict {
    pub table: String,
    pub known: Vec<KeyColumn>,
    pub offered: Vec<KeyColumn>,
}

impl std::fmt::Display for SchemaConflict {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let shape = |key: &[KeyColumn]| {
            key.iter().map(|c| format!("{}:{:?}", c.name, c.kind)).collect::<Vec<_>>().join(", ")
        };
        write!(
            f,
            "{} is already known with key ({}); offered ({})",
            self.table,
            shape(&self.known),
            shape(&self.offered)
        )
    }
}

impl std::error::Error for SchemaConflict {}

#[derive(Deserialize)]
struct LeaseBody {
    tenant: String,
    conversation_id: String,
    instance_id: String,
    #[serde(default)]
    ttl_s: Option<u64>,
}

#[derive(Serialize)]
#[serde(untagged)]
enum LeaseResponse {
    Granted { granted: bool, lease_generation: i64, lease_until: i64 },
    Held { granted: bool, owner_instance: String, lease_until: i64 },
}

/// `POST /ragbits/aggregate/leases` — `200` with the generation when granted or renewed,
/// `409` naming the owner when held.
async fn acquire_lease(
    State(service): State<AggregateService>,
    axum::Extension(who): axum::Extension<Caller>,
    Json(body): Json<LeaseBody>,
) -> Response {
    let project = who.project;
    let ttl = body.ttl_s.unwrap_or(DEFAULT_LEASE_TTL_S).clamp(1, 3600);
    let outcome = service
        .blocking(move |store| {
            store.acquire_lease(
                &project,
                &body.tenant,
                &body.conversation_id,
                &body.instance_id,
                ttl,
            )
        })
        .await;
    match outcome {
        Ok(LeaseOutcome::Granted { lease_generation, lease_until }) => {
            Json(LeaseResponse::Granted { granted: true, lease_generation, lease_until })
                .into_response()
        }
        Ok(LeaseOutcome::Held { owner_instance, lease_until }) => (
            StatusCode::CONFLICT,
            Json(LeaseResponse::Held { granted: false, owner_instance, lease_until }),
        )
            .into_response(),
        Err(err) => internal(err),
    }
}

/// `DELETE /ragbits/aggregate/leases` — always `204`; releasing a lease one does not hold is a no-op.
async fn release_lease(
    State(service): State<AggregateService>,
    axum::Extension(who): axum::Extension<Caller>,
    Json(body): Json<LeaseBody>,
) -> Response {
    let project = who.project;
    match service
        .blocking(move |store| {
            store.release_lease(&project, &body.tenant, &body.conversation_id, &body.instance_id)
        })
        .await
    {
        Ok(()) => StatusCode::NO_CONTENT.into_response(),
        Err(err) => internal(err),
    }
}

#[derive(Deserialize)]
struct TurnsBody {
    turns: Vec<TurnEnvelope>,
}

#[derive(Serialize)]
struct TurnResult {
    turn_id: String,
    /// `applied` | `duplicate` | `stale_lease` | `blobs_missing` | `invalid` | `error`. The
    /// first two are acknowledgements — the sender deletes the outbox row. `stale_lease` is
    /// final for this sender. `blobs_missing` names the refs the sender must PUT before it
    /// resends (ADR 0031); nothing was written. `invalid` is dropped and logged by the
    /// sender, as ADR 0027 prescribes. `error` is the launcher's fault; the sender retries.
    status: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    missing: Option<Vec<String>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    owner_instance: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    lease_generation: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    message: Option<String>,
}

#[derive(Serialize)]
struct TurnsResponse {
    results: Vec<TurnResult>,
}

/// `POST /ragbits/aggregate/turns` — a batch of envelopes (ADR 0030), each applied in its own
/// transaction and reported on its own; one bad turn never blocks the batch.
async fn apply_turns(
    State(service): State<AggregateService>,
    axum::Extension(who): axum::Extension<Caller>,
    Json(body): Json<TurnsBody>,
) -> Response {
    let mut results = Vec::with_capacity(body.turns.len());
    for turn in body.turns {
        let project = who.project.clone();
        let mut out = TurnResult {
            turn_id: turn.turn_id.clone(),
            status: "error",
            owner_instance: None,
            lease_generation: None,
            missing: None,
            message: None,
        };
        // The bytes gate, before the record is touched: every ref the turn carries must already
        // be present, or the turn waits for the sender to upload them and come back.
        let gate = match blob_gate(&service, &project, &turn).await {
            Ok(gate) => gate,
            Err(err) => {
                tracing::error!(project = %who.project, turn = %out.turn_id, "blob check failed: {err:#}");
                out.message = Some(format!("{err:#}"));
                results.push(out);
                continue;
            }
        };
        match gate {
            BlobGate::Ready => {}
            BlobGate::Missing(missing) => {
                out.status = "blobs_missing";
                out.missing = Some(missing);
                results.push(out);
                continue;
            }
            BlobGate::Malformed(reference) => {
                out.status = "invalid";
                out.message =
                    Some(format!("blob_refs: {reference:?} is not a blob://<sha256> ref"));
                results.push(out);
                continue;
            }
        }
        let mut erased = erased_blobs(&turn);
        let tenant = turn.tenant.clone();
        let result = service.blocking(move |store| store.apply_turn(&project, &turn)).await;
        match result {
            Ok(ApplyOutcome::Applied { dropped_blobs }) => {
                out.status = "applied";
                // A deleted `core/blobs` row is a retention erase (ADR 0031: blob GC in the
                // aggregate follows the rows, as it does locally), and an `erase` envelope
                // reports what it left unreferenced (ADR 0033). The bytes go once the record
                // has committed; a failure here leaves an orphan file, never a dangling row.
                erased.extend(dropped_blobs);
                for digest in erased {
                    let (project, tenant, digest_owned) =
                        (who.project.clone(), tenant.clone(), digest.clone());
                    if let Err(err) = service
                        .blocking_blobs(move |blobs| blobs.delete(&project, &tenant, &digest_owned))
                        .await
                    {
                        tracing::warn!(project = %who.project, %digest, "erased blob not removed: {err:#}");
                    }
                }
            }
            Ok(ApplyOutcome::Duplicate) => out.status = "duplicate",
            Ok(ApplyOutcome::StaleLease { owner_instance, lease_generation }) => {
                out.status = "stale_lease";
                out.owner_instance = owner_instance;
                out.lease_generation = lease_generation;
            }
            Ok(ApplyOutcome::Invalid(message)) => {
                out.status = "invalid";
                out.message = Some(message);
            }
            Err(err) => {
                tracing::error!(project = %who.project, turn = %out.turn_id, "apply failed: {err:#}");
                out.message = Some(format!("{err:#}"));
            }
        }
        results.push(out);
    }
    Json(TurnsResponse { results }).into_response()
}

#[derive(Deserialize)]
struct RowsQuery {
    module: String,
    table: String,
    /// JSON array of leading key components.
    #[serde(default)]
    key_prefix: Option<String>,
    /// JSON array: the full key to resume strictly after (a previous page's `next`).
    #[serde(default)]
    after: Option<String>,
    #[serde(default)]
    limit: Option<usize>,
}

fn parse_key(name: &str, raw: Option<&str>) -> Result<Option<Vec<Value>>, String> {
    match raw {
        None | Some("") => Ok(None),
        Some(raw) => match serde_json::from_str::<Value>(raw) {
            Ok(Value::Array(items)) => Ok(Some(items)),
            _ => Err(format!("{name} must be a JSON array")),
        },
    }
}

/// `GET /ragbits/aggregate/rows?module=&table=&key_prefix=[…]&after=[…]&limit=` — the generic
/// range read, `(module, table, key_prefix, after)` as ADR 0031 names it.
async fn read_rows(
    State(service): State<AggregateService>,
    axum::Extension(who): axum::Extension<Caller>,
    Query(query): Query<RowsQuery>,
) -> Response {
    let prefix = match parse_key("key_prefix", query.key_prefix.as_deref()) {
        Ok(prefix) => prefix.unwrap_or_default(),
        Err(message) => return error(StatusCode::BAD_REQUEST, "invalid_key", message),
    };
    let after = match parse_key("after", query.after.as_deref()) {
        Ok(after) => after,
        Err(message) => return error(StatusCode::BAD_REQUEST, "invalid_key", message),
    };
    let limit = query.limit.unwrap_or(MAX_PAGE).clamp(1, MAX_PAGE);
    let project = who.project;
    match service
        .blocking(move |store| {
            store.read_range(
                &project,
                &query.module,
                &query.table,
                &prefix,
                after.as_deref(),
                limit,
            )
        })
        .await
    {
        Ok(page) => Json(page).into_response(),
        Err(err) => match err.downcast_ref::<ReadRefused>() {
            Some(refused) => error(StatusCode::BAD_REQUEST, "invalid_read", refused.0.clone()),
            None => internal(err),
        },
    }
}

/// An engine raises this for a read the caller got wrong — an unknown table, a prefix longer than
/// the key, a component of the wrong kind — so the route answers `400`, not `500`.
#[derive(Debug)]
pub struct ReadRefused(pub String);

impl std::fmt::Display for ReadRefused {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for ReadRefused {}

/// Keep the per-table schema lookup shared between engines: `"<module>/<table>"` as the envelope
/// names it, to the registered shape.
pub type SchemaIndex = BTreeMap<String, TableSchema>;

// ---------------------------------------------------------------------------------------------
// Blobs: the bytes beside the record (ADR 0031).
// ---------------------------------------------------------------------------------------------

enum BlobGate {
    Ready,
    Missing(Vec<String>),
    Malformed(String),
}

/// Which of a turn's `blob_refs` are not yet present. Reported in the refs' own form so the
/// sender can match them against its outbox row without re-deriving anything.
async fn blob_gate(
    service: &AggregateService,
    project: &str,
    turn: &TurnEnvelope,
) -> Result<BlobGate> {
    if turn.blob_refs.is_empty() {
        return Ok(BlobGate::Ready);
    }
    let mut digests = Vec::with_capacity(turn.blob_refs.len());
    for reference in &turn.blob_refs {
        match blobs::digest_of(reference) {
            Some(digest) => digests.push(digest),
            None => return Ok(BlobGate::Malformed(reference.clone())),
        }
    }
    let (project, tenant) = (project.to_string(), turn.tenant.clone());
    let missing =
        service.blocking_blobs(move |blobs| blobs.missing(&project, &tenant, &digests)).await?;
    if missing.is_empty() {
        Ok(BlobGate::Ready)
    } else {
        Ok(BlobGate::Missing(
            missing.into_iter().map(|digest| format!("{}{digest}", blobs::REF_SCHEME)).collect(),
        ))
    }
}

/// The digests of every `core/blobs` row a turn deletes — keyed `(tenant, blob_ref)`, so the
/// ref is the second key component.
fn erased_blobs(turn: &TurnEnvelope) -> Vec<String> {
    turn.rows
        .iter()
        .filter(|row| row.table == "core/blobs" && row.value.is_none())
        .filter_map(|row| row.key.get(1).and_then(Value::as_str))
        .filter_map(blobs::digest_of)
        .collect()
}

/// `PUT /ragbits/aggregate/blobs/{tenant}/{digest}` — the body is the bytes, `Content-Type` the
/// media type. Idempotent and content-addressed: a repeat is a 204 like the first, a body that
/// does not hash to its name is a 422, and nothing is ever overwritten.
async fn put_blob(
    State(service): State<AggregateService>,
    axum::Extension(who): axum::Extension<Caller>,
    Path((tenant, reference)): Path<(String, String)>,
    headers: axum::http::HeaderMap,
    body: Bytes,
) -> Response {
    let Some(digest) = blobs::digest_of(&reference) else {
        return error(
            StatusCode::BAD_REQUEST,
            "invalid_blob_ref",
            "expected a 64-hex sha256 digest",
        );
    };
    let media_type = headers
        .get(header::CONTENT_TYPE)
        .and_then(|value| value.to_str().ok())
        .unwrap_or("application/octet-stream")
        .to_string();
    let project = who.project.clone();
    let result = service
        .blocking_blobs(move |blobs| blobs.put(&project, &tenant, &digest, &media_type, &body))
        .await;
    match result {
        Ok(PutOutcome::Stored) | Ok(PutOutcome::AlreadyPresent) => {
            StatusCode::NO_CONTENT.into_response()
        }
        Err(err) => match err.downcast_ref::<PutRefused>() {
            Some(refused) => {
                error(StatusCode::UNPROCESSABLE_ENTITY, "digest_mismatch", refused.to_string())
            }
            None => internal(err),
        },
    }
}

/// `GET /ragbits/aggregate/blobs/{tenant}/{digest}` — the bytes under their declared media type;
/// what a local-first read falls back to once the local `core/blobs` row is gone.
async fn get_blob(
    State(service): State<AggregateService>,
    axum::Extension(who): axum::Extension<Caller>,
    Path((tenant, reference)): Path<(String, String)>,
) -> Response {
    let Some(digest) = blobs::digest_of(&reference) else {
        return error(
            StatusCode::BAD_REQUEST,
            "invalid_blob_ref",
            "expected a 64-hex sha256 digest",
        );
    };
    let project = who.project.clone();
    match service.blocking_blobs(move |blobs| blobs.get(&project, &tenant, &digest)).await {
        Ok(Some(blob)) => (
            StatusCode::OK,
            [
                (header::CONTENT_TYPE, blob.media_type),
                (header::CACHE_CONTROL, "immutable".to_string()),
            ],
            blob.bytes,
        )
            .into_response(),
        Ok(None) => error(StatusCode::NOT_FOUND, "blob_not_found", "no such blob for this tenant"),
        Err(err) => internal(err),
    }
}
