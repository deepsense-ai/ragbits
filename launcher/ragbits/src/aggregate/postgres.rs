//! The Postgres engine behind [`AggregateStore`] — the swap ADR 0031 deferred and the seam was
//! shaped for. Same record, same one-transaction rule as [`super::sqlite::SqliteStore`], held in
//! an external database instead of a file, which turns the launcher's volume into scratch space:
//! the per-instance redb files are local-first caches of this record already (ADR 0027), and with
//! the record itself off-volume a pod restart on empty storage loses nothing but warm caches and
//! blob bytes.
//!
//! Generated tables are exactly the SQLite shapes with Postgres types: a leading `project TEXT`,
//! one `TEXT` / `BIGINT` / `BYTEA` column per key column, a JSON `value` kept as `TEXT` (the
//! faithful byte-for-byte mirror — `jsonb` would reorder keys and reject `\u0000`; analytics can
//! cast), and the writing `turn_id`; primary key `(project, key…)`, so a prefix scan is an index
//! walk and `ORDER BY` the key columns is key order.
//!
//! Access is one connection behind a mutex, reopened when it drops — an RDS failover or an idle
//! timeout must not wedge the launcher. The launcher is single-process by decision, so the mutex
//! is the whole intra-process concurrency story; each transaction additionally takes a
//! `pg_advisory_xact_lock` on its `(project, tenant, conversation)` scope, so even a second
//! launcher pointed at the same database (a future this engine exists for) serializes correctly
//! rather than corrupting lease arithmetic.
//!
//! TLS mirrors libpq's promise, not a browser's: `sslmode=disable` is plaintext, anything else
//! encrypts **without verifying the peer** — RDS certificates chain to Amazon's private RDS CA,
//! which no standard root store holds, and `sslmode=require` never verified under libpq either.
//! Wire a CA bundle through when a deployment needs `verify-full`; this engine refuses those
//! modes rather than pretending.

use std::str::FromStr;
use std::sync::Mutex;
use std::time::{SystemTime, UNIX_EPOCH};

use anyhow::{anyhow, bail, Context, Result};
use base64::engine::general_purpose::URL_SAFE_NO_PAD as B64;
use base64::Engine;
use postgres::error::SqlState;
use postgres::types::ToSql;
use postgres::{Client, Config as PgConfig, NoTls, Transaction};
use serde_json::Value;

use super::{
    AggregateStore, ApplyOutcome, EnvelopeKind, KeyColumn, KeyKind, LeaseOutcome, Page,
    ReadRefused, RowRead, SchemaConflict, SchemaIndex, TableSchema, TurnEnvelope,
    PRE_LEASE_GENERATION,
};

pub struct PostgresStore {
    config: PgConfig,
    conn: Mutex<Option<Client>>,
    /// Every registered table, all projects: keyed `"<project>\u{0}<module>/<table>"`.
    schemas: Mutex<SchemaIndex>,
}

const BOOTSTRAP: &str = r#"
CREATE TABLE IF NOT EXISTS aggregate_tables (
    project  TEXT NOT NULL,
    module   TEXT NOT NULL,
    tbl      TEXT NOT NULL,
    key_json TEXT NOT NULL,
    PRIMARY KEY (project, module, tbl)
);
CREATE TABLE IF NOT EXISTS conversation_leases (
    project             TEXT NOT NULL,
    tenant              TEXT NOT NULL,
    conversation_id     TEXT NOT NULL,
    owner_instance      TEXT NOT NULL,
    lease_generation    BIGINT NOT NULL,
    lease_until         BIGINT NOT NULL,
    last_replicated_seq BIGINT,
    PRIMARY KEY (project, tenant, conversation_id)
);
CREATE TABLE IF NOT EXISTS replicated_turns (
    project         TEXT NOT NULL,
    tenant          TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    turn_id         TEXT NOT NULL,
    instance_id     TEXT NOT NULL,
    applied_at      BIGINT NOT NULL,
    kind            TEXT NOT NULL DEFAULT 'turn',
    PRIMARY KEY (project, tenant, conversation_id, turn_id)
);
"#;

fn kind_name(kind: EnvelopeKind) -> &'static str {
    match kind {
        EnvelopeKind::Turn => "turn",
        EnvelopeKind::Change => "change",
        EnvelopeKind::Erase => "erase",
    }
}

/// The SQL expression that yields a row's `tenant` / `tenant_id` / `conversation_id`: the key
/// column of that name when the table has one, else the same field read out of the JSON value —
/// the derivation ADR 0032's backfill uses, so an erase reaches a row however it is keyed.
fn scope_expr(schema: &TableSchema, names: &[&str]) -> String {
    for name in names {
        if schema.key.iter().any(|c| c.name == *name) {
            return quoted(name);
        }
    }
    // `::json`, not `::jsonb`: the jsonb cast rejects a `\u0000` escape anywhere in the
    // document — the very bytes `value` stays TEXT to preserve — and would fail every erase
    // touching such a row. json only balks if the extracted scope field itself holds a NUL.
    let reads: Vec<String> =
        names.iter().map(|name| format!("(value::json ->> '{name}')")).collect();
    if reads.len() == 1 {
        return reads.into_iter().next().unwrap();
    }
    format!("COALESCE({})", reads.join(", "))
}

const TENANT_NAMES: [&str; 2] = ["tenant", "tenant_id"];
const CONVERSATION_NAMES: [&str; 1] = ["conversation_id"];

fn now() -> i64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs() as i64).unwrap_or(0)
}

fn index_key(project: &str, module: &str, table: &str) -> String {
    format!("{project}\u{0}{module}/{table}")
}

fn sql_type(kind: KeyKind) -> &'static str {
    match kind {
        KeyKind::Str => "TEXT",
        KeyKind::Int => "BIGINT",
        KeyKind::Bytes => "BYTEA",
    }
}

/// One wire key component into its typed parameter, refusing a mismatch rather than coercing:
/// a string where an int belongs is a client bug worth surfacing, not a row to store.
fn to_param(column: &KeyColumn, value: &Value) -> Result<Box<dyn ToSql + Sync>> {
    match (column.kind, value) {
        (KeyKind::Str, Value::String(s)) => Ok(Box::new(s.clone())),
        (KeyKind::Int, Value::Number(n)) if n.is_i64() => Ok(Box::new(n.as_i64().unwrap())),
        (KeyKind::Bytes, Value::String(s)) => Ok(Box::new(
            B64.decode(s)
                .with_context(|| format!("key column {} is not base64url", column.name))?,
        )),
        _ => bail!("key column {} expects {:?}, got {value}", column.name, column.kind),
    }
}

fn from_row(column: &KeyColumn, row: &postgres::Row, at: usize) -> Result<Value> {
    Ok(match column.kind {
        KeyKind::Str => Value::String(row.try_get::<_, String>(at)?),
        KeyKind::Int => Value::from(row.try_get::<_, i64>(at)?),
        KeyKind::Bytes => Value::String(B64.encode(row.try_get::<_, Vec<u8>>(at)?)),
    })
}

fn quoted(name: &str) -> String {
    format!("\"{name}\"")
}

fn params(bound: &[Box<dyn ToSql + Sync>]) -> Vec<&(dyn ToSql + Sync)> {
    bound.iter().map(|p| p.as_ref() as &(dyn ToSql + Sync)).collect()
}

/// The advisory scope every transaction serializes on: one conversation of one tenant of one
/// project, the empty conversation standing for that tenant's conversation-less envelopes.
fn scope_lock(
    txn: &mut Transaction<'_>,
    project: &str,
    tenant: &str,
    conversation: &str,
) -> Result<()> {
    // U+0001 as the joiner, not NUL: Postgres TEXT refuses a zero byte. No identifier here may
    // contain it, so the composite stays injective enough for a lock key.
    let key = format!("{project}\u{1}{tenant}\u{1}{conversation}");
    txn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", &[&key])?;
    Ok(())
}

/// TLS as the module doc promises: plaintext for `disable`, encrypted-unverified otherwise.
mod tls {
    use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
    use rustls::crypto::CryptoProvider;
    use rustls::pki_types::{CertificateDer, ServerName, UnixTime};
    use rustls::{DigitallySignedStruct, SignatureScheme};

    /// Encrypt, do not authenticate: libpq's `sslmode=require`. The aggregate's threat model is
    /// a credential on the wire, not an in-VPC man-in-the-middle holding Amazon's RDS CA key.
    #[derive(Debug)]
    struct EncryptOnly(CryptoProvider);

    impl ServerCertVerifier for EncryptOnly {
        fn verify_server_cert(
            &self,
            _end_entity: &CertificateDer<'_>,
            _intermediates: &[CertificateDer<'_>],
            _server_name: &ServerName<'_>,
            _ocsp: &[u8],
            _now: UnixTime,
        ) -> Result<ServerCertVerified, rustls::Error> {
            Ok(ServerCertVerified::assertion())
        }

        fn verify_tls12_signature(
            &self,
            message: &[u8],
            cert: &CertificateDer<'_>,
            dss: &DigitallySignedStruct,
        ) -> Result<HandshakeSignatureValid, rustls::Error> {
            rustls::crypto::verify_tls12_signature(
                message,
                cert,
                dss,
                &self.0.signature_verification_algorithms,
            )
        }

        fn verify_tls13_signature(
            &self,
            message: &[u8],
            cert: &CertificateDer<'_>,
            dss: &DigitallySignedStruct,
        ) -> Result<HandshakeSignatureValid, rustls::Error> {
            rustls::crypto::verify_tls13_signature(
                message,
                cert,
                dss,
                &self.0.signature_verification_algorithms,
            )
        }

        fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
            self.0.signature_verification_algorithms.supported_schemes()
        }
    }

    pub fn connector() -> tokio_postgres_rustls::MakeRustlsConnect {
        let provider = rustls::crypto::ring::default_provider();
        let config = rustls::ClientConfig::builder_with_provider(provider.clone().into())
            .with_safe_default_protocol_versions()
            .expect("ring provider supports the default protocol versions")
            .dangerous()
            .with_custom_certificate_verifier(std::sync::Arc::new(EncryptOnly(provider)))
            .with_no_client_auth();
        tokio_postgres_rustls::MakeRustlsConnect::new(config)
    }
}

impl PostgresStore {
    pub fn open(dsn: &str) -> Result<Self> {
        let config = PgConfig::from_str(dsn).context("parsing the aggregate Postgres DSN")?;
        match config.get_ssl_mode() {
            postgres::config::SslMode::Disable
            | postgres::config::SslMode::Prefer
            | postgres::config::SslMode::Require => {}
            other => bail!(
                "[aggregate] sslmode {other:?} is not supported: this engine encrypts without \
                 verification (libpq's require); use disable, prefer, or require"
            ),
        }
        let mut client = Self::connect_creating(&config)?;
        client.batch_execute(BOOTSTRAP).context("bootstrapping the aggregate tables")?;
        // A database bootstrapped before ADR 0033 lacks the `kind` column.
        client.batch_execute(
            "ALTER TABLE replicated_turns ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'turn'",
        )?;
        let schemas = Self::load_schemas(&mut client)?;
        Ok(Self { config, conn: Mutex::new(Some(client)), schemas: Mutex::new(schemas) })
    }

    fn connect(config: &PgConfig) -> Result<Client, postgres::Error> {
        match config.get_ssl_mode() {
            postgres::config::SslMode::Disable => config.connect(NoTls),
            _ => config.connect(tls::connector()),
        }
    }

    /// First connection: a DSN naming a database that does not exist yet creates it through the
    /// server's maintenance database, so pointing a fresh deployment at a fresh cluster is one
    /// values change, not a runbook. Refused politely when the role lacks CREATEDB.
    fn connect_creating(config: &PgConfig) -> Result<Client> {
        match Self::connect(config) {
            Ok(client) => Ok(client),
            Err(err) if err.code() == Some(&SqlState::UNDEFINED_DATABASE) => {
                // A DSN with no dbname is resolved by the server to the role name — create
                // that database, not an arbitrary one the reconnect would never look at.
                let dbname = match config.get_dbname().or_else(|| config.get_user()) {
                    Some(name) => name.to_string(),
                    None => bail!(
                        "database does not exist and the DSN names neither a dbname nor a user \
                         to derive one from"
                    ),
                };
                if !dbname.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_') {
                    bail!(
                        "database {dbname:?} does not exist and its name cannot be created safely"
                    );
                }
                let mut admin = config.clone();
                admin.dbname("postgres");
                let mut client = Self::connect(&admin)
                    .context("connecting to the maintenance database to create the aggregate's")?;
                match client.batch_execute(&format!("CREATE DATABASE \"{dbname}\"")) {
                    Ok(()) => {}
                    // Two launchers racing the same first boot: the loser's error is fine.
                    Err(e) if e.code() == Some(&SqlState::DUPLICATE_DATABASE) => {}
                    Err(e) => return Err(anyhow!(e).context(format!("creating database {dbname}"))),
                }
                tracing::info!(%dbname, "aggregate database created");
                Ok(Self::connect(config)?)
            }
            Err(err) => Err(anyhow!(err).context("connecting to the aggregate Postgres")),
        }
    }

    fn load_schemas(client: &mut Client) -> Result<SchemaIndex> {
        let mut index = SchemaIndex::new();
        for row in
            client.query("SELECT project, module, tbl, key_json FROM aggregate_tables", &[])?
        {
            let (project, module, table, key_json): (String, String, String, String) =
                (row.get(0), row.get(1), row.get(2), row.get(3));
            let key: Vec<KeyColumn> = serde_json::from_str(&key_json)
                .with_context(|| format!("aggregate_tables row {project}/{module}/{table}"))?;
            index.insert(index_key(&project, &module, &table), TableSchema { module, table, key });
        }
        Ok(index)
    }

    fn schema(&self, project: &str, module: &str, table: &str) -> Option<TableSchema> {
        self.schemas.lock().unwrap().get(&index_key(project, module, table)).cloned()
    }

    /// Every table registered for one project.
    fn project_schemas(&self, project: &str) -> Vec<TableSchema> {
        let prefix = format!("{project}\u{0}");
        self.schemas
            .lock()
            .unwrap()
            .iter()
            .filter(|(key, _)| key.starts_with(&prefix))
            .map(|(_, schema)| schema.clone())
            .collect()
    }

    /// Run `f` on the live connection, reopening it once if it has dropped — an Aurora failover
    /// or an idle disconnect surfaces as one failed call, not a wedged launcher. A failure on a
    /// connection that is still open is the caller's error and propagates untouched.
    fn with_client<T>(&self, f: impl Fn(&mut Client) -> Result<T>) -> Result<T> {
        // A poisoned lock means a panic mid-call; the transaction it held rolled back when the
        // guard dropped, so the connection (or its replacement) is consistent — carry on.
        let mut guard = self.conn.lock().unwrap_or_else(|poison| poison.into_inner());
        if guard.as_ref().is_none_or(|client| client.is_closed()) {
            *guard = Some(Self::connect(&self.config).context("reconnecting to the aggregate")?);
        }
        let client = guard.as_mut().unwrap();
        match f(client) {
            Err(err) if client.is_closed() => {
                *guard =
                    Some(Self::connect(&self.config).with_context(|| {
                        format!("reconnecting to the aggregate after: {err:#}")
                    })?);
                f(guard.as_mut().unwrap())
            }
            result => result,
        }
    }

    fn create_table(txn: &mut Transaction<'_>, schema: &TableSchema) -> Result<()> {
        let mut columns = vec!["project TEXT NOT NULL".to_string()];
        columns.extend(
            schema.key.iter().map(|c| format!("{} {} NOT NULL", quoted(&c.name), sql_type(c.kind))),
        );
        columns.push("value TEXT NOT NULL".into());
        columns.push("turn_id TEXT NOT NULL".into());
        let pk = std::iter::once("project".to_string())
            .chain(schema.key.iter().map(|c| quoted(&c.name)))
            .collect::<Vec<_>>()
            .join(", ");
        txn.batch_execute(&format!(
            "CREATE TABLE IF NOT EXISTS {} ({}, PRIMARY KEY ({pk}))",
            quoted(&schema.sql_name()),
            columns.join(", ")
        ))
        .with_context(|| format!("creating {}", schema.sql_name()))?;
        Ok(())
    }

    /// The lease check and row writes of one turn, inside the caller's transaction.
    fn apply_in(
        &self,
        txn: &mut Transaction<'_>,
        project: &str,
        turn: &TurnEnvelope,
    ) -> Result<ApplyOutcome> {
        // A conversation-less envelope is recorded under the empty conversation id — the
        // idempotency key still needs a value, and no real conversation has an empty one.
        let conversation_id = turn.conversation_id.as_deref().unwrap_or("");
        scope_lock(txn, project, &turn.tenant, conversation_id)?;
        let seen = txn
            .query_opt(
                "SELECT 1 FROM replicated_turns WHERE project=$1 AND tenant=$2 AND conversation_id=$3 AND turn_id=$4",
                &[&project, &turn.tenant, &conversation_id, &turn.turn_id],
            )?;
        if seen.is_some() {
            return Ok(ApplyOutcome::Duplicate);
        }
        if turn.kind == EnvelopeKind::Erase {
            return self.erase_in(txn, project, turn);
        }
        if turn.conversation_id.is_some() {
            // A conversation an `erase` tombstoned stays dead (ADR 0033): a stale instance's
            // held turn arriving after the erase is refused, never a resurrection.
            let erased = txn
                .query_opt(
                    "SELECT 1 FROM replicated_turns WHERE project=$1 AND tenant=$2 AND conversation_id=$3 AND kind='erase' LIMIT 1",
                    &[&project, &turn.tenant, &conversation_id],
                )?
                .is_some();
            if erased {
                return Ok(ApplyOutcome::Invalid(format!(
                    "conversation {conversation_id} was erased"
                )));
            }
        }
        // Only a turn is fenced by the lease (ADR 0033): a change's conversation_id is
        // informational, its rows idempotent upserts where last-writer-wins is right.
        if turn.kind == EnvelopeKind::Turn && turn.conversation_id.is_some() {
            let lease = txn.query_opt(
                "SELECT owner_instance, lease_generation FROM conversation_leases WHERE project=$1 AND tenant=$2 AND conversation_id=$3",
                &[&project, &turn.tenant, &conversation_id],
            )?;
            match &lease {
                Some(row) => {
                    let owner: String = row.get(0);
                    let generation: i64 = row.get(1);
                    if !(owner == turn.instance_id && generation == turn.lease_generation) {
                        return Ok(ApplyOutcome::StaleLease {
                            owner_instance: Some(owner),
                            lease_generation: Some(generation),
                        });
                    }
                }
                // No lease row yet: the pre-lease generation is the only one that passes
                // (ADR 0032). Any other generation names a lease this store never granted.
                None if turn.lease_generation == PRE_LEASE_GENERATION => {}
                None => {
                    return Ok(ApplyOutcome::StaleLease {
                        owner_instance: None,
                        lease_generation: None,
                    })
                }
            }
        }
        // Rows that name a tombstoned conversation in their own key are skipped, whatever the
        // envelope says its conversation is: a conversation-less change from any instance must
        // not resurrect what an erase removed (ADR 0033).
        let mut tombstoned: std::collections::HashMap<String, bool> =
            std::collections::HashMap::new();
        for row in &turn.rows {
            let Some((module, table)) = row.table.split_once('/') else {
                return Ok(ApplyOutcome::Invalid(format!(
                    "row table {:?} is not \"<module>/<table>\"",
                    row.table
                )));
            };
            let Some(schema) = self.schema(project, module, table) else {
                return Ok(ApplyOutcome::Invalid(format!(
                    "table {} is not registered for this project",
                    row.table
                )));
            };
            if row.key.len() != schema.key.len() {
                return Ok(ApplyOutcome::Invalid(format!(
                    "table {} takes {} key columns, row has {}",
                    row.table,
                    schema.key.len(),
                    row.key.len()
                )));
            }
            let mut key: Vec<Box<dyn ToSql + Sync>> = Vec::with_capacity(row.key.len());
            for (column, value) in schema.key.iter().zip(&row.key) {
                match to_param(column, value) {
                    Ok(v) => key.push(v),
                    Err(err) => {
                        return Ok(ApplyOutcome::Invalid(format!("table {}: {err:#}", row.table)))
                    }
                }
            }
            if let Some(at) = schema.key.iter().position(|c| c.name == "conversation_id") {
                if let Some(Value::String(row_conversation)) = row.key.get(at) {
                    if row_conversation != conversation_id {
                        let dead = match tombstoned.get(row_conversation) {
                            Some(dead) => *dead,
                            None => {
                                let dead = txn
                                    .query_opt(
                                        "SELECT 1 FROM replicated_turns WHERE project=$1 AND tenant=$2 AND conversation_id=$3 AND kind='erase' LIMIT 1",
                                        &[&project, &turn.tenant, row_conversation],
                                    )?
                                    .is_some();
                                tombstoned.insert(row_conversation.clone(), dead);
                                dead
                            }
                        };
                        if dead {
                            continue;
                        }
                    }
                }
            }
            let name = quoted(&schema.sql_name());
            let key_where = schema
                .key
                .iter()
                .enumerate()
                .map(|(i, c)| format!("{}=${}", quoted(&c.name), i + 2))
                .collect::<Vec<_>>()
                .join(" AND ");
            let mut bound: Vec<Box<dyn ToSql + Sync>> = vec![Box::new(project.to_string())];
            bound.extend(key);
            match &row.value {
                None => {
                    txn.execute(
                        &format!("DELETE FROM {name} WHERE project=$1 AND {key_where}"),
                        &params(&bound),
                    )?;
                }
                Some(value) => {
                    let columns = std::iter::once("project".to_string())
                        .chain(schema.key.iter().map(|c| quoted(&c.name)))
                        .chain(["value".to_string(), "turn_id".to_string()])
                        .collect::<Vec<_>>()
                        .join(", ");
                    let n = bound.len() + 2;
                    let placeholders =
                        (1..=n).map(|i| format!("${i}")).collect::<Vec<_>>().join(", ");
                    let conflict = std::iter::once("project".to_string())
                        .chain(schema.key.iter().map(|c| quoted(&c.name)))
                        .collect::<Vec<_>>()
                        .join(", ");
                    bound.push(Box::new(value.to_string()));
                    bound.push(Box::new(turn.turn_id.clone()));
                    txn.execute(
                        &format!(
                            "INSERT INTO {name} ({columns}) VALUES ({placeholders}) \
                             ON CONFLICT ({conflict}) DO UPDATE SET value=excluded.value, turn_id=excluded.turn_id"
                        ),
                        &params(&bound),
                    )?;
                }
            }
        }
        Self::record(txn, project, turn, conversation_id)?;
        if turn.kind != EnvelopeKind::Turn {
            return Ok(ApplyOutcome::Applied { dropped_blobs: Vec::new() });
        }
        if let (Some(seq), Some(_)) = (turn.seq, &turn.conversation_id) {
            txn.execute(
                "UPDATE conversation_leases SET last_replicated_seq = GREATEST(COALESCE(last_replicated_seq, 0), $4) \
                 WHERE project=$1 AND tenant=$2 AND conversation_id=$3",
                &[&project, &turn.tenant, &conversation_id, &seq],
            )?;
        }
        Ok(ApplyOutcome::Applied { dropped_blobs: Vec::new() })
    }

    /// The idempotency record of every applied envelope, with its kind — also the tombstone
    /// table: an `erase` row under a conversation marks it dead.
    fn record(
        txn: &mut Transaction<'_>,
        project: &str,
        turn: &TurnEnvelope,
        conversation_id: &str,
    ) -> Result<()> {
        txn.execute(
            "INSERT INTO replicated_turns (project, tenant, conversation_id, turn_id, instance_id, applied_at, kind) VALUES ($1, $2, $3, $4, $5, $6, $7)",
            &[
                &project,
                &turn.tenant,
                &conversation_id,
                &turn.turn_id,
                &turn.instance_id,
                &now(),
                &kind_name(turn.kind),
            ],
        )?;
        Ok(())
    }

    /// The `erase` command (ADR 0033), inside the caller's transaction — the SQLite engine's
    /// logic with Postgres syntax; see [`super::sqlite::SqliteStore::erase_in`]'s comments for
    /// the blob arithmetic.
    fn erase_in(
        &self,
        txn: &mut Transaction<'_>,
        project: &str,
        turn: &TurnEnvelope,
    ) -> Result<ApplyOutcome> {
        let tenant = turn.tenant.as_str();
        let conversation = turn.conversation_id.as_deref();
        let schemas = self.project_schemas(project);
        let blobs = schemas.iter().find(|s| s.module == "core" && s.table == "blobs");
        let links = schemas.iter().find(|s| s.module == "core" && s.table == "conversation_blobs");

        // What the scope references, read before anything is deleted.
        let mut candidates: Vec<String> = Vec::new();
        match (conversation, blobs, links) {
            (None, Some(blobs), _) if blobs.key.iter().any(|c| c.name == "blob_ref") => {
                let rows = txn.query(
                    &format!(
                        "SELECT \"blob_ref\" FROM {} WHERE project=$1 AND {}=$2",
                        quoted(&blobs.sql_name()),
                        scope_expr(blobs, &TENANT_NAMES)
                    ),
                    &[&project, &tenant],
                )?;
                candidates.extend(rows.iter().map(|row| row.get::<_, String>(0)));
            }
            (Some(conversation), Some(_), Some(links))
                if links.key.iter().any(|c| c.name == "blob_ref") =>
            {
                let rows = txn.query(
                    &format!(
                        "SELECT \"blob_ref\" FROM {} WHERE project=$1 AND {}=$2 AND {}=$3",
                        quoted(&links.sql_name()),
                        scope_expr(links, &TENANT_NAMES),
                        scope_expr(links, &CONVERSATION_NAMES)
                    ),
                    &[&project, &tenant, &conversation],
                )?;
                candidates.extend(rows.iter().map(|row| row.get::<_, String>(0)));
            }
            _ => {}
        }

        for schema in &schemas {
            let name = quoted(&schema.sql_name());
            match conversation {
                None => txn.execute(
                    &format!(
                        "DELETE FROM {name} WHERE project=$1 AND {}=$2",
                        scope_expr(schema, &TENANT_NAMES)
                    ),
                    &[&project, &tenant],
                )?,
                Some(conversation) => txn.execute(
                    &format!(
                        "DELETE FROM {name} WHERE project=$1 AND {}=$2 AND {}=$3",
                        scope_expr(schema, &TENANT_NAMES),
                        scope_expr(schema, &CONVERSATION_NAMES)
                    ),
                    &[&project, &tenant, &conversation],
                )?,
            };
        }

        // Blob rows a conversation erase left unreferenced go too, with their bytes.
        let mut dropped: Vec<String> = Vec::new();
        if let (Some(_), Some(blobs), Some(links)) = (conversation, blobs, links) {
            let still_linked = format!(
                "SELECT 1 FROM {} WHERE project=$1 AND {}=$2 AND \"blob_ref\"=$3 LIMIT 1",
                quoted(&links.sql_name()),
                scope_expr(links, &TENANT_NAMES)
            );
            let delete_blob = format!(
                "DELETE FROM {} WHERE project=$1 AND {}=$2 AND \"blob_ref\"=$3",
                quoted(&blobs.sql_name()),
                scope_expr(blobs, &TENANT_NAMES)
            );
            for reference in candidates.drain(..) {
                if txn.query_opt(&still_linked, &[&project, &tenant, &reference])?.is_some() {
                    continue;
                }
                txn.execute(&delete_blob, &[&project, &tenant, &reference])?;
                dropped.push(reference);
            }
        } else {
            dropped.append(&mut candidates);
        }
        dropped.sort();
        dropped.dedup();

        match conversation {
            None => {
                txn.execute(
                    "DELETE FROM conversation_leases WHERE project=$1 AND tenant=$2",
                    &[&project, &tenant],
                )?;
                txn.execute(
                    "DELETE FROM replicated_turns WHERE project=$1 AND tenant=$2",
                    &[&project, &tenant],
                )?;
            }
            Some(conversation) => {
                txn.execute(
                    "DELETE FROM conversation_leases WHERE project=$1 AND tenant=$2 AND conversation_id=$3",
                    &[&project, &tenant, &conversation],
                )?;
                txn.execute(
                    "DELETE FROM replicated_turns WHERE project=$1 AND tenant=$2 AND conversation_id=$3",
                    &[&project, &tenant, &conversation],
                )?;
            }
        }
        // The tombstone. For a conversation it is what makes a later envelope `invalid`; for a
        // tenant it is the record of the erase only — an erased tenant that returns is a new
        // tenant (ADR 0033), so conversation-less envelopes never consult it.
        Self::record(txn, project, turn, conversation.unwrap_or(""))?;
        Ok(ApplyOutcome::Applied {
            dropped_blobs: dropped
                .into_iter()
                .filter_map(|r| super::blobs::digest_of(&r))
                .collect(),
        })
    }
}

impl AggregateStore for PostgresStore {
    fn projects(&self) -> Result<Vec<String>> {
        // The table registry, not the data — same rule as the sqlite engine: a project appears
        // the moment its instance announced a schema, which is also the moment this record began
        // holding anything of its. Read from the database rather than the in-memory index, so a
        // registration made through another launcher's connection is seen too.
        self.with_client(|client| {
            let rows = client
                .query("SELECT DISTINCT project FROM aggregate_tables ORDER BY project", &[])?;
            Ok(rows.iter().map(|row| row.get::<_, String>(0)).collect())
        })
    }

    fn ensure_tables(&self, project: &str, tables: &[TableSchema]) -> Result<()> {
        self.with_client(|client| {
            let mut txn = client.transaction()?;
            for table in tables {
                let known = txn.query_opt(
                    "SELECT key_json FROM aggregate_tables WHERE project=$1 AND module=$2 AND tbl=$3",
                    &[&project, &table.module, &table.table],
                )?;
                match known {
                    Some(row) => {
                        let known: Vec<KeyColumn> = serde_json::from_str(&row.get::<_, String>(0))?;
                        if known != table.key {
                            return Err(anyhow!(SchemaConflict {
                                table: format!("{}/{}", table.module, table.table),
                                known,
                                offered: table.key.clone(),
                            }));
                        }
                    }
                    None => {
                        Self::create_table(&mut txn, table)?;
                        txn.execute(
                            "INSERT INTO aggregate_tables (project, module, tbl, key_json) VALUES ($1, $2, $3, $4)",
                            &[&project, &table.module, &table.table, &serde_json::to_string(&table.key)?],
                        )?;
                    }
                }
            }
            txn.commit()?;
            Ok(())
        })?;
        // Every offered table passed the key check — index them all, not only the ones this
        // attempt created: a with_client retry after a lost commit ack finds them already
        // known, and the keyed insert is idempotent either way.
        let mut schemas = self.schemas.lock().unwrap();
        for table in tables {
            schemas.insert(index_key(project, &table.module, &table.table), table.clone());
        }
        Ok(())
    }

    fn acquire_lease(
        &self,
        project: &str,
        tenant: &str,
        conversation_id: &str,
        instance: &str,
        ttl_s: u64,
    ) -> Result<LeaseOutcome> {
        self.with_client(|client| {
            let mut txn = client.transaction()?;
            scope_lock(&mut txn, project, tenant, conversation_id)?;
            let now = now();
            let until = now + ttl_s as i64;
            let current = txn.query_opt(
                "SELECT owner_instance, lease_generation, lease_until FROM conversation_leases WHERE project=$1 AND tenant=$2 AND conversation_id=$3",
                &[&project, &tenant, &conversation_id],
            )?;
            let outcome = match current {
                None => {
                    txn.execute(
                        "INSERT INTO conversation_leases (project, tenant, conversation_id, owner_instance, lease_generation, lease_until) VALUES ($1, $2, $3, $4, 1, $5)",
                        &[&project, &tenant, &conversation_id, &instance, &until],
                    )?;
                    LeaseOutcome::Granted { lease_generation: 1, lease_until: until }
                }
                Some(row) => {
                    let (owner, generation, lease_until): (String, i64, i64) =
                        (row.get(0), row.get(1), row.get(2));
                    if owner == instance {
                        txn.execute(
                            "UPDATE conversation_leases SET lease_until=$4 WHERE project=$1 AND tenant=$2 AND conversation_id=$3",
                            &[&project, &tenant, &conversation_id, &until],
                        )?;
                        LeaseOutcome::Granted { lease_generation: generation, lease_until: until }
                    } else if lease_until <= now {
                        txn.execute(
                            "UPDATE conversation_leases SET owner_instance=$4, lease_generation=$5, lease_until=$6 WHERE project=$1 AND tenant=$2 AND conversation_id=$3",
                            &[&project, &tenant, &conversation_id, &instance, &(generation + 1), &until],
                        )?;
                        LeaseOutcome::Granted { lease_generation: generation + 1, lease_until: until }
                    } else {
                        LeaseOutcome::Held { owner_instance: owner, lease_until }
                    }
                }
            };
            txn.commit()?;
            Ok(outcome)
        })
    }

    fn release_lease(
        &self,
        project: &str,
        tenant: &str,
        conversation_id: &str,
        instance: &str,
    ) -> Result<()> {
        self.with_client(|client| {
            client.execute(
                "UPDATE conversation_leases SET lease_until=0 WHERE project=$1 AND tenant=$2 AND conversation_id=$3 AND owner_instance=$4",
                &[&project, &tenant, &conversation_id, &instance],
            )?;
            Ok(())
        })
    }

    fn apply_turn(&self, project: &str, turn: &TurnEnvelope) -> Result<ApplyOutcome> {
        self.with_client(|client| {
            let mut txn = client.transaction()?;
            let outcome = self.apply_in(&mut txn, project, turn)?;
            match &outcome {
                // Only an applied turn has anything to keep; every other outcome wrote nothing,
                // and dropping the transaction rolls back whatever rows preceded an invalid one.
                ApplyOutcome::Applied { .. } => txn.commit()?,
                _ => txn.rollback()?,
            }
            Ok(outcome)
        })
    }

    fn read_range(
        &self,
        project: &str,
        module: &str,
        table: &str,
        prefix: &[Value],
        after: Option<&[Value]>,
        limit: usize,
    ) -> Result<Page> {
        let refuse = |message: String| anyhow!(ReadRefused(message));
        let Some(schema) = self.schema(project, module, table) else {
            return Err(refuse(format!(
                "table {module}/{table} is not registered for this project"
            )));
        };
        if prefix.len() > schema.key.len() {
            return Err(refuse(format!(
                "key_prefix has {} components, the key {}",
                prefix.len(),
                schema.key.len()
            )));
        }
        let mut bound: Vec<Box<dyn ToSql + Sync>> = vec![Box::new(project.to_string())];
        let mut clauses = vec!["project=$1".to_string()];
        for (column, value) in schema.key.iter().zip(prefix) {
            bound.push(to_param(column, value).map_err(|e| refuse(format!("key_prefix: {e:#}")))?);
            clauses.push(format!("{}=${}", quoted(&column.name), bound.len()));
        }
        if let Some(after) = after {
            if after.len() != schema.key.len() {
                return Err(refuse(format!(
                    "after must be a full key of {} components",
                    schema.key.len()
                )));
            }
            let mut placeholders = Vec::new();
            for (column, value) in schema.key.iter().zip(after) {
                bound.push(to_param(column, value).map_err(|e| refuse(format!("after: {e:#}")))?);
                placeholders.push(format!("${}", bound.len()));
            }
            let columns = schema.key.iter().map(|c| quoted(&c.name)).collect::<Vec<_>>().join(", ");
            clauses.push(format!("({columns}) > ({})", placeholders.join(", ")));
        }
        let order = schema.key.iter().map(|c| quoted(&c.name)).collect::<Vec<_>>().join(", ");
        let select = schema
            .key
            .iter()
            .map(|c| quoted(&c.name))
            .chain(["value".to_string(), "turn_id".to_string()])
            .collect::<Vec<_>>()
            .join(", ");
        let sql = format!(
            "SELECT {select} FROM {} WHERE {} ORDER BY {order} LIMIT {}",
            quoted(&schema.sql_name()),
            clauses.join(" AND "),
            limit + 1
        );
        let n = schema.key.len();
        let mut out = self.with_client(|client| {
            let rows = client.query(&sql, &params(&bound))?;
            let mut out = Vec::with_capacity(rows.len());
            for row in rows {
                let mut key = Vec::with_capacity(n);
                for (i, column) in schema.key.iter().enumerate() {
                    key.push(from_row(column, &row, i)?);
                }
                let value: String = row.try_get(n)?;
                let turn_id: String = row.try_get(n + 1)?;
                out.push(RowRead { key, value: serde_json::from_str(&value)?, turn_id });
            }
            Ok(out)
        })?;
        let next = if out.len() > limit {
            out.truncate(limit);
            out.last().map(|row| row.key.clone())
        } else {
            None
        };
        Ok(Page { rows: out, next })
    }
}

/// Engine-conformance tests, live only when `RAGBITS_TEST_PG_DSN` names a reachable Postgres
/// (`mise pg-test` starts a throwaway one). Everything else about the aggregate is engine-blind
/// and covered above this seam.
#[cfg(test)]
mod tests {
    use super::*;
    use crate::aggregate::RowWrite;
    use serde_json::json;

    fn store() -> Option<PostgresStore> {
        let dsn = std::env::var("RAGBITS_TEST_PG_DSN").ok()?;
        Some(PostgresStore::open(&dsn).expect("opening the test Postgres"))
    }

    /// Distinct projects per test: tests share one database and isolation is the project column.
    fn schema_for(project: &str, store: &PostgresStore) {
        store
            .ensure_tables(
                project,
                &[TableSchema {
                    module: "core".into(),
                    table: "messages".into(),
                    key: vec![
                        KeyColumn { name: "tenant_id".into(), kind: KeyKind::Str },
                        KeyColumn { name: "conversation_id".into(), kind: KeyKind::Str },
                        KeyColumn { name: "seq".into(), kind: KeyKind::Int },
                    ],
                }],
            )
            .unwrap();
    }

    fn turn(project_suffix: &str, conversation: &str, seq: i64, generation: i64) -> TurnEnvelope {
        TurnEnvelope {
            turn_id: format!("t-{project_suffix}-{conversation}-{seq}"),
            kind: EnvelopeKind::Turn,
            tenant: "tenant-a".into(),
            conversation_id: Some(conversation.into()),
            instance_id: "instance-1".into(),
            lease_generation: generation,
            seq: Some(seq),
            rows: vec![RowWrite {
                table: "core/messages".into(),
                key: vec![json!("tenant-a"), json!(conversation), json!(seq)],
                value: Some(
                    json!({"tenant_id": "tenant-a", "conversation_id": conversation, "text": format!("message {seq}")}),
                ),
            }],
            blob_refs: vec![],
        }
    }

    #[test]
    fn lease_turn_duplicate_and_read() {
        let Some(store) = store() else { return };
        let project = format!("p{}", std::process::id());
        schema_for(&project, &store);

        // Pre-lease generation passes while no lease exists.
        let applied =
            store.apply_turn(&project, &turn(&project, "c1", 1, PRE_LEASE_GENERATION)).unwrap();
        assert!(matches!(applied, ApplyOutcome::Applied { .. }));

        let lease = store.acquire_lease(&project, "tenant-a", "c1", "instance-1", 60).unwrap();
        let LeaseOutcome::Granted { lease_generation, .. } = lease else {
            panic!("fresh lease not granted: {lease:?}")
        };

        // Pre-lease generation is refused once a lease exists.
        let stale =
            store.apply_turn(&project, &turn(&project, "c1", 2, PRE_LEASE_GENERATION)).unwrap();
        assert!(matches!(stale, ApplyOutcome::StaleLease { .. }));

        let applied =
            store.apply_turn(&project, &turn(&project, "c1", 2, lease_generation)).unwrap();
        assert!(matches!(applied, ApplyOutcome::Applied { .. }));
        let duplicate =
            store.apply_turn(&project, &turn(&project, "c1", 2, lease_generation)).unwrap();
        assert_eq!(duplicate, ApplyOutcome::Duplicate);

        // Another instance is refused while the lease is live, granted after release.
        let held = store.acquire_lease(&project, "tenant-a", "c1", "instance-2", 60).unwrap();
        assert!(matches!(held, LeaseOutcome::Held { .. }));
        store.release_lease(&project, "tenant-a", "c1", "instance-1").unwrap();
        let taken = store.acquire_lease(&project, "tenant-a", "c1", "instance-2", 60).unwrap();
        assert!(matches!(taken, LeaseOutcome::Granted { lease_generation: 2, .. }), "{taken:?}");

        // Pagination: page of 1 yields a cursor that resumes strictly after.
        let page = store
            .read_range(&project, "core", "messages", &[json!("tenant-a"), json!("c1")], None, 1)
            .unwrap();
        assert_eq!(page.rows.len(), 1);
        let next = page.next.expect("a second row exists");
        let rest = store
            .read_range(
                &project,
                "core",
                "messages",
                &[json!("tenant-a"), json!("c1")],
                Some(&next),
                10,
            )
            .unwrap();
        assert_eq!(rest.rows.len(), 1);
        assert!(rest.next.is_none());
    }

    #[test]
    fn erase_tombstones_the_conversation() {
        let Some(store) = store() else { return };
        let project = format!("e{}", std::process::id());
        schema_for(&project, &store);

        store.apply_turn(&project, &turn(&project, "c2", 1, PRE_LEASE_GENERATION)).unwrap();
        let erase = TurnEnvelope {
            turn_id: format!("erase-{project}-c2"),
            kind: EnvelopeKind::Erase,
            tenant: "tenant-a".into(),
            conversation_id: Some("c2".into()),
            instance_id: "instance-1".into(),
            lease_generation: PRE_LEASE_GENERATION,
            seq: None,
            rows: vec![],
            blob_refs: vec![],
        };
        assert!(matches!(
            store.apply_turn(&project, &erase).unwrap(),
            ApplyOutcome::Applied { .. }
        ));

        let rows = store
            .read_range(&project, "core", "messages", &[json!("tenant-a"), json!("c2")], None, 10)
            .unwrap();
        assert!(rows.rows.is_empty());

        // The tombstone refuses a late turn — never a resurrection.
        let late =
            store.apply_turn(&project, &turn(&project, "c2", 9, PRE_LEASE_GENERATION)).unwrap();
        assert!(matches!(late, ApplyOutcome::Invalid(_)), "{late:?}");

        // A schema re-registration under the same shape stays idempotent.
        schema_for(&project, &store);
    }

    #[test]
    fn schema_conflict_is_refused() {
        let Some(store) = store() else { return };
        let project = format!("s{}", std::process::id());
        schema_for(&project, &store);
        let retyped = store.ensure_tables(
            &project,
            &[TableSchema {
                module: "core".into(),
                table: "messages".into(),
                key: vec![KeyColumn { name: "tenant_id".into(), kind: KeyKind::Str }],
            }],
        );
        let err = retyped.expect_err("a retyped table must be refused");
        assert!(err.downcast_ref::<SchemaConflict>().is_some(), "{err:#}");
    }
}
