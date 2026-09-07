//! The project registry: what the launcher knows exists, and the only durable record of it.
//!
//! Kept in redb rather than in `config.toml`, because a registration made at runtime has to survive
//! a restart and the chart copies its rendered config over that file on every pod start
//! (`config.seedPolicy: always`) — ADR 0026. Before an execution provider, losing that row lost
//! a registration; with one it loses a registration whose workload and storage still exist.
//!
//! `config.toml` keeps a narrower job: it *declares* what should exist, whether written by an
//! operator or rendered from the chart's `agents:` values. This file records what does exist.
//!
//! **The running launcher is the only writer.** redb takes an exclusive file lock, so a second
//! process cannot open the registry at all — the same rule an agent's own database follows
//! (ADR 0014). A CLI invocation may read it directly when no launcher holds the lock; while one
//! is running, mutations go through its API instead, so a registration also takes effect on the live
//! process rather than waiting for a restart.

use std::collections::BTreeMap;
use std::path::PathBuf;

use anyhow::{bail, Context, Result};
use redb::{Database, ReadableTable, TableDefinition};

use crate::config::ProjectRecord;

/// Table names carry their module, as every ragbits redb table does (ADR 0014). Values are JSON,
/// so adding an optional field to [`ProjectRecord`] stays a code change rather than a stored-format
/// migration; `SCHEMA_VERSION` is for the changes that are not.
const PROJECTS: TableDefinition<&str, &str> = TableDefinition::new("registry/projects");
const META: TableDefinition<&str, &str> = TableDefinition::new("registry/meta");

const SCHEMA_VERSION: &str = "1";
const SCHEMA_KEY: &str = "schema_version";

pub struct Registry {
    db: Database,
}

pub fn path() -> Result<PathBuf> {
    Ok(crate::config::home_dir()?.join("state").join("registry.redb"))
}

impl Registry {
    /// Open the registry, creating it on first use.
    pub fn open() -> Result<Self> {
        Self::open_at(path()?)
    }

    /// The registry if it exists, without bringing one into being. A read-only caller has no
    /// business creating a database.
    pub fn open_existing() -> Result<Option<Self>> {
        if !path()?.exists() {
            return Ok(None);
        }
        Ok(Some(Self::open()?))
    }

    pub fn open_at(path: PathBuf) -> Result<Self> {
        if let Some(parent) = path.parent() {
            crate::config::create_private_dir(parent)
                .with_context(|| format!("creating {}", parent.display()))?;
        }
        let db = match Database::create(&path) {
            Ok(db) => db,
            Err(redb::DatabaseError::DatabaseAlreadyOpen) => bail!(
                "the registry at {} is held by another process — a launcher is already running \
                 (`{} down` stops a daemonized one)",
                path.display(),
                crate::brand::BRAND
            ),
            Err(err) => return Err(err).with_context(|| format!("opening {}", path.display())),
        };
        // redb creates the file itself under the process umask, typically 0644 — but this database
        // holds the launcher's signing seed and every project's declared `env`, so nothing but the
        // owner may read it.
        crate::config::restrict_to_owner(&path)
            .with_context(|| format!("restricting {}", path.display()))?;
        let registry = Self { db };
        registry.check_schema()?;
        Ok(registry)
    }

    /// Stamp the version on a fresh registry, and refuse one written by a newer launcher rather than
    /// reading its rows with today's assumptions.
    fn check_schema(&self) -> Result<()> {
        let txn = self.db.begin_write()?;
        {
            let mut meta = txn.open_table(META)?;
            // Read to an owned value first: redb's access guard borrows the table, and the `None`
            // arm needs it mutably.
            let found = meta.get(SCHEMA_KEY)?.map(|value| value.value().to_string());
            match found {
                Some(found) if found != SCHEMA_VERSION => bail!(
                    "the registry is schema version {found}; this launcher speaks {SCHEMA_VERSION}"
                ),
                Some(_) => {}
                None => {
                    meta.insert(SCHEMA_KEY, SCHEMA_VERSION)?;
                }
            }
        }
        txn.commit()?;
        Ok(())
    }

    pub fn list(&self) -> Result<BTreeMap<String, ProjectRecord>> {
        let txn = self.db.begin_read()?;
        let table = match txn.open_table(PROJECTS) {
            Ok(table) => table,
            // Nothing has ever been registered, so the table was never created.
            Err(redb::TableError::TableDoesNotExist(_)) => return Ok(BTreeMap::new()),
            Err(err) => return Err(err.into()),
        };
        let mut out = BTreeMap::new();
        for row in table.iter()? {
            let (name, json) = row?;
            let record = serde_json::from_str(json.value())
                .with_context(|| format!("reading registered project {:?}", name.value()))?;
            out.insert(name.value().to_string(), record);
        }
        Ok(out)
    }

    pub fn put(&self, name: &str, record: &ProjectRecord) -> Result<()> {
        let json = serde_json::to_string(record)?;
        let txn = self.db.begin_write()?;
        txn.open_table(PROJECTS)?.insert(name, json.as_str())?;
        txn.commit()?;
        Ok(())
    }

    /// A meta value, or `None` when the key was never written.
    ///
    /// A read transaction, unlike [`Self::meta_or_insert_with`]: the admin-revocation list is read
    /// on every administration request and must not take the write lock to answer.
    pub fn meta(&self, key: &str) -> Result<Option<String>> {
        let txn = self.db.begin_read()?;
        let table = match txn.open_table(META) {
            Ok(table) => table,
            // Nothing has ever written meta on this launcher.
            Err(redb::TableError::TableDoesNotExist(_)) => return Ok(None),
            Err(err) => return Err(err.into()),
        };
        Ok(table.get(key)?.map(|value| value.value().to_string()))
    }

    /// Read a meta value, transform it, and write the result — in ONE write transaction.
    ///
    /// A read txn followed by a write txn loses concurrent updates: two revocations arriving
    /// together both read the same list and the second commit drops the first, silently, while
    /// both callers are told they succeeded. redb gives one writer at a time, so holding the
    /// transaction across the transform is what makes the update atomic.
    pub fn update_meta(
        &self,
        key: &str,
        transform: impl FnOnce(Option<String>) -> Result<Option<String>>,
    ) -> Result<bool> {
        let txn = self.db.begin_write()?;
        let changed = {
            let mut meta = txn.open_table(META)?;
            let current = meta.get(key)?.map(|value| value.value().to_string());
            match transform(current)? {
                Some(next) => {
                    meta.insert(key, next.as_str())?;
                    true
                }
                None => false,
            }
        };
        txn.commit()?;
        Ok(changed)
    }

    /// A meta value, storing the supplied default the first time it is asked for.
    ///
    /// One write transaction, not a read followed by a write: the launcher is the only writer, but
    /// the value handed back still has to be the value that is stored — the launcher's signing key
    /// is read this way, and two callers disagreeing about it would be two different keys.
    pub fn meta_or_insert_with(
        &self,
        key: &str,
        default: impl FnOnce() -> String,
    ) -> Result<String> {
        let txn = self.db.begin_write()?;
        let value = {
            let mut meta = txn.open_table(META)?;
            // Read to an owned value first: redb's access guard borrows the table, and the `None`
            // arm needs it mutably.
            let found = meta.get(key)?.map(|value| value.value().to_string());
            match found {
                Some(found) => found,
                None => {
                    let fresh = default();
                    meta.insert(key, fresh.as_str())?;
                    fresh
                }
            }
        };
        txn.commit()?;
        Ok(value)
    }

    /// The underlying database, for sibling modules that keep their own tables in this file.
    ///
    /// `crate::admin_accounts` owns the `admin/*` tables (console accounts, credentials, sessions)
    /// and follows the same rules this module does — module-prefixed table names (ADR 0014), JSON
    /// values, reads that tolerate a table never created. Handing out the database rather than
    /// growing this module keeps the registry about the project map.
    pub(crate) fn database(&self) -> &redb::Database {
        &self.db
    }

    /// Remove a project, reporting whether it was registered at all.
    pub fn remove(&self, name: &str) -> Result<bool> {
        let txn = self.db.begin_write()?;
        let existed = txn.open_table(PROJECTS)?.remove(name)?.is_some();
        txn.commit()?;
        Ok(existed)
    }
}

/// What became of each declaration the launcher was handed.
#[derive(Debug, Default)]
pub struct Import {
    /// Declarations that became registrations.
    pub registered: Vec<String>,
    /// Declarations that named an already-registered project and asked for nothing different.
    pub settled: Vec<String>,
    /// Declarations that could not be applied, each with the reason. These are the only ones worth
    /// an operator's attention, and the only ones left in `config.toml`.
    pub refused: Vec<(String, String)>,
}

impl Import {
    /// Declarations that have served their purpose and can be withdrawn from the file.
    pub fn consumed(&self) -> impl Iterator<Item = &String> {
        self.registered.iter().chain(self.settled.iter())
    }
}

impl Registry {
    /// Apply declarations: register what the registry does not know, and report what it refused.
    ///
    /// Create-only, deliberately. A declaration naming an already-registered project never overwrites
    /// it — the chart re-renders `config.toml` on every pod start, so applying it would silently
    /// revert a change made at runtime. When such a declaration asks for something *different*, that
    /// divergence is reported rather than passed over in silence. And a project missing from a
    /// declaration is never removed: its workload and storage may still exist, so removal stays an
    /// explicit operation (ADR 0026).
    pub fn import_declared(&self, declared: &BTreeMap<String, ProjectRecord>) -> Result<Import> {
        let mut known = self.list()?;
        let mut import = Import::default();
        for (name, record) in declared {
            if let Some(current) = known.get(name) {
                if says_nothing_new(record, current) {
                    import.settled.push(name.clone());
                } else {
                    import.refused.push((
                        name.clone(),
                        "already registered, and the declaration differs — a registration is \
                         never overwritten from the file; remove the project and register it \
                         again to apply this"
                            .to_string(),
                    ));
                }
                continue;
            }
            // A port two projects both reserve is not a loud failure by itself: the second server
            // cannot bind, and the health probe then reaches the first one's process. Refusing the
            // declaration keeps the launcher running with what it already had.
            if let Some(clash) = clashing_port(record, &known) {
                import.refused.push((
                    name.clone(),
                    format!("port {} is already reserved by {:?}", clash.1, clash.0),
                ));
                continue;
            }
            self.put(name, record)?;
            known.insert(name.clone(), record.clone());
            import.registered.push(name.clone());
        }
        Ok(import)
    }
}

/// The port a declaration would take from an already-registered project, if any.
fn clashing_port(
    record: &ProjectRecord,
    known: &BTreeMap<String, ProjectRecord>,
) -> Option<(String, u16)> {
    for port in crate::config::reserved_ports(record) {
        for (name, other) in known {
            if crate::config::reserved_ports(other).any(|taken| taken == port) {
                return Some((name.clone(), port));
            }
        }
    }
    None
}

/// Whether a declaration asks for anything the registered record does not already say.
///
/// Revision ports are excluded when the declaration leaves them empty: the launcher allocates and
/// persists those itself (`config::ensure_revision_ports`), so finding them in the registry is not a
/// divergence from what was declared — and treating it as one would warn on every boot.
fn says_nothing_new(declared: &ProjectRecord, registered: &ProjectRecord) -> bool {
    let mut registered = registered.clone();
    for (index, revision) in registered.revisions.iter_mut().enumerate() {
        if declared.revisions.get(index).is_some_and(|declared| declared.ports.is_empty()) {
            revision.ports.clear();
        }
    }
    declared == &registered
}

#[cfg(test)]
mod tests {
    use super::*;

    fn registry() -> (tempfile::TempDir, Registry) {
        let dir = tempfile::tempdir().unwrap();
        let registry = Registry::open_at(dir.path().join("registry.redb")).unwrap();
        (dir, registry)
    }

    fn record(port: u16) -> ProjectRecord {
        ProjectRecord {
            config: serde_json::Value::Null,
            path: std::path::PathBuf::from("/tmp/x"),
            framework: "pydantic_ai".into(),
            command: vec!["true".into()],
            port,
            socket: None,
            autostart: true,
            env_file: None,
            env: Default::default(),
            domain: None,
            revisions: Vec::new(),
        }
    }

    #[test]
    fn an_empty_registry_lists_nothing() {
        let (_dir, registry) = registry();
        assert!(registry.list().unwrap().is_empty());
    }

    #[test]
    fn a_record_survives_put_and_comes_back_whole() {
        let (_dir, registry) = registry();
        let mut stored = record(8101);
        stored.env.insert("LOG_LEVEL".into(), "debug".into());
        registry.put("travel", &stored).unwrap();
        assert_eq!(registry.list().unwrap().get("travel"), Some(&stored));
        assert!(registry.remove("travel").unwrap());
        assert!(!registry.remove("travel").unwrap(), "removing twice is not an error");
        assert!(registry.list().unwrap().is_empty());
    }

    /// The chart re-renders `config.toml` on every pod start, so applying a declaration to a project
    /// that is already registered would revert whatever was changed at runtime.
    #[test]
    fn a_declaration_creates_but_never_overwrites() {
        let (_dir, registry) = registry();
        let registered = record(8101);
        registry.put("travel", &registered).unwrap();

        let declared = BTreeMap::from([
            ("travel".to_string(), record(9999)),
            ("concierge".to_string(), record(8102)),
        ]);
        let import = registry.import_declared(&declared).unwrap();
        assert_eq!(import.registered, vec!["concierge".to_string()]);
        assert_eq!(import.refused.len(), 1, "the differing declaration is reported, not applied");
        assert!(import.refused[0].1.contains("already registered"));

        let after = registry.list().unwrap();
        assert_eq!(after.get("travel"), Some(&registered), "the runtime record still stands");
        assert_eq!(after.get("concierge").map(|r| r.port), Some(8102));
    }

    /// A declaration that asks for exactly what is already registered has served its purpose and can
    /// be withdrawn from the file — silently, or a chart that reseeds it would warn on every boot.
    #[test]
    fn an_unchanged_declaration_settles_without_complaint() {
        let (_dir, registry) = registry();
        registry.put("travel", &record(8101)).unwrap();
        let import =
            registry.import_declared(&BTreeMap::from([("travel".into(), record(8101))])).unwrap();
        assert_eq!(import.settled, vec!["travel".to_string()]);
        assert!(import.refused.is_empty());
        assert_eq!(import.consumed().collect::<Vec<_>>(), vec!["travel"]);
    }

    /// The chart numbers agent ports by name order, so inserting an agent shifts the ones after it —
    /// while a registered project keeps the port it was registered with. Applying such a declaration
    /// would leave two projects on one port, where the second server cannot bind and the health probe
    /// reaches the first one's process.
    #[test]
    fn a_declaration_that_would_take_a_reserved_port_is_refused() {
        let (_dir, registry) = registry();
        registry.put("travel", &record(8101)).unwrap();
        let import =
            registry.import_declared(&BTreeMap::from([("aaa".into(), record(8101))])).unwrap();
        assert!(import.registered.is_empty());
        assert_eq!(import.refused.len(), 1);
        assert!(import.refused[0].1.contains("8101") && import.refused[0].1.contains("travel"));
        assert!(!registry.list().unwrap().contains_key("aaa"));
    }

    /// A registry written by a newer launcher is refused rather than read with today's assumptions.
    #[test]
    fn a_foreign_schema_version_is_refused() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("registry.redb");
        {
            let db = Database::create(&path).unwrap();
            let txn = db.begin_write().unwrap();
            txn.open_table(META).unwrap().insert(SCHEMA_KEY, "99").unwrap();
            txn.commit().unwrap();
        }
        let err = match Registry::open_at(path) {
            Ok(_) => panic!("a foreign schema version was accepted"),
            Err(err) => err.to_string(),
        };
        assert!(err.contains("99") && err.contains(SCHEMA_VERSION), "{err}");
    }
}
