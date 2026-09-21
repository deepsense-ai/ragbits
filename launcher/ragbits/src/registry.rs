//! Durable launcher state: operator accounts, sessions, signing keys and runtime metadata.
//! Project configuration is never persisted here. Existing project rows are ignored.

use std::path::PathBuf;

use anyhow::{bail, Context, Result};
use redb::{Database, ReadableTable, TableDefinition};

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
}
