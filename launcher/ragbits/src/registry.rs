//! Durable launcher state: operator accounts, sessions, signing keys and runtime metadata.
//! Project configuration is never persisted here. Existing project rows are ignored.
//!
//! The rows live in the deployment's one store ([`crate::store`], ADR 0239): `state/registry.redb`
//! for a file deployment, the launcher's schema of the record database for a PostgreSQL one. A
//! PostgreSQL store that is still empty takes over an existing `registry.redb` once at boot, so a
//! deployment moving off its volume keeps its operators, sessions and signing seed.

use std::path::{Path, PathBuf};

use anyhow::{bail, Context, Result};

use crate::config::{StorageBackend, StorageConfig};
use crate::store::{ReadableTable, Store, TableDefinition};

const META: TableDefinition<&str, &str> = TableDefinition::new("registry/meta");

const SCHEMA_VERSION: &str = "1";
const SCHEMA_KEY: &str = "schema_version";

pub struct Registry {
    db: Store,
}

pub fn path() -> Result<PathBuf> {
    Ok(crate::config::home_dir()?.join("state").join("registry.redb"))
}

/// Where `storage` keeps the launcher's state, for an operator to read.
pub fn location(storage: &StorageConfig) -> Result<String> {
    Ok(match storage.backend() {
        StorageBackend::Postgres => {
            format!("the launcher's PostgreSQL schema {:?}", storage.launcher_schema())
        }
        StorageBackend::Redb | StorageBackend::Sqlite => path()?.display().to_string(),
    })
}

impl Registry {
    /// Open the registry on the engine `[storage]` selects, creating it on first use.
    pub fn open(storage: &StorageConfig) -> Result<Self> {
        match storage.backend() {
            StorageBackend::Postgres => {
                Self::open_postgres(&storage.resolved_dsn()?, &storage.launcher_schema(), &path()?)
            }
            StorageBackend::Redb | StorageBackend::Sqlite => Self::open_at(path()?),
        }
    }

    /// The registry if it exists, without bringing one into being. A read-only caller has no
    /// business creating a database. A PostgreSQL registry is a server's, and always reachable.
    pub fn open_existing(storage: &StorageConfig) -> Result<Option<Self>> {
        if storage.backend() != StorageBackend::Postgres && !path()?.exists() {
            return Ok(None);
        }
        Ok(Some(Self::open(storage)?))
    }

    pub fn open_at(path: PathBuf) -> Result<Self> {
        if let Some(parent) = path.parent() {
            crate::config::create_private_dir(parent)
                .with_context(|| format!("creating {}", parent.display()))?;
        }
        let db = match Store::open_redb(&path) {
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

    /// The registry in `schema` of the PostgreSQL database `dsn` names, taking over `legacy_file`
    /// first when the schema is empty and the file exists.
    pub fn open_postgres(dsn: &str, schema: &str, legacy_file: &Path) -> Result<Self> {
        let db = Store::open_postgres(dsn, schema).with_context(|| {
            format!("opening the launcher store in PostgreSQL schema {schema:?}")
        })?;
        let registry = Self { db };
        registry.import_file(legacy_file)?;
        registry.check_schema()?;
        Ok(registry)
    }

    /// Take over `file`, a redb registry from before the deployment moved to PostgreSQL: copied
    /// once, into a store that holds no row yet, then renamed aside so a restart does not ask
    /// again. A store that already has rows is never overwritten.
    fn import_file(&self, file: &Path) -> Result<()> {
        if !file.exists() || !self.db.is_empty()? {
            return Ok(());
        }
        let source = Store::open_redb(file)
            .with_context(|| format!("opening {} to import it", file.display()))?;
        let copied = self.db.import_from(&source)?;
        drop(source);
        let aside = file.with_extension("redb.imported");
        std::fs::rename(file, &aside)
            .with_context(|| format!("moving the imported {} aside", file.display()))?;
        tracing::info!(rows = copied, from = %file.display(), to = %aside.display(),
            "imported the launcher registry into PostgreSQL");
        Ok(())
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
            Err(crate::store::TableError::TableDoesNotExist(_)) => return Ok(None),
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
    pub(crate) fn database(&self) -> &Store {
        &self.db
    }
}
