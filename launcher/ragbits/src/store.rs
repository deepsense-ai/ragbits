//! The launcher's durable state store: string tables under one transaction model, on either of the
//! deployment's two engines (ADR 0239).
//!
//! Every launcher table — operator accounts, sessions, roles, annotations, report triage, the
//! scheduler's ownership, the signing seed in `registry/meta` — is a `&str -> &str` map with a
//! module-prefixed name and JSON values (ADR 0014's conventions). This module is that shape and
//! nothing more, with the subset of redb's API the launcher uses, so a module's code reads the same
//! whichever engine holds its rows:
//!
//! - **redb** (the default): `state/registry.redb` in the launcher home, the file it always was.
//! - **PostgreSQL**: one `launcher_records` table in the launcher's own schema of the deployment's
//!   record database — the same DSN `[storage]` hands the project host — so a deployment whose
//!   record lives in PostgreSQL keeps *nothing* durable on the launcher's volume.
//!
//! The transaction model is redb's, and PostgreSQL is made to keep it: one writer at a time (an
//! in-process gate plus a `pg_advisory_xact_lock`, so a second launcher on the same schema queues
//! instead of interleaving), a writer that sees every earlier commit (READ COMMITTED after the
//! lock), and readers on a snapshot (REPEATABLE READ, READ ONLY). Keys are `bytea`, so their order
//! is byte order — redb's order for `&str` — independent of the database's collation, and a key may
//! hold the NUL byte some tables use as a separator.
//!
//! The PostgreSQL client is synchronous, like redb. Called from a tokio worker thread it would
//! start a runtime inside a runtime and panic, so every statement runs through [`off_runtime`]:
//! directly on a plain or blocking-pool thread, on a scoped thread otherwise. The cost is a thread
//! per statement on the async path, which the launcher's administrative traffic can afford.

use std::marker::PhantomData;
use std::ops::{Bound, RangeBounds};
use std::str::FromStr;
use std::sync::{Arc, Condvar, Mutex};
use std::time::Duration;

use anyhow::{anyhow, bail, Context, Result};
use postgres::error::SqlState;
use postgres::{Client, Config as PgConfig, NoTls};
use redb::TableHandle;

/// A table's name, typed like redb's so a module's `const` declarations read as before. Only
/// `TableDefinition<&str, &str>` is ever opened.
pub struct TableDefinition<K, V> {
    name: &'static str,
    _kv: PhantomData<fn() -> (K, V)>,
}

impl<K, V> TableDefinition<K, V> {
    pub const fn new(name: &'static str) -> Self {
        Self { name, _kv: PhantomData }
    }

    pub fn name(&self) -> &'static str {
        self.name
    }
}

impl<K, V> Clone for TableDefinition<K, V> {
    fn clone(&self) -> Self {
        *self
    }
}

impl<K, V> Copy for TableDefinition<K, V> {}

/// An owned key or value. `.value()` matches redb's access guard, so `json.value()` reads alike.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Value(String);

impl Value {
    pub fn value(&self) -> &str {
        &self.0
    }
}

/// Why a table could not be opened. Only a redb read reports [`TableError::TableDoesNotExist`]; a
/// PostgreSQL table that was never written reads as empty, which is what every caller treats a
/// missing table as.
#[derive(Debug)]
pub enum TableError {
    TableDoesNotExist(String),
    Storage(anyhow::Error),
}

impl std::fmt::Display for TableError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            TableError::TableDoesNotExist(name) => write!(f, "table {name} does not exist"),
            TableError::Storage(err) => write!(f, "{err:#}"),
        }
    }
}

impl std::error::Error for TableError {}

impl From<redb::TableError> for TableError {
    fn from(err: redb::TableError) -> Self {
        match err {
            redb::TableError::TableDoesNotExist(name) => TableError::TableDoesNotExist(name),
            other => TableError::Storage(other.into()),
        }
    }
}

type Row = Result<(Value, Value)>;

/// What every opened table answers, read-only or writable — redb's `ReadableTable`.
pub trait ReadableTable {
    fn get(&self, key: &str) -> Result<Option<Value>>;
    /// Every row in key order. Rows are read eagerly; launcher tables are small.
    fn iter(&self) -> Result<std::vec::IntoIter<Row>>;
    /// The rows whose keys fall in `range`, in key order.
    fn range<'a, R: RangeBounds<&'a str>>(&self, range: R) -> Result<std::vec::IntoIter<Row>>;
}

/// The engine the deployment's `[storage]` selected.
pub struct Store {
    engine: Engine,
}

enum Engine {
    Redb(redb::Database),
    Postgres(Arc<PgShared>),
}

impl Store {
    /// The embedded engine: one file, one process (`redb::DatabaseError::DatabaseAlreadyOpen` for a
    /// second opener, which the caller words).
    pub fn open_redb(path: &std::path::Path) -> Result<Self, redb::DatabaseError> {
        Ok(Self { engine: Engine::Redb(redb::Database::create(path)?) })
    }

    /// The server engine: the launcher's `schema` in the database `dsn` names, created on first use
    /// (the database too, when the role may).
    pub fn open_postgres(dsn: &str, schema: &str) -> Result<Self> {
        Ok(Self { engine: Engine::Postgres(Arc::new(PgShared::open(dsn, schema)?)) })
    }

    pub fn begin_read(&self) -> Result<ReadTransaction> {
        Ok(ReadTransaction(match &self.engine {
            Engine::Redb(db) => ReadInner::Redb(db.begin_read()?),
            Engine::Postgres(shared) => ReadInner::Pg(Arc::new(PgConn::begin(shared, false)?)),
        }))
    }

    pub fn begin_write(&self) -> Result<WriteTransaction> {
        Ok(WriteTransaction(match &self.engine {
            Engine::Redb(db) => WriteInner::Redb(Box::new(db.begin_write()?)),
            Engine::Postgres(shared) => WriteInner::Pg(Arc::new(PgConn::begin(shared, true)?)),
        }))
    }

    /// Whether the store holds no row at all — the condition for importing a redb registry.
    pub fn is_empty(&self) -> Result<bool> {
        match &self.engine {
            Engine::Redb(db) => {
                let txn = db.begin_read()?;
                for handle in txn.list_tables()? {
                    let def = redb::TableDefinition::<&str, &str>::new(handle.name());
                    let table = txn.open_table(def)?;
                    if redb::ReadableTableMetadata::len(&table)? > 0 {
                        return Ok(false);
                    }
                }
                Ok(true)
            }
            Engine::Postgres(shared) => {
                let conn = PgConn::begin(shared, false)?;
                let sql = format!("SELECT EXISTS (SELECT 1 FROM {})", conn.shared.records);
                let row = conn.with(|client| client.query_one(&sql, &[]))?;
                Ok(!row.get::<_, bool>(0))
            }
        }
    }

    /// Copy every table of `source` into this store in one write transaction, overwriting rows
    /// with the same key. Returns how many rows were copied.
    pub fn import_from(&self, source: &Store) -> Result<usize> {
        let Engine::Redb(db) = &source.engine else {
            bail!("only a redb launcher store can be imported");
        };
        let read = db.begin_read()?;
        let write = self.begin_write()?;
        let mut copied = 0;
        for handle in read.list_tables()? {
            let name = handle.name().to_owned();
            let from = read.open_table(redb::TableDefinition::<&str, &str>::new(&name))?;
            let mut to = write.open_named(&name)?;
            for row in redb::ReadableTable::iter(&from)? {
                let (key, value) = row?;
                to.insert(key.value(), value.value())?;
                copied += 1;
            }
        }
        write.commit()?;
        Ok(copied)
    }
}

pub struct ReadTransaction(ReadInner);

enum ReadInner {
    Redb(redb::ReadTransaction),
    Pg(Arc<PgConn>),
}

impl ReadTransaction {
    pub fn open_table(
        &self,
        def: TableDefinition<&str, &str>,
    ) -> Result<ReadOnlyTable, TableError> {
        Ok(ReadOnlyTable(match &self.0 {
            ReadInner::Redb(txn) => {
                RoInner::Redb(txn.open_table(redb::TableDefinition::new(def.name))?)
            }
            ReadInner::Pg(conn) => RoInner::Pg(PgTable { conn: conn.clone(), name: def.name }),
        }))
    }
}

pub struct WriteTransaction(WriteInner);

enum WriteInner {
    Redb(Box<redb::WriteTransaction>),
    Pg(Arc<PgConn>),
}

impl WriteTransaction {
    pub fn open_table(&self, def: TableDefinition<&str, &str>) -> Result<Table<'_>, TableError> {
        self.open_named(def.name).map_err(TableError::Storage)
    }

    fn open_named<'t>(&'t self, name: &'t str) -> Result<Table<'t>> {
        Ok(Table(match &self.0 {
            WriteInner::Redb(txn) => {
                TableInner::Redb(txn.open_table(redb::TableDefinition::<&str, &str>::new(name))?)
            }
            WriteInner::Pg(conn) => TableInner::Pg(PgTable { conn: conn.clone(), name }),
        }))
    }

    pub fn commit(self) -> Result<()> {
        match self.0 {
            WriteInner::Redb(txn) => Ok((*txn).commit()?),
            WriteInner::Pg(conn) => conn.commit(),
        }
    }
}

/// A table opened in a read transaction. Owned, like redb's: it may outlive the transaction value.
pub struct ReadOnlyTable(RoInner);

enum RoInner {
    Redb(redb::ReadOnlyTable<&'static str, &'static str>),
    Pg(PgTable<'static>),
}

/// A table opened in a write transaction, borrowing it.
pub struct Table<'txn>(TableInner<'txn>);

enum TableInner<'txn> {
    Redb(redb::Table<'txn, &'static str, &'static str>),
    Pg(PgTable<'txn>),
}

fn owned(guard: redb::AccessGuard<'_, &'static str>) -> Value {
    Value(guard.value().to_owned())
}

fn redb_rows<'a>(
    range: impl Iterator<
        Item = std::result::Result<
            (redb::AccessGuard<'a, &'static str>, redb::AccessGuard<'a, &'static str>),
            redb::StorageError,
        >,
    >,
) -> std::vec::IntoIter<Row> {
    range
        .map(|row| row.map(|(key, value)| (owned(key), owned(value))).map_err(Into::into))
        .collect::<Vec<_>>()
        .into_iter()
}

fn bounds<'a, R: RangeBounds<&'a str>>(range: &R) -> (Bound<&'a str>, Bound<&'a str>) {
    (range.start_bound().cloned(), range.end_bound().cloned())
}

macro_rules! readable {
    ($ty:ty, $inner:ident) => {
        impl ReadableTable for $ty {
            fn get(&self, key: &str) -> Result<Option<Value>> {
                match &self.0 {
                    $inner::Redb(table) => Ok(redb::ReadableTable::get(table, key)?.map(owned)),
                    $inner::Pg(table) => table.get(key),
                }
            }

            fn iter(&self) -> Result<std::vec::IntoIter<Row>> {
                match &self.0 {
                    $inner::Redb(table) => Ok(redb_rows(redb::ReadableTable::iter(table)?)),
                    $inner::Pg(table) => table.range((Bound::Unbounded, Bound::Unbounded)),
                }
            }

            fn range<'a, R: RangeBounds<&'a str>>(
                &self,
                range: R,
            ) -> Result<std::vec::IntoIter<Row>> {
                match &self.0 {
                    $inner::Redb(table) => {
                        Ok(redb_rows(redb::ReadableTable::range::<&str>(table, bounds(&range))?))
                    }
                    $inner::Pg(table) => table.range(bounds(&range)),
                }
            }
        }
    };
}

readable!(ReadOnlyTable, RoInner);
readable!(Table<'_>, TableInner);

impl Table<'_> {
    /// Write `value` under `key`, returning what it replaced.
    pub fn insert(&mut self, key: &str, value: &str) -> Result<Option<Value>> {
        match &mut self.0 {
            TableInner::Redb(table) => Ok(table.insert(key, value)?.map(owned)),
            TableInner::Pg(table) => table.insert(key, value),
        }
    }

    /// Delete `key`, returning what it held.
    pub fn remove(&mut self, key: &str) -> Result<Option<Value>> {
        match &mut self.0 {
            TableInner::Redb(table) => Ok(table.remove(key)?.map(owned)),
            TableInner::Pg(table) => table.remove(key),
        }
    }
}

// --- PostgreSQL --------------------------------------------------------------------------------

/// Connections one launcher holds against its schema, at most. The launcher's traffic is
/// administrative; the deployment's connection budget belongs to the project host.
const MAX_CONNECTIONS: usize = 4;
/// How long a transaction waits for a free connection before failing rather than hanging.
const ACQUIRE_TIMEOUT: Duration = Duration::from_secs(30);

/// Run `f` where the synchronous client may block: directly off the runtime, on a scoped thread on
/// it (see the module doc).
fn off_runtime<R: Send>(f: impl FnOnce() -> R + Send) -> R {
    if tokio::runtime::Handle::try_current().is_err() {
        return f();
    }
    std::thread::scope(|scope| {
        scope.spawn(f).join().unwrap_or_else(|panic| std::panic::resume_unwind(panic))
    })
}

struct PgShared {
    config: PgConfig,
    /// The quoted, schema-qualified records table.
    records: String,
    /// The advisory-lock key every writer on this schema takes.
    writer_key: String,
    pool: Mutex<Pool>,
    freed: Condvar,
    /// The in-process writer gate: `true` while a write transaction is open.
    writing: Mutex<bool>,
    written: Condvar,
}

struct Pool {
    idle: Vec<Client>,
    open: usize,
}

/// A schema name the launcher will create and write: a plain lower-case identifier, never a
/// system schema or `public` (which belongs to whoever owns the database).
pub fn validate_schema(schema: &str) -> Result<()> {
    let plain = !schema.is_empty()
        && schema.len() <= 63
        && schema.starts_with(|c: char| c.is_ascii_lowercase() || c == '_')
        && schema.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_');
    if !plain {
        bail!("launcher schema {schema:?} must be a lower-case identifier ([a-z_][a-z0-9_]*)");
    }
    if schema == "public" || schema == "information_schema" || schema.starts_with("pg_") {
        bail!("launcher schema {schema:?} is a reserved schema; name one for the launcher");
    }
    Ok(())
}

impl PgShared {
    fn open(dsn: &str, schema: &str) -> Result<Self> {
        validate_schema(schema)?;
        let config = PgConfig::from_str(dsn).context("parsing the PostgreSQL DSN")?;
        match config.get_ssl_mode() {
            postgres::config::SslMode::Disable
            | postgres::config::SslMode::Prefer
            | postgres::config::SslMode::Require => {}
            other => bail!(
                "sslmode {other:?} is not supported by the launcher's store: it encrypts without \
                 verification (libpq's require); use disable, prefer, or require"
            ),
        }
        let shared = Self {
            records: format!("\"{schema}\".launcher_records"),
            writer_key: format!("ragbits.launcher/{schema}"),
            config,
            pool: Mutex::new(Pool { idle: Vec::new(), open: 0 }),
            freed: Condvar::new(),
            writing: Mutex::new(false),
            written: Condvar::new(),
        };
        let mut client = off_runtime(|| connect_creating(&shared.config))?;
        let bootstrap = format!(
            "BEGIN;
             SET LOCAL client_min_messages = warning;
             SELECT pg_advisory_xact_lock(hashtextextended('ragbits.launcher.bootstrap', 0));
             CREATE SCHEMA IF NOT EXISTS \"{schema}\";
             CREATE TABLE IF NOT EXISTS {records} (
                 tbl   TEXT  NOT NULL,
                 key   BYTEA NOT NULL,
                 value BYTEA NOT NULL,
                 PRIMARY KEY (tbl, key)
             );
             COMMIT;",
            records = shared.records,
        );
        if let Err(err) = off_runtime(|| client.batch_execute(&bootstrap)) {
            discard(client);
            return Err(anyhow!(err).context(format!("creating the launcher schema {schema:?}")));
        }
        let mut pool = shared.pool.lock().unwrap();
        pool.idle.push(client);
        pool.open = 1;
        drop(pool);
        Ok(shared)
    }

    fn acquire(&self) -> Result<Client> {
        let mut pool = self.pool.lock().unwrap_or_else(|p| p.into_inner());
        loop {
            while let Some(client) = pool.idle.pop() {
                if !client.is_closed() {
                    return Ok(client);
                }
                pool.open -= 1;
                discard(client);
            }
            if pool.open < MAX_CONNECTIONS {
                pool.open += 1;
                drop(pool);
                return off_runtime(|| connect(&self.config)).map_err(|err| {
                    self.release(None);
                    anyhow!(err).context("connecting to the launcher's PostgreSQL store")
                });
            }
            let (next, timeout) =
                self.freed.wait_timeout(pool, ACQUIRE_TIMEOUT).unwrap_or_else(|p| p.into_inner());
            pool = next;
            if timeout.timed_out() && pool.idle.is_empty() && pool.open >= MAX_CONNECTIONS {
                bail!(
                    "no connection to the launcher's PostgreSQL store came free in {}s",
                    ACQUIRE_TIMEOUT.as_secs()
                );
            }
        }
    }

    /// Return a connection (`None`: it was broken and is gone).
    fn release(&self, client: Option<Client>) {
        let mut pool = self.pool.lock().unwrap_or_else(|p| p.into_inner());
        match client {
            Some(client) if !client.is_closed() => pool.idle.push(client),
            gone => {
                pool.open -= 1;
                if let Some(client) = gone {
                    discard(client);
                }
            }
        }
        self.freed.notify_one();
    }

    fn enter_writer(&self) {
        let mut writing = self.writing.lock().unwrap_or_else(|p| p.into_inner());
        while *writing {
            writing = self.written.wait(writing).unwrap_or_else(|p| p.into_inner());
        }
        *writing = true;
    }

    fn leave_writer(&self) {
        *self.writing.lock().unwrap_or_else(|p| p.into_inner()) = false;
        self.written.notify_one();
    }
}

impl Drop for PgShared {
    fn drop(&mut self) {
        let pool = self.pool.get_mut().unwrap_or_else(|p| p.into_inner());
        pool.idle.drain(..).for_each(discard);
    }
}

/// Drop a client off the runtime: closing one blocks on the client's own runtime, as a statement
/// does.
fn discard(client: Client) {
    off_runtime(move || drop(client));
}

fn connect(config: &PgConfig) -> Result<Client, postgres::Error> {
    match config.get_ssl_mode() {
        postgres::config::SslMode::Disable => config.connect(NoTls),
        _ => config.connect(tls::connector()),
    }
}

/// First connection: a DSN naming a database that does not exist yet creates it through the
/// server's maintenance database, when the role may. Two launchers racing a first boot is fine.
fn connect_creating(config: &PgConfig) -> Result<Client> {
    match connect(config) {
        Ok(client) => Ok(client),
        Err(err) if err.code() == Some(&SqlState::UNDEFINED_DATABASE) => {
            let dbname = match config.get_dbname().or_else(|| config.get_user()) {
                Some(name) => name.to_string(),
                None => bail!("the database does not exist and the DSN names no database or user"),
            };
            if !dbname.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_') {
                bail!("database {dbname:?} does not exist and its name cannot be created safely");
            }
            let mut admin = config.clone();
            admin.dbname("postgres");
            let mut client = connect(&admin)
                .context("connecting to the maintenance database to create the launcher's")?;
            match client.batch_execute(&format!("CREATE DATABASE \"{dbname}\"")) {
                Ok(()) => tracing::info!(%dbname, "launcher database created"),
                Err(e) if e.code() == Some(&SqlState::DUPLICATE_DATABASE) => {}
                Err(e) => return Err(anyhow!(e).context(format!("creating database {dbname}"))),
            }
            Ok(connect(config)?)
        }
        Err(err) => Err(anyhow!(err).context("connecting to the launcher's PostgreSQL store")),
    }
}

/// One transaction on one pooled connection. Shared by the tables opened in it; when the last
/// handle goes, an uncommitted transaction rolls back and the connection returns to the pool.
struct PgConn {
    shared: Arc<PgShared>,
    client: Mutex<Option<Client>>,
    writer: bool,
    finished: Mutex<bool>,
}

impl PgConn {
    fn begin(shared: &Arc<PgShared>, writer: bool) -> Result<Self> {
        if writer {
            shared.enter_writer();
        }
        let client = match shared.acquire() {
            Ok(client) => client,
            Err(err) => {
                if writer {
                    shared.leave_writer();
                }
                return Err(err);
            }
        };
        let conn = Self {
            shared: shared.clone(),
            client: Mutex::new(Some(client)),
            writer,
            finished: Mutex::new(false),
        };
        if writer {
            let lock = conn.shared.writer_key.clone();
            conn.with(|client| {
                client.batch_execute("BEGIN ISOLATION LEVEL READ COMMITTED")?;
                client.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", &[&lock])
            })?;
        } else {
            conn.with(|client| {
                client.batch_execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
            })?;
        }
        Ok(conn)
    }

    fn with<T: Send>(
        &self,
        f: impl FnOnce(&mut Client) -> Result<T, postgres::Error> + Send,
    ) -> Result<T> {
        let mut guard = self.client.lock().unwrap_or_else(|p| p.into_inner());
        let client = guard.as_mut().context("the launcher store's transaction has ended")?;
        Ok(off_runtime(|| f(client))?)
    }

    fn commit(&self) -> Result<()> {
        self.with(|client| client.batch_execute("COMMIT"))?;
        *self.finished.lock().unwrap_or_else(|p| p.into_inner()) = true;
        Ok(())
    }
}

impl Drop for PgConn {
    fn drop(&mut self) {
        let finished = *self.finished.get_mut().unwrap_or_else(|p| p.into_inner());
        let mut client = self.client.get_mut().unwrap_or_else(|p| p.into_inner()).take();
        if !finished {
            // Readers end with a rollback as well: their snapshot wrote nothing.
            let ended = client
                .as_mut()
                .map(|client| off_runtime(|| client.batch_execute("ROLLBACK")).is_ok())
                .unwrap_or(false);
            if !ended {
                if let Some(client) = client.take() {
                    discard(client);
                }
            }
        }
        self.shared.release(client);
        if self.writer {
            self.shared.leave_writer();
        }
    }
}

struct PgTable<'txn> {
    conn: Arc<PgConn>,
    name: &'txn str,
}

fn text(bytes: Vec<u8>) -> Result<Value> {
    Ok(Value(String::from_utf8(bytes).context("a launcher record is not UTF-8")?))
}

impl PgTable<'_> {
    fn get(&self, key: &str) -> Result<Option<Value>> {
        let sql =
            format!("SELECT value FROM {} WHERE tbl = $1 AND key = $2", self.conn.shared.records);
        let name = self.name;
        let key = key.as_bytes();
        let row = self.conn.with(|client| client.query_opt(&sql, &[&name, &key]))?;
        row.map(|row| text(row.get(0))).transpose()
    }

    fn range(&self, (start, end): (Bound<&str>, Bound<&str>)) -> Result<std::vec::IntoIter<Row>> {
        let mut sql = format!("SELECT key, value FROM {} WHERE tbl = $1", self.conn.shared.records);
        let mut bound: Vec<Vec<u8>> = Vec::new();
        for (edge, inclusive, exclusive) in [(start, ">=", ">"), (end, "<=", "<")] {
            let (op, key) = match edge {
                Bound::Included(key) => (inclusive, key),
                Bound::Excluded(key) => (exclusive, key),
                Bound::Unbounded => continue,
            };
            bound.push(key.as_bytes().to_vec());
            sql.push_str(&format!(" AND key {op} ${}", bound.len() + 1));
        }
        sql.push_str(" ORDER BY key");
        let name = self.name;
        let rows = self.conn.with(|client| {
            let mut params: Vec<&(dyn postgres::types::ToSql + Sync)> = vec![&name];
            params.extend(bound.iter().map(|key| key as &(dyn postgres::types::ToSql + Sync)));
            client.query(&sql, &params)
        })?;
        Ok(rows
            .into_iter()
            .map(|row| Ok((text(row.get(0))?, text(row.get(1))?)))
            .collect::<Vec<_>>()
            .into_iter())
    }

    fn insert(&mut self, key: &str, value: &str) -> Result<Option<Value>> {
        let records = &self.conn.shared.records;
        // The CTE reads the row as it stood before the upsert: redb hands back the replaced value.
        let sql = format!(
            "WITH old AS (SELECT value FROM {records} WHERE tbl = $1 AND key = $2),
                  put AS (INSERT INTO {records} (tbl, key, value) VALUES ($1, $2, $3)
                          ON CONFLICT (tbl, key) DO UPDATE SET value = EXCLUDED.value)
             SELECT value FROM old"
        );
        let (name, key, value) = (self.name, key.as_bytes(), value.as_bytes());
        let row = self.conn.with(|client| client.query_opt(&sql, &[&name, &key, &value]))?;
        row.map(|row| text(row.get(0))).transpose()
    }

    fn remove(&mut self, key: &str) -> Result<Option<Value>> {
        let sql = format!(
            "DELETE FROM {} WHERE tbl = $1 AND key = $2 RETURNING value",
            self.conn.shared.records
        );
        let (name, key) = (self.name, key.as_bytes());
        let row = self.conn.with(|client| client.query_opt(&sql, &[&name, &key]))?;
        row.map(|row| text(row.get(0))).transpose()
    }
}

/// TLS as libpq promises it: plaintext for `disable`, encrypted without verifying the peer
/// otherwise (managed databases chain to private CAs no standard root store holds).
mod tls {
    use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
    use rustls::crypto::CryptoProvider;
    use rustls::pki_types::{CertificateDer, ServerName, UnixTime};
    use rustls::{DigitallySignedStruct, SignatureScheme};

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
