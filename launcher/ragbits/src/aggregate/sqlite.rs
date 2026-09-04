//! The SQLite engine behind [`AggregateStore`] (ADR 0031): one file on the launcher's volume
//! beside `state/registry.redb`, the simplest SQL engine that honours the one-transaction rule.
//!
//! Tables are generated from the schemas instances register: `<module>__<table>` with a leading
//! `project` column, one typed column per key column (`TEXT` / `INTEGER` / `BLOB`), a JSON
//! `value`, and the `turn_id` that wrote the row; the primary key is `(project, key…)`, so a
//! prefix scan is an index walk and `ORDER BY` the key columns is key order. The registered
//! shapes live in `aggregate_tables`, so a restart knows every table without an instance having
//! to re-register before the first read.
//!
//! Access is one connection behind a mutex. SQLite serializes writers anyway, the launcher is
//! single-process by decision, and a single connection makes `BEGIN IMMEDIATE` the whole
//! concurrency story; the route layer already keeps every call off the async runtime.

use std::path::Path;
use std::sync::Mutex;
use std::time::{SystemTime, UNIX_EPOCH};

use anyhow::{anyhow, bail, Context, Result};
use base64::engine::general_purpose::URL_SAFE_NO_PAD as B64;
use base64::Engine;
use rusqlite::types::Value as Sql;
use rusqlite::{params, Connection, OptionalExtension, Transaction};
use serde_json::Value;

use super::{
    AggregateStore, ApplyOutcome, EnvelopeKind, KeyColumn, KeyKind, LeaseOutcome, Page,
    ReadRefused, RowRead, SchemaConflict, SchemaIndex, TableSchema, TurnEnvelope,
    PRE_LEASE_GENERATION,
};

pub struct SqliteStore {
    conn: Mutex<Connection>,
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
    lease_generation    INTEGER NOT NULL,
    lease_until         INTEGER NOT NULL,
    last_replicated_seq INTEGER,
    PRIMARY KEY (project, tenant, conversation_id)
);
CREATE TABLE IF NOT EXISTS replicated_turns (
    project         TEXT NOT NULL,
    tenant          TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    turn_id         TEXT NOT NULL,
    instance_id     TEXT NOT NULL,
    applied_at      INTEGER NOT NULL,
    kind            TEXT NOT NULL DEFAULT 'turn',
    PRIMARY KEY (project, tenant, conversation_id, turn_id)
);
"#;

/// A file bootstrapped before ADR 0033 lacks the `kind` column; every row it holds is a turn.
fn migrate(conn: &Connection) -> Result<()> {
    let has_kind: bool = conn
        .prepare("SELECT 1 FROM pragma_table_info('replicated_turns') WHERE name = 'kind'")?
        .exists([])?;
    if !has_kind {
        conn.execute_batch(
            "ALTER TABLE replicated_turns ADD COLUMN kind TEXT NOT NULL DEFAULT 'turn'",
        )?;
    }
    Ok(())
}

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
    let reads: Vec<String> =
        names.iter().map(|name| format!("json_extract(value, '$.{name}')")).collect();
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
        KeyKind::Int => "INTEGER",
        KeyKind::Bytes => "BLOB",
    }
}

/// One wire key component into its typed SQL value, refusing a mismatch rather than coercing:
/// a string where an int belongs is a client bug worth surfacing, not a row to store.
fn to_sql(column: &KeyColumn, value: &Value) -> Result<Sql> {
    match (column.kind, value) {
        (KeyKind::Str, Value::String(s)) => Ok(Sql::Text(s.clone())),
        (KeyKind::Int, Value::Number(n)) if n.is_i64() => Ok(Sql::Integer(n.as_i64().unwrap())),
        (KeyKind::Bytes, Value::String(s)) => Ok(Sql::Blob(
            B64.decode(s)
                .with_context(|| format!("key column {} is not base64url", column.name))?,
        )),
        _ => bail!("key column {} expects {:?}, got {value}", column.name, column.kind),
    }
}

fn from_sql(column: &KeyColumn, value: Sql) -> Result<Value> {
    Ok(match (column.kind, value) {
        (KeyKind::Str, Sql::Text(s)) => Value::String(s),
        (KeyKind::Int, Sql::Integer(i)) => Value::from(i),
        (KeyKind::Bytes, Sql::Blob(b)) => Value::String(B64.encode(b)),
        (kind, other) => bail!("stored key column {} is not a {kind:?}: {other:?}", column.name),
    })
}

fn quoted(name: &str) -> String {
    format!("\"{name}\"")
}

impl SqliteStore {
    pub fn open(path: &Path) -> Result<Self> {
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent)
                .with_context(|| format!("creating {}", parent.display()))?;
        }
        let conn = Connection::open(path)
            .with_context(|| format!("opening the aggregate at {}", path.display()))?;
        // WAL so readers never wait on a turn being applied; `synchronous=NORMAL` is durable
        // across process crashes under WAL, which is the failure the launcher plans for.
        conn.pragma_update(None, "journal_mode", "WAL")?;
        conn.pragma_update(None, "synchronous", "NORMAL")?;
        conn.pragma_update(None, "foreign_keys", "ON")?;
        conn.busy_timeout(std::time::Duration::from_secs(5))?;
        conn.execute_batch(BOOTSTRAP)?;
        migrate(&conn)?;
        let schemas = Self::load_schemas(&conn)?;
        Ok(Self { conn: Mutex::new(conn), schemas: Mutex::new(schemas) })
    }

    fn load_schemas(conn: &Connection) -> Result<SchemaIndex> {
        let mut index = SchemaIndex::new();
        let mut stmt =
            conn.prepare("SELECT project, module, tbl, key_json FROM aggregate_tables")?;
        let rows = stmt.query_map([], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, String>(3)?,
            ))
        })?;
        for row in rows {
            let (project, module, table, key_json) = row?;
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

    fn conn(&self) -> std::sync::MutexGuard<'_, Connection> {
        // A poisoned lock means a panic mid-call; the connection itself is still consistent
        // (SQLite rolled the open transaction back when the guard dropped), so carry on.
        self.conn.lock().unwrap_or_else(|poison| poison.into_inner())
    }

    fn create_table(txn: &Transaction<'_>, schema: &TableSchema) -> Result<()> {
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
        txn.execute_batch(&format!(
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
        txn: &Transaction<'_>,
        project: &str,
        turn: &TurnEnvelope,
    ) -> Result<ApplyOutcome> {
        // A conversation-less envelope is recorded under the empty conversation id — the
        // idempotency key still needs a value, and no real conversation has an empty one.
        let conversation_id = turn.conversation_id.as_deref().unwrap_or("");
        let seen: Option<i64> = txn
            .query_row(
                "SELECT 1 FROM replicated_turns WHERE project=?1 AND tenant=?2 AND conversation_id=?3 AND turn_id=?4",
                params![project, turn.tenant, conversation_id, turn.turn_id],
                |row| row.get(0),
            )
            .optional()?;
        if seen.is_some() {
            return Ok(ApplyOutcome::Duplicate);
        }
        if turn.kind == EnvelopeKind::Erase {
            return self.erase_in(txn, project, turn);
        }
        if turn.conversation_id.is_some() {
            // A conversation an `erase` tombstoned stays dead (ADR 0033): a stale instance's
            // held turn arriving after the erase is refused, never a resurrection.
            let erased: bool = txn
                .prepare("SELECT 1 FROM replicated_turns WHERE project=?1 AND tenant=?2 AND conversation_id=?3 AND kind='erase'")?
                .exists(params![project, turn.tenant, conversation_id])?;
            if erased {
                return Ok(ApplyOutcome::Invalid(format!(
                    "conversation {conversation_id} was erased"
                )));
            }
        }
        // Only a turn is fenced by the lease (ADR 0033): a change's conversation_id is
        // informational, its rows idempotent upserts where last-writer-wins is right.
        if turn.kind == EnvelopeKind::Turn && turn.conversation_id.is_some() {
            let lease: Option<(String, i64)> = txn
                .query_row(
                    "SELECT owner_instance, lease_generation FROM conversation_leases WHERE project=?1 AND tenant=?2 AND conversation_id=?3",
                    params![project, turn.tenant, conversation_id],
                    |row| Ok((row.get(0)?, row.get(1)?)),
                )
                .optional()?;
            match &lease {
                Some((owner, generation))
                    if owner == &turn.instance_id && *generation == turn.lease_generation => {}
                Some((owner, generation)) => {
                    return Ok(ApplyOutcome::StaleLease {
                        owner_instance: Some(owner.clone()),
                        lease_generation: Some(*generation),
                    })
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
        if let Some(refused) = self.write_rows(txn, project, turn, conversation_id)? {
            return Ok(refused);
        }
        Self::record(txn, project, turn, conversation_id)?;
        if turn.kind != EnvelopeKind::Turn {
            return Ok(ApplyOutcome::Applied { dropped_blobs: Vec::new() });
        }
        if let (Some(seq), Some(_)) = (turn.seq, &turn.conversation_id) {
            txn.execute(
                "UPDATE conversation_leases SET last_replicated_seq = MAX(COALESCE(last_replicated_seq, 0), ?4) \
                 WHERE project=?1 AND tenant=?2 AND conversation_id=?3",
                params![project, turn.tenant, conversation_id, seq],
            )?;
        }
        Ok(ApplyOutcome::Applied { dropped_blobs: Vec::new() })
    }

    /// The idempotency record of every applied envelope, with its kind — also the tombstone
    /// table: an `erase` row under a conversation marks it dead.
    fn record(
        txn: &Transaction<'_>,
        project: &str,
        turn: &TurnEnvelope,
        conversation_id: &str,
    ) -> Result<()> {
        txn.execute(
            "INSERT INTO replicated_turns (project, tenant, conversation_id, turn_id, instance_id, applied_at, kind) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
            params![
                project,
                turn.tenant,
                conversation_id,
                turn.turn_id,
                turn.instance_id,
                now(),
                kind_name(turn.kind)
            ],
        )?;
        Ok(())
    }

    /// The `erase` command (ADR 0033), inside the caller's transaction: every row of the
    /// scope across every registered table, its leases and its `replicated_turns`, then the
    /// tombstone. Returns the blob digests the scope left unreferenced, for the route to drop.
    ///
    /// A tenant's erase removes every `core/blobs` row of the tenant, so all of its bytes go. A
    /// conversation's erase removes its `core/conversation_blobs` links and then the `core/blobs`
    /// rows no other conversation of the tenant still links — the same content-addressed rule
    /// the instance's own erase applies.
    /// Apply one envelope's rows: an upsert per row, a delete where the value is absent.
    ///
    /// Shared by a turn and by an erase. The erase command carries the rows the instance kept
    /// (ADR 0063) and they are applied once the scope has been cleared, so the two copies end
    /// in the same state rather than the aggregate ending a row poorer.
    ///
    /// `Some(outcome)` is a refusal — a table this project never registered, or a key of the
    /// wrong shape; `None` means every row was written.
    fn write_rows(
        &self,
        txn: &Transaction<'_>,
        project: &str,
        turn: &TurnEnvelope,
        conversation_id: &str,
    ) -> Result<Option<ApplyOutcome>> {
        let mut tombstoned: std::collections::HashMap<String, bool> =
            std::collections::HashMap::new();
        for row in &turn.rows {
            let Some((module, table)) = row.table.split_once('/') else {
                return Ok(Some(ApplyOutcome::Invalid(format!(
                    "row table {:?} is not \"<module>/<table>\"",
                    row.table
                ))));
            };
            let Some(schema) = self.schema(project, module, table) else {
                return Ok(Some(ApplyOutcome::Invalid(format!(
                    "table {} is not registered for this project",
                    row.table
                ))));
            };
            if row.key.len() != schema.key.len() {
                return Ok(Some(ApplyOutcome::Invalid(format!(
                    "table {} takes {} key columns, row has {}",
                    row.table,
                    schema.key.len(),
                    row.key.len()
                ))));
            }
            let mut key = Vec::with_capacity(row.key.len());
            for (column, value) in schema.key.iter().zip(&row.key) {
                match to_sql(column, value) {
                    Ok(v) => key.push(v),
                    Err(err) => {
                        return Ok(Some(ApplyOutcome::Invalid(format!(
                            "table {}: {err:#}",
                            row.table
                        ))))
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
                                    .prepare("SELECT 1 FROM replicated_turns WHERE project=?1 AND tenant=?2 AND conversation_id=?3 AND kind='erase'")?
                                    .exists(params![project, turn.tenant, row_conversation])?;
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
                .map(|(i, c)| format!("{}=?{}", quoted(&c.name), i + 2))
                .collect::<Vec<_>>()
                .join(" AND ");
            let mut bound: Vec<Sql> = vec![Sql::Text(project.to_string())];
            bound.extend(key);
            match &row.value {
                None => {
                    txn.execute(
                        &format!("DELETE FROM {name} WHERE project=?1 AND {key_where}"),
                        rusqlite::params_from_iter(bound),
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
                        (1..=n).map(|i| format!("?{i}")).collect::<Vec<_>>().join(", ");
                    let conflict = std::iter::once("project".to_string())
                        .chain(schema.key.iter().map(|c| quoted(&c.name)))
                        .collect::<Vec<_>>()
                        .join(", ");
                    bound.push(Sql::Text(value.to_string()));
                    bound.push(Sql::Text(turn.turn_id.clone()));
                    txn.execute(
                        &format!(
                            "INSERT INTO {name} ({columns}) VALUES ({placeholders}) \
                             ON CONFLICT({conflict}) DO UPDATE SET value=excluded.value, turn_id=excluded.turn_id"
                        ),
                        rusqlite::params_from_iter(bound),
                    )?;
                }
            }
        }
        Ok(None)
    }

    fn erase_in(
        &self,
        txn: &Transaction<'_>,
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
                let mut stmt = txn.prepare(&format!(
                    "SELECT \"blob_ref\" FROM {} WHERE project=?1 AND {}=?2",
                    quoted(&blobs.sql_name()),
                    scope_expr(blobs, &TENANT_NAMES)
                ))?;
                let rows =
                    stmt.query_map(params![project, tenant], |row| row.get::<_, String>(0))?;
                for row in rows {
                    candidates.push(row?);
                }
            }
            (Some(conversation), Some(_), Some(links))
                if links.key.iter().any(|c| c.name == "blob_ref") =>
            {
                let mut stmt = txn.prepare(&format!(
                    "SELECT \"blob_ref\" FROM {} WHERE project=?1 AND {}=?2 AND {}=?3",
                    quoted(&links.sql_name()),
                    scope_expr(links, &TENANT_NAMES),
                    scope_expr(links, &CONVERSATION_NAMES)
                ))?;
                let rows = stmt.query_map(params![project, tenant, conversation], |row| {
                    row.get::<_, String>(0)
                })?;
                for row in rows {
                    candidates.push(row?);
                }
            }
            _ => {}
        }

        for schema in &schemas {
            let name = quoted(&schema.sql_name());
            match conversation {
                None => txn.execute(
                    &format!(
                        "DELETE FROM {name} WHERE project=?1 AND {}=?2",
                        scope_expr(schema, &TENANT_NAMES)
                    ),
                    params![project, tenant],
                )?,
                Some(conversation) => txn.execute(
                    &format!(
                        "DELETE FROM {name} WHERE project=?1 AND {}=?2 AND {}=?3",
                        scope_expr(schema, &TENANT_NAMES),
                        scope_expr(schema, &CONVERSATION_NAMES)
                    ),
                    params![project, tenant, conversation],
                )?,
            };
        }

        // Blob rows a conversation erase left unreferenced go too, with their bytes.
        let mut dropped: Vec<String> = Vec::new();
        if let (Some(_), Some(blobs), Some(links)) = (conversation, blobs, links) {
            let still_linked = format!(
                "SELECT 1 FROM {} WHERE project=?1 AND {}=?2 AND \"blob_ref\"=?3",
                quoted(&links.sql_name()),
                scope_expr(links, &TENANT_NAMES)
            );
            let delete_blob = format!(
                "DELETE FROM {} WHERE project=?1 AND {}=?2 AND \"blob_ref\"=?3",
                quoted(&blobs.sql_name()),
                scope_expr(blobs, &TENANT_NAMES)
            );
            for reference in candidates.drain(..) {
                if txn.prepare(&still_linked)?.exists(params![project, tenant, reference])? {
                    continue;
                }
                txn.execute(&delete_blob, params![project, tenant, reference])?;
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
                    "DELETE FROM conversation_leases WHERE project=?1 AND tenant=?2",
                    params![project, tenant],
                )?;
                txn.execute(
                    "DELETE FROM replicated_turns WHERE project=?1 AND tenant=?2",
                    params![project, tenant],
                )?;
            }
            Some(conversation) => {
                txn.execute(
                    "DELETE FROM conversation_leases WHERE project=?1 AND tenant=?2 AND conversation_id=?3",
                    params![project, tenant, conversation],
                )?;
                txn.execute(
                    "DELETE FROM replicated_turns WHERE project=?1 AND tenant=?2 AND conversation_id=?3",
                    params![project, tenant, conversation],
                )?;
            }
        }
        // The tombstone. For a conversation it is what makes a later envelope `invalid`; for a
        // tenant it is the record of the erase only — an erased tenant that returns is a new
        // tenant (ADR 0033), so conversation-less envelopes never consult it.
        Self::record(txn, project, turn, conversation.unwrap_or(""))?;

        // What the instance kept, put back on top of the cleared scope (ADR 0063): the gravestone,
        // the scrubbed usage rows, an extension's retained records. Deleting the scope and then
        // restoring these is how the aggregate lands in the state the instance is already in — an
        // erase that only deleted would leave this copy a row poorer than the record it mirrors,
        // and a bug report the instance deliberately kept simply gone. Written *after* the
        // tombstone on purpose: `write_rows` skips rows of a conversation an erase has tombstoned,
        // which is exactly right for a stale turn and exactly wrong for these, so they carry the
        // erased conversation's own id and are applied under it.
        if !turn.rows.is_empty() {
            if let Some(refused) =
                self.write_rows(txn, project, turn, conversation.unwrap_or(""))?
            {
                return Ok(refused);
            }
        }
        Ok(ApplyOutcome::Applied {
            dropped_blobs: dropped
                .into_iter()
                .filter_map(|r| super::blobs::digest_of(&r))
                .collect(),
        })
    }
}

impl AggregateStore for SqliteStore {
    fn projects(&self) -> Result<Vec<String>> {
        let conn = self.conn();
        // The table registry, not the data: a project appears the moment its instance announced a
        // schema, which is also the moment this record began holding anything of its.
        let mut stmt =
            conn.prepare("SELECT DISTINCT project FROM aggregate_tables ORDER BY project")?;
        let rows = stmt.query_map([], |row| row.get::<_, String>(0))?;
        Ok(rows.collect::<rusqlite::Result<Vec<_>>>()?)
    }

    fn ensure_tables(&self, project: &str, tables: &[TableSchema]) -> Result<()> {
        let mut conn = self.conn();
        let txn = conn.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
        let mut fresh = Vec::new();
        for table in tables {
            let known: Option<String> = txn
                .query_row(
                    "SELECT key_json FROM aggregate_tables WHERE project=?1 AND module=?2 AND tbl=?3",
                    params![project, table.module, table.table],
                    |row| row.get(0),
                )
                .optional()?;
            match known {
                Some(key_json) => {
                    let known: Vec<KeyColumn> = serde_json::from_str(&key_json)?;
                    if known != table.key {
                        return Err(anyhow!(SchemaConflict {
                            table: format!("{}/{}", table.module, table.table),
                            known,
                            offered: table.key.clone(),
                        }));
                    }
                }
                None => {
                    Self::create_table(&txn, table)?;
                    txn.execute(
                        "INSERT INTO aggregate_tables (project, module, tbl, key_json) VALUES (?1, ?2, ?3, ?4)",
                        params![project, table.module, table.table, serde_json::to_string(&table.key)?],
                    )?;
                    fresh.push(table.clone());
                }
            }
        }
        txn.commit()?;
        let mut schemas = self.schemas.lock().unwrap();
        for table in fresh {
            schemas.insert(index_key(project, &table.module, &table.table), table);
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
        let mut conn = self.conn();
        let txn = conn.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
        let now = now();
        let until = now + ttl_s as i64;
        let current: Option<(String, i64, i64)> = txn
            .query_row(
                "SELECT owner_instance, lease_generation, lease_until FROM conversation_leases WHERE project=?1 AND tenant=?2 AND conversation_id=?3",
                params![project, tenant, conversation_id],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
            )
            .optional()?;
        let outcome = match current {
            None => {
                txn.execute(
                    "INSERT INTO conversation_leases (project, tenant, conversation_id, owner_instance, lease_generation, lease_until) VALUES (?1, ?2, ?3, ?4, 1, ?5)",
                    params![project, tenant, conversation_id, instance, until],
                )?;
                LeaseOutcome::Granted { lease_generation: 1, lease_until: until }
            }
            Some((owner, generation, _)) if owner == instance => {
                txn.execute(
                    "UPDATE conversation_leases SET lease_until=?4 WHERE project=?1 AND tenant=?2 AND conversation_id=?3",
                    params![project, tenant, conversation_id, until],
                )?;
                LeaseOutcome::Granted { lease_generation: generation, lease_until: until }
            }
            Some((_, generation, lease_until)) if lease_until <= now => {
                txn.execute(
                    "UPDATE conversation_leases SET owner_instance=?4, lease_generation=?5, lease_until=?6 WHERE project=?1 AND tenant=?2 AND conversation_id=?3",
                    params![project, tenant, conversation_id, instance, generation + 1, until],
                )?;
                LeaseOutcome::Granted { lease_generation: generation + 1, lease_until: until }
            }
            Some((owner, _, lease_until)) => {
                LeaseOutcome::Held { owner_instance: owner, lease_until }
            }
        };
        txn.commit()?;
        Ok(outcome)
    }

    fn release_lease(
        &self,
        project: &str,
        tenant: &str,
        conversation_id: &str,
        instance: &str,
    ) -> Result<()> {
        self.conn().execute(
            "UPDATE conversation_leases SET lease_until=0 WHERE project=?1 AND tenant=?2 AND conversation_id=?3 AND owner_instance=?4",
            params![project, tenant, conversation_id, instance],
        )?;
        Ok(())
    }

    fn apply_turn(&self, project: &str, turn: &TurnEnvelope) -> Result<ApplyOutcome> {
        let mut conn = self.conn();
        let txn = conn.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
        let outcome = self.apply_in(&txn, project, turn)?;
        match outcome {
            // Only an applied turn has anything to keep; every other outcome wrote nothing, and
            // dropping the transaction rolls back whatever rows preceded an invalid one.
            ApplyOutcome::Applied { .. } => txn.commit()?,
            _ => txn.rollback()?,
        }
        Ok(outcome)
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
        let mut bound: Vec<Sql> = vec![Sql::Text(project.to_string())];
        let mut clauses = vec!["project=?1".to_string()];
        for (column, value) in schema.key.iter().zip(prefix) {
            bound.push(to_sql(column, value).map_err(|e| refuse(format!("key_prefix: {e:#}")))?);
            clauses.push(format!("{}=?{}", quoted(&column.name), bound.len()));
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
                bound.push(to_sql(column, value).map_err(|e| refuse(format!("after: {e:#}")))?);
                placeholders.push(format!("?{}", bound.len()));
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
        let conn = self.conn();
        let mut stmt = conn.prepare(&sql)?;
        let n = schema.key.len();
        let mut rows = stmt.query(rusqlite::params_from_iter(bound))?;
        let mut out = Vec::new();
        while let Some(row) = rows.next()? {
            let mut key = Vec::with_capacity(n);
            for (i, column) in schema.key.iter().enumerate() {
                key.push(from_sql(column, row.get::<_, Sql>(i)?)?);
            }
            let value: String = row.get(n)?;
            let turn_id: String = row.get(n + 1)?;
            out.push(RowRead { key, value: serde_json::from_str(&value)?, turn_id });
        }
        let next = if out.len() > limit {
            out.truncate(limit);
            out.last().map(|row| row.key.clone())
        } else {
            None
        };
        Ok(Page { rows: out, next })
    }
}
